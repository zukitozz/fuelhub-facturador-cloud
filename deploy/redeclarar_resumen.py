#!/usr/bin/env python3
"""
Vuelve a declarar las boletas de un resumen que SUNAT rechazó, en un resumen nuevo con los
mismos números y montos (las líneas del .RDI/.TRD original). SFS muestra ese resumen como
'03' y sus boletas ya salieron de la bandeja, así que no se reenvían solas.

    python3 deploy/redeclarar_resumen.py <ruc> <RC-AAAAMMDD-NNN> [...]            # solo muestra
    python3 deploy/redeclarar_resumen.py <ruc> <RC-AAAAMMDD-NNN> [...] --enviar

Solo acepta resúmenes cuyo CDR es un rechazo. Deja fuera las boletas que ya constan en otro
resumen aceptado o en proceso y las que pasaron el plazo, así que repetirlo no declara dos
veces. Se detiene en el primer envío que no quede bien. No correrlo durante el resumen de las 00:10.
"""
import argparse
import os
import sqlite3
import sys
from contextlib import closing
from datetime import date, datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import (anulaciones, archivos, configuracion, consultas, rechazos, registro_resumenes,  # noqa: E402
                 reintentos, resumenes, sfs_cliente)

_FECHA, _FECHA_RESUMEN, _NUMERO, _TOTAL, _ESTADO = 0, 1, 3, 13, 22   # columnas del .RDI (dominio/resumen_diario.py)


class NoSePuede(Exception):
    pass


def _leer(ruta: str) -> list[list[str]]:
    with open(ruta, encoding="utf-8") as fh:
        return [linea.rstrip("\n").split("|") for linea in fh if linea.strip()]


def preparar(empresa, rc: str, hoy: date) -> dict:
    """Las líneas que irían en el resumen nuevo y las boletas que quedan fuera, con su motivo."""
    ruc = empresa.ruc
    if registro_resumenes._situacion_rc(empresa, rc) != registro_resumenes.RECHAZADA or consultas.cdr_aceptado(
            consultas.obtener_cdr_xml(empresa.rpta_dir, empresa.procesados_dir, ruc, "RC", rc,
                                      frio_dir=empresa.frio_dir)) is not False:
        raise NoSePuede(f"{rc}: no tiene un CDR de rechazo")
    base = os.path.join(empresa.data_dir, f"{ruc}-RC-{rc.removeprefix('RC-')}")
    try:
        rdi, trd = _leer(f"{base}.RDI"), _leer(f"{base}.TRD")
    except OSError as e:
        raise NoSePuede(f"{rc}: no se pudo leer {e.filename}")
    tributos = {}
    for linea in trd:
        tributos.setdefault(linea[0], []).append(linea)
    declaradas = registro_resumenes.declaraciones(empresa, [c[_NUMERO] for c in rdi if c[_ESTADO] == "1"])
    van, fuera = [], []
    for posicion, c in enumerate(rdi, start=1):
        numero, anulacion = c[_NUMERO], c[_ESTADO] == "3"
        dias, plazo = (hoy - date.fromisoformat(c[_FECHA])).days, (
            anulaciones.PLAZO_DIAS if anulacion else reintentos.PLAZO_BOLETA_DIAS)
        situacion, otro = declaradas.get(numero, (None, "")) if not anulacion else (None, "")
        if anulacion and (anulaciones.obtener(ruc, numero) or {}).get("numeracion_rc") != rc:
            fuera.append((numero, "la anulación ya va por otro lado"))
        elif situacion in (registro_resumenes.ACEPTADA, registro_resumenes.EN_PROCESO):
            fuera.append((numero, f"ya consta en {otro} ({situacion})"))
        elif dias > plazo:
            fuera.append((numero, f"vencida: {dias} días"))
        elif str(posicion) not in tributos:
            raise NoSePuede(f"{rc}: a la línea {posicion} le falta su tributo")
        else:
            van.append((c, tributos[str(posicion)]))
    if len({c[_FECHA] for c, _ in van}) > 1:
        raise NoSePuede(f"{rc}: mezcla fechas de emisión")
    lineas_rdi, lineas_trd = [], []
    for i, (c, suyos) in enumerate(van, start=1):
        c = list(c)
        c[_FECHA_RESUMEN] = hoy.isoformat()
        lineas_rdi.append("|".join(c) + "\n")
        lineas_trd += ["|".join([str(i), *t[1:]]) + "\n" for t in suyos]
    return {"fecha": van[0][0][_FECHA] if van else None, "rdi": lineas_rdi, "trd": lineas_trd, "fuera": fuera,
            "total": round(sum(float(c[_TOTAL]) for c, _ in van if c[_ESTADO] == "1"), 2),
            "boletas": [c[_NUMERO] for c, _ in van if c[_ESTADO] == "1"],
            "anuladas": [c[_NUMERO] for c, _ in van if c[_ESTADO] == "3"]}


def enviar(empresa, rc: str, plan: dict, hoy: date) -> dict:
    """Envía el resumen nuevo y lo registra. Devuelve {"rc", "ind_situ", "des_obse"}."""
    ruc, dia = empresa.ruc, hoy.strftime("%Y%m%d")
    if consultas.contar_resumenes_hoy(empresa.bd_path, ruc, dia) >= resumenes.MAX_RESUMENES_DIA:
        raise NoSePuede("ya se llegó al máximo de resúmenes del día")
    nuevo = f"RC-{dia}-{consultas.siguiente_correlativo_rc(empresa.bd_path, ruc, dia):03d}"
    archivos.escribir_resumen(empresa.data_dir, ruc, nuevo, plan["rdi"], plan["trd"])
    try:
        fila = sfs_cliente.generar_y_enviar(empresa.sfs_base_url, ruc, "RC", nuevo, bd_path=empresa.bd_path)
    except sfs_cliente.SfsError as e:
        # Pudo haber salido: con el registro nadie vuelve a declarar esas boletas mientras tanto.
        if e.envio_intentado and consultas.consultar_estado(empresa.bd_path, ruc, "RC", nuevo):
            _registrar(ruc, rc, nuevo, plan)
        raise
    if fila.get("ind_situ") not in ("01", "06"):
        _registrar(ruc, rc, nuevo, plan)
    return {"rc": nuevo, "ind_situ": fila.get("ind_situ", ""), "des_obse": fila.get("des_obse", "")}


def _registrar(ruc: str, viejo: str, nuevo: str, plan: dict) -> None:
    registro_resumenes.guardar(ruc, nuevo, plan["fecha"], plan["boletas"])
    if plan["anuladas"]:
        with anulaciones._lock, closing(anulaciones._conectar()) as conexion:
            conexion.executemany("UPDATE anulaciones_boleta SET numeracion_rc=? WHERE ruc=? AND numero=? AND numeracion_rc=?",
                                 [(nuevo, ruc, n, viejo) for n in plan["anuladas"]])
            conexion.commit()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("ruc")
    p.add_argument("resumenes", nargs="+", metavar="RC-AAAAMMDD-NNN")
    p.add_argument("--enviar", action="store_true")
    args = p.parse_args(argv)
    if not os.path.exists(registro_resumenes._ruta()):
        p.error(f"no existe {registro_resumenes._ruta()}: indicar FACTURADOR_API_REINTENTOS_BD")
    empresa = configuracion.obtener_empresa(args.ruc)
    if empresa is None:
        p.error(f"RUC {args.ruc} no está dado de alta")
    hoy = datetime.now(rechazos._LIMA).date()
    for rc in dict.fromkeys(args.resumenes):
        try:
            plan = preparar(empresa, rc, hoy)
            print(f"{rc} (emisión {plan['fecha']}): {len(plan['boletas'])} boletas por S/ {plan['total']:.2f}, "
                  f"{len(plan['anuladas'])} anulaciones; fuera: {len(plan['fuera'])}")
            for numero, motivo in plan["fuera"][:10]:
                print(f"    {numero}: {motivo}")
            if not args.enviar or not plan["rdi"]:
                continue
            r = enviar(empresa, rc, plan, hoy)
        except (NoSePuede, sfs_cliente.SfsError, sqlite3.Error) as e:
            print(f"DETENIDO en {rc}: {type(e).__name__}: {e}")
            return 1
        print(f"    enviado como {r['rc']}: estado {r['ind_situ']} {r['des_obse']}")
        if r["ind_situ"] in ("01", "02", "05", "06", "10"):
            print("DETENIDO: el resumen nuevo no quedó enviado")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

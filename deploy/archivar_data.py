#!/usr/bin/env python3
"""
Aligera DATA: mueve a <ruta_base>/archivo_data/<corrida>/ los archivos de los comprobantes
que SUNAT ya aceptó hace días. SFS recorre DATA archivo por archivo en cada envío, así que
su demora crece con la cantidad de archivos.

No borra nada ni toca la bandeja (DOCUMENTO), los XML firmados ni los CDR. Solo mueve lo que
tiene un CDR que diga aceptado: el estado '03' no alcanza, porque SFS también deja así un
resumen rechazado (ver registro_resumenes._situacion_rc). Una boleta se mueve si consta en un
resumen aceptado y conserva su XML firmado.

    python3 deploy/archivar_data.py                    # solo cuenta
    python3 deploy/archivar_data.py --mover
    python3 deploy/archivar_data.py --dias-facturas 1 --boletas-en-error [--mover]
    python3 deploy/archivar_data.py --deshacer <corrida>

--dias-facturas acorta la espera de facturas y notas (de su DATA nadie lee nada una vez
aceptadas). --boletas-en-error suma las que quedaron en '06' y ya vencieron: no pueden ir en
ningún resumen, o ya van en uno aceptado.
"""
import argparse
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import archivos, configuracion, consultas, qr, registro_resumenes  # noqa: E402

# Una boleta declarada se puede anular unos días después, y para eso se relee el .RDI de su
# resumen (ver app/anulaciones.py): el margen tiene que ser mayor que ese plazo.
DIAS = 7
DESDE = date(2026, 11, 28)  # lo anterior lo maneja Jorge a mano


def _cdr_ok(empresa, tipo: str, numero: str, emision: date | None = None) -> bool:
    """Con `emision`, además que el CDR no sea anterior: si el número ya se había usado, SUNAT
    devuelve la constancia del comprobante antiguo (pasó con la FC02-000021 de Pachacútec)."""
    cdr = consultas.obtener_cdr_xml(
        empresa.rpta_dir, empresa.procesados_dir, empresa.ruc, tipo, numero, frio_dir=empresa.frio_dir)
    if consultas.cdr_aceptado(cdr) is not True:
        return False
    respuesta = re.search(r"<(?:\w+:)?ResponseDate[^>]*>\s*(\d{4}-\d{2}-\d{2})", cdr)
    return not (emision and respuesta and date.fromisoformat(respuesta.group(1)) < emision)


def _emision(empresa, tipo: str, numero: str) -> date | None:
    if tipo == "RC":  # RC-AAAAMMDD-NNN
        try:
            return datetime.strptime(numero.split("-")[1], "%Y%m%d").date()
        except (IndexError, ValueError):
            return None
    cabecera = archivos.leer_fecha_y_total(empresa.data_dir, empresa.ruc, tipo, numero)
    return cabecera[0].date() if cabecera else None


def elegibles(empresa, hoy: date, dias_facturas: int = DIAS, boletas_en_error: bool = False) -> dict[tuple[str, str], list[str]]:
    """{(tipo, número): [archivos de DATA]} de lo que se puede mover."""
    if not os.path.exists(empresa.bd_path) or not os.path.isdir(empresa.data_dir):
        return {}
    por_doc = defaultdict(list)
    for nombre in os.listdir(empresa.data_dir):
        tramos = os.path.splitext(nombre)[0].split("-")  # ruc-tipo-serie-número
        if len(tramos) == 4 and tramos[0] == empresa.ruc:
            numero = f"{tramos[2]}-{tramos[3]}"
            por_doc[tramos[1], f"RC-{numero}" if tramos[1] == "RC" else numero].append(nombre)
    with closing(sqlite3.connect(f"file:{empresa.bd_path}?mode=ro", uri=True, timeout=10)) as conexion:
        estados = {(t, n): s for t, n, s in conexion.execute(
            "SELECT TIP_DOCU, NUM_DOCU, IND_SITU FROM DOCUMENTO WHERE NUM_RUC=?", (empresa.ruc,))}
    dias = {"01": dias_facturas, "07": dias_facturas, "08": dias_facturas}
    en_fecha = {d for d in por_doc
                if (e := _emision(empresa, *d)) and DESDE <= e < hoy - timedelta(days=dias.get(d[0], DIAS))}
    declaradas = registro_resumenes.declaraciones(empresa, [n for t, n in en_fecha if t == "03"])

    def vale(tipo: str, numero: str) -> bool:
        if tipo == "03":
            situacion, rc = declaradas.get(numero, (None, ""))
            if boletas_en_error and estados.get((tipo, numero)) == "06" and situacion != registro_resumenes.EN_PROCESO:
                return True
            # '01' y '02' esperan un envío: nunca se tocan.
            return (situacion == registro_resumenes.ACEPTADA and estados.get((tipo, numero)) not in ("01", "02")
                    and _cdr_ok(empresa, "RC", rc)
                    and qr.leer_xml(empresa.firma_dir, empresa.ruc, tipo, numero) is not None)
        if estados.get((tipo, numero)) not in consultas._ESTADOS_CON_CDR or not _cdr_ok(
                empresa, tipo, numero, _emision(empresa, tipo, numero)):
            return False
        # Sin registro, sus boletas solo constan en el .RDI (ver registro_resumenes.reconstruir).
        return tipo != "RC" or registro_resumenes.existe(empresa.ruc, numero)

    return {d: sorted(por_doc[d]) for d in sorted(en_fecha) if vale(*d)}


def mover(origen: str, destino: str, nombres: list[str]) -> int:
    """Mueve sin pisar nunca un archivo que ya esté en destino. Devuelve cuántos movió."""
    os.makedirs(destino, exist_ok=True)
    movidos = 0
    for nombre in nombres:
        if os.path.exists(os.path.join(destino, nombre)):
            print(f"  ya existe en destino, se queda: {nombre}")
            continue
        try:
            os.rename(os.path.join(origen, nombre), os.path.join(destino, nombre))
            movidos += 1
        except FileNotFoundError:
            pass  # lo procesó alguien más entre que se listó y se movió
    return movidos


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    grupo = p.add_mutually_exclusive_group()
    grupo.add_argument("--mover", action="store_true")
    grupo.add_argument("--deshacer", metavar="CORRIDA")
    p.add_argument("--dias-facturas", type=int, default=DIAS)
    p.add_argument("--boletas-en-error", action="store_true")
    args = p.parse_args(argv)
    if args.dias_facturas < 1:
        p.error("--dias-facturas: mínimo 1")
    if args.deshacer and os.path.basename(args.deshacer) != args.deshacer:
        p.error("CORRIDA es solo el nombre de la carpeta")
    ahora = datetime.now(timezone(timedelta(hours=-5)))  # hora de Lima
    print(f"--- {ahora:%Y-%m-%d %H:%M:%S} (Lima)")
    corrida = args.deshacer or f"{ahora:%Y%m%d_%H%M%S}"
    print(f"Corrida: {corrida}" if args.mover or args.deshacer else "Solo cuenta, no mueve nada")
    for empresa in configuracion.listar_empresas():
        carpeta = os.path.join(empresa.ruta_base, "archivo_data", corrida)
        if args.deshacer:
            n = mover(carpeta, empresa.data_dir, sorted(os.listdir(carpeta))) if os.path.isdir(carpeta) else 0
            print(f"{empresa.ruc} {empresa.nombre}: {n} archivos devueltos a DATA")
            continue
        docs = elegibles(empresa, ahora.date(), args.dias_facturas, args.boletas_en_error)
        nombres = [n for lista in docs.values() for n in lista]
        total = len(os.listdir(empresa.data_dir)) if os.path.isdir(empresa.data_dir) else 0
        detalle = ", ".join(f"{t}: {n}" for t, n in sorted(Counter(t for t, _ in docs).items()))
        print(f"{empresa.ruc} {empresa.nombre}: {len(nombres)} de {total} archivos ({detalle or 'ninguno'})")
        if args.mover and nombres:
            print(f"  movidos: {mover(empresa.data_dir, carpeta, nombres)} -> {carpeta}")


if __name__ == "__main__":
    main()

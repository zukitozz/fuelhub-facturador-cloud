#!/usr/bin/env python3
"""
Lista, sin modificar nada, los comprobantes que siguen abiertos en SFS y cómo los respondería
el código de ESTE directorio cuando su sistema de origen los repita. Sirve para revisar un
cambio de reglas antes de desplegarlo: se clona la versión nueva aparte y se corre desde ahí.

    FACTURADOR_API_EMPRESAS_YAML=... FACTURADOR_API_REINTENTOS_BD=... python deploy/lista_previa.py [salida.csv]

No consulta a SUNAT ni a SFS. Trabaja sobre una copia temporal de la SQLite de reintentos.
"""
import csv
import os
import sqlite3
import sys
import tempfile
from collections import Counter
from contextlib import closing

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _copiar_reintentos(destino: str) -> None:
    origen = os.environ["FACTURADOR_API_REINTENTOS_BD"]   # obligatoria: sin ella se listaría mal
    with closing(sqlite3.connect(f"file:{origen}?mode=ro", uri=True)) as o, closing(sqlite3.connect(destino)) as d:
        o.backup(d)
    os.environ["FACTURADOR_API_REINTENTOS_BD"] = destino


def listar() -> list[dict]:
    from app import archivos, configuracion, qr, reenvio, registro_resumenes, reintentos

    filas = []
    for e in configuracion.listar_empresas():
        if not os.path.exists(e.bd_path):
            continue
        with closing(sqlite3.connect(f"file:{e.bd_path}?mode=ro", uri=True)) as c:
            abiertos = c.execute(
                "SELECT TIP_DOCU, NUM_DOCU, IND_SITU, DES_OBSE FROM DOCUMENTO WHERE NUM_RUC=? "
                "AND TIP_DOCU IN ('01','03','07','08') AND IND_SITU IN ('01','02','05','06','10')", (e.ruc,)).fetchall()
        declaradas = registro_resumenes.declaraciones(e, [n for t, n, *_ in abiertos if t == "03"])
        for tipo, numero, situ, obse in abiertos:
            xml = qr.leer_xml(e.firma_dir, e.ruc, tipo, numero)
            cabecera = (xml["fecha"], xml["total"]) if xml else archivos.leer_fecha_y_total(e.data_dir, e.ruc, tipo, numero)
            situacion, rc = declaradas.get(numero, (None, "")) if tipo == "03" else (None, "")
            dias = reintentos.dias_vencido(tipo, cabecera[0]) if cabecera else 0
            if situacion in (registro_resumenes.ACEPTADA, registro_resumenes.EN_PROCESO):
                nuevo = {registro_resumenes.ACEPTADA: "aceptado", registro_resumenes.EN_PROCESO: "enviado"}[situacion]
                nuevo = nuevo if xml else "error DECLARADA_SIN_XML"
            elif situ == "05" and reenvio.MARCA_VENCIDO in (obse or ""):
                nuevo = "sin cambio (ya anulado)"
            elif cabecera is None:
                nuevo = "sin fecha: revisar"
            elif dias:
                nuevo = "anulado" if tipo == "03" else "anulado si SUNAT no lo tiene"
            else:
                nuevo = "sin cambio (en plazo)"
            filas.append({"ruc": e.ruc, "empresa": e.nombre, "tipo": tipo, "numero": numero, "estado_sfs": situ,
                          "emision": f"{cabecera[0]:%Y-%m-%d}" if cabecera else "", "resumen": rc,
                          "quedaria": nuevo, "motivo_actual": (obse or "")[:120]})
    return filas


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        _copiar_reintentos(os.path.join(tmp, "reintentos.db"))
        filas = listar()
    if len(sys.argv) > 1:
        with open(sys.argv[1], "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(filas[0]) if filas else ["ruc"])
            w.writeheader()
            w.writerows(filas)
    for (empresa, tipo, situ, nuevo), n in sorted(Counter(
            (f["empresa"], f["tipo"], f["estado_sfs"], f["quedaria"]) for f in filas).items()):
        print(f"{empresa:30} {tipo} {situ} -> {nuevo}: {n}")
    print(f"Total abiertos: {len(filas)}")

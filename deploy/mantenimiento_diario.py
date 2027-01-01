#!/usr/bin/env python3
"""
Mantenimiento diario de disco: archiva los archivos de los comprobantes individuales
(factura, nota, resumen) que SUNAT ya cerró. Por defecto no borra nada.

Por qué hace falta: a diferencia de la boleta, que se borra sola de DATA/ y de
DOCUMENTO en el momento en que entra a un resumen (ver app/resumenes.py),
factura/nota/el propio RC nunca se limpian solos — sus archivos en DATA/ y el
.zip del CDR en RPTA/(procesados/) se quedan ahí para siempre. Con bajo volumen
no importa; con del orden de 10 mil comprobantes/mes por empresa, en pocos
meses eso son cientos de miles de archivos sueltos.

A los DIAS_HASTA_FRIO días desde que SUNAT lo cerró (mtime del .zip del CDR) empaqueta
los archivos de DATA + el CDR en un .tar.gz dentro de <ruta_base>/archivo_frio/, que es
local, y saca los originales de las carpetas de SFS. El CDR se sigue sirviendo desde ahí.

Ese .tar.gz puede ser la única copia del CDR: los de los resúmenes y las notas de boleta
no se guardan en ningún otro lado, y sin el CDR un resumen rechazado pasa por aceptado
(ver registro_resumenes._situacion_rc). Por eso solo se borra si se pide, con
FACTURADOR_API_DIAS_BORRAR_FRIO=<días en archivo_frio/>, y nunca el de un resumen.

Fila en DOCUMENTO (cambio aprobado por Jorge el 2026-11-28): las facturas y notas
aceptadas con más de DIAS_HASTA_HISTORICO días se pasan a BDHistorico.db, al lado de
la base de SFS (ver app/historico.py). Siguen consultables por GET /comprobantes/{codigo}
(cdr da null si ya no queda el archivo); el XML firmado (FIRMA/) no se toca. También
se asegura el índice (NUM_RUC, IND_SITU, TIP_DOCU) en DOCUMENTO. Antes de la primera
corrida real conviene ver cuánto movería:
    python3 deploy/mantenimiento_diario.py --simular-historico

El diseño es re-entrante sin necesitar una tabla propia de "ya procesado": una
vez que el CDR se archivó, _ruta_cdr() ya no lo encuentra en DATA/RPTA, así que
la próxima corrida simplemente lo salta.

Pensado para correr una vez al día por cron (los umbrales son en días; correrlo
con menos frecuencia los pasa de largo igual, pero sin el escalonado fino que
se buscó al definirlos). Uso:
    python3 deploy/mantenimiento_diario.py
"""
import glob
import logging
import os
import sqlite3
import sys
import tarfile
import time
from contextlib import closing

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import configuracion, consultas, historico  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

DIAS_HASTA_FRIO = 7
# Contados desde que entra a archivo_frio/, no desde el cierre. 0: no se borra nunca.
DIAS_HASTA_BORRAR = int(os.getenv("FACTURADOR_API_DIAS_BORRAR_FRIO", "0"))
DIAS_HASTA_HISTORICO = int(os.getenv("FACTURADOR_API_DIAS_HISTORICO", historico.DIAS_POR_DEFECTO))

# La boleta no entra acá: ya se borra sola al consumirse en un resumen (ver
# app/resumenes.py) — para cuando esto corre, ya no queda ninguna fila suya en
# DOCUMENTO que mirar.
_TIPOS_A_MANTENER = ("01", "07", "08", "RC")

_SEG_POR_DIA = 86400


def _documentos_cerrados(bd_path: str, ruc: str) -> list[tuple[str, str]]:
    if not os.path.exists(bd_path):
        return []
    marcas_tipo = ",".join("?" * len(_TIPOS_A_MANTENER))
    marcas_estado = ",".join("?" * len(consultas._ESTADOS_CON_CDR))
    with closing(sqlite3.connect(bd_path)) as conexion:
        return conexion.execute(
            f"SELECT TIP_DOCU, NUM_DOCU FROM DOCUMENTO WHERE NUM_RUC=? "
            f"AND TIP_DOCU IN ({marcas_tipo}) AND IND_SITU IN ({marcas_estado})",
            (ruc, *_TIPOS_A_MANTENER, *consultas._ESTADOS_CON_CDR),
        ).fetchall()


def _ruta_cdr(empresa, ruc: str, tipo: str, numero: str) -> str | None:
    """Mismo orden de búsqueda que consultas.obtener_cdr_xml: procesados/
    primero (donde queda el CDR ya revisado), RPTA/ directo después."""
    nombre = f"R{ruc}-{tipo}-{numero}.zip"
    for carpeta in (empresa.procesados_dir, empresa.rpta_dir):
        ruta = os.path.join(carpeta, nombre)
        if os.path.exists(ruta):
            return ruta
    return None


def _archivos_data(empresa, ruc: str, tipo: str, numero: str) -> list[str]:
    return glob.glob(os.path.join(empresa.data_dir, f"{ruc}-{tipo}-{numero}.*"))


def _mover_a_frio(empresa, ruc: str, tipo: str, numero: str, ruta_cdr: str) -> None:
    archivos = _archivos_data(empresa, ruc, tipo, numero) + [ruta_cdr]
    frio_dir = os.path.join(empresa.ruta_base, "archivo_frio")
    os.makedirs(frio_dir, exist_ok=True)
    destino = os.path.join(frio_dir, f"{ruc}-{tipo}-{numero}.tar.gz")
    if os.path.exists(destino):
        logger.warning("%s-%s ya estaba en frío: se queda donde está", tipo, numero)
        return
    with tarfile.open(destino + ".tmp", "w:gz") as tar:
        for archivo in archivos:
            tar.add(archivo, arcname=os.path.basename(archivo))
    os.replace(destino + ".tmp", destino)
    for archivo in archivos:
        os.remove(archivo)
    logger.info("Archivado a frío: %s-%s (%d archivos)", tipo, numero, len(archivos))


def _archivos_ya_en_frio(empresa, tipo: str, numero: str) -> bool:
    """La fila solo pasa al histórico cuando sus archivos ya salieron de DATA/RPTA: este
    script los encuentra recorriendo DOCUMENTO, así que sin fila quedarían ahí para siempre."""
    return (_ruta_cdr(empresa, empresa.ruc, tipo, numero) is None
            and not _archivos_data(empresa, empresa.ruc, tipo, numero))


def procesar_empresa(empresa) -> None:
    ahora = time.time()

    for tipo, numero in _documentos_cerrados(empresa.bd_path, empresa.ruc):
        ruta_cdr = _ruta_cdr(empresa, empresa.ruc, tipo, numero)
        if not ruta_cdr:
            continue  # ya archivado antes, o sin CDR en disco todavía
        edad_dias = (ahora - os.path.getmtime(ruta_cdr)) / _SEG_POR_DIA
        if edad_dias < DIAS_HASTA_FRIO:
            continue
        try:
            _mover_a_frio(empresa, empresa.ruc, tipo, numero, ruta_cdr)
        except OSError:
            logger.exception("No se pudo archivar %s-%s a frío", tipo, numero)

    frio_dir = os.path.join(empresa.ruta_base, "archivo_frio")
    for ruta in glob.glob(os.path.join(frio_dir, "*.tar.gz")) if DIAS_HASTA_BORRAR > 0 else []:
        if os.path.basename(ruta).startswith(f"{empresa.ruc}-RC-"):
            continue
        edad_dias = (ahora - os.path.getmtime(ruta)) / _SEG_POR_DIA
        if edad_dias < DIAS_HASTA_BORRAR:
            continue
        try:
            os.remove(ruta)
            logger.info("Borrado definitivo: %s", os.path.basename(ruta))
        except OSError:
            logger.exception("No se pudo borrar %s", ruta)

    # Al final, cuando los archivos de lo cerrado ya pasaron a frío: índice y histórico.
    # Un fallo acá (p.ej. SFS con la base bloqueada) no debe frenar a las demás empresas.
    try:
        historico.asegurar_indice(empresa.bd_path)
        r = historico.archivar_aceptados(empresa.bd_path, empresa.ruc, DIAS_HASTA_HISTORICO,
                                         listo=lambda t, n: _archivos_ya_en_frio(empresa, t, n))
        logger.info("Histórico %s: %d facturas/notas aceptadas con más de %d días movidas "
                    "(%d sin fecha legible, se quedan)", empresa.ruc, r["archivados"],
                    DIAS_HASTA_HISTORICO, r["sin_fecha"])
    except Exception:
        logger.exception("No se pudo pasar al histórico lo de %s", empresa.ruc)


def main() -> None:
    simular = "--simular-historico" in sys.argv[1:]
    for empresa in configuracion.listar_empresas():
        logger.info("Mantenimiento de %s (%s)...", empresa.ruc, empresa.nombre)
        if simular:  # solo informa lo que pasaría al histórico; no toca archivos ni filas
            r = historico.archivar_aceptados(empresa.bd_path, empresa.ruc, DIAS_HASTA_HISTORICO, simular=True,
                                             listo=lambda t, n, e=empresa: _archivos_ya_en_frio(e, t, n))
            logger.info("Histórico %s: movería %d (%d sin fecha legible)", empresa.ruc, r["candidatos"], r["sin_fecha"])
            continue
        procesar_empresa(empresa)


if __name__ == "__main__":
    main()

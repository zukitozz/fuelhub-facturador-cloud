"""
Qué boletas entraron en cada resumen diario (RC), y qué corridas del envío automático
ya se hicieron (app/resumen_automatico.py).

Por qué existe: al enviarse un resumen, SFS borra de su bandeja las boletas que declara
(ver app/resumenes.py), y el RC no guarda la relación. Quien emitió la boleta necesita
saber en qué resumen quedó y cómo le fue a ese resumen; antes lo recibía en la respuesta
del POST, pero con el envío automático nadie recibe esa respuesta. Se guarda acá, en la
misma SQLite del seguimiento de reintentos (FACTURADOR_API_REINTENTOS_BD).

Los resúmenes anteriores a este registro se reconstruyen de su archivo .RDI en DATA, que
tiene una línea por boleta (ver reconstruir()).
"""
import json
import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import closing

from . import consultas, ticket_resumen

logger = logging.getLogger(__name__)

_RAIZ_PROYECTO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_lock = threading.Lock()


def _ruta() -> str:
    # La misma base que app/reintentos.py (un solo archivo vivo del servidor).
    return os.getenv("FACTURADOR_API_REINTENTOS_BD", os.path.join(_RAIZ_PROYECTO, "reintentos.db"))


def _conectar() -> sqlite3.Connection:
    ruta = _ruta()
    os.makedirs(os.path.dirname(ruta) or ".", exist_ok=True)
    conexion = sqlite3.connect(ruta, timeout=10)
    conexion.row_factory = sqlite3.Row
    conexion.executescript(
        "CREATE TABLE IF NOT EXISTS resumenes_enviados ("
        "ruc TEXT NOT NULL, numeracion_rc TEXT NOT NULL, fecha_referencia TEXT, enviado_en INTEGER NOT NULL, "
        "boletas TEXT NOT NULL, PRIMARY KEY (ruc, numeracion_rc));"
        "CREATE TABLE IF NOT EXISTS boletas_resumen ("
        "ruc TEXT NOT NULL, numero TEXT NOT NULL, numeracion_rc TEXT NOT NULL, PRIMARY KEY (ruc, numero));"
        "CREATE TABLE IF NOT EXISTS corridas_resumen ("
        "ruc TEXT NOT NULL, fecha TEXT NOT NULL, estado TEXT NOT NULL, intentos INTEGER NOT NULL, "
        "proximo INTEGER, detalle TEXT, PRIMARY KEY (ruc, fecha));"
    )
    return conexion


def _consultar(sql: str, parametros: tuple = ()) -> list[dict]:
    with _lock, closing(_conectar()) as conexion:
        return [dict(r) for r in conexion.execute(sql, parametros).fetchall()]


def guardar(ruc: str, numeracion_rc: str, fecha_referencia: str | None, boletas: list[str],
            enviado_en: int | None = None) -> None:
    with _lock, closing(_conectar()) as conexion:
        conexion.execute(
            "INSERT OR REPLACE INTO resumenes_enviados VALUES (?,?,?,?,?)",
            (ruc, numeracion_rc, fecha_referencia, enviado_en or int(time.time()), json.dumps(boletas)))
        conexion.executemany(
            "INSERT OR REPLACE INTO boletas_resumen VALUES (?,?,?)",
            [(ruc, b, numeracion_rc) for b in boletas])
        conexion.commit()


def listar(ruc: str, desde_epoch: int | None = None, limite: int = 100) -> list[dict]:
    """Los resúmenes registrados de esa empresa, el más reciente primero."""
    filas = _consultar(
        "SELECT * FROM resumenes_enviados WHERE ruc=? AND enviado_en>=? ORDER BY enviado_en DESC, numeracion_rc DESC LIMIT ?",
        (ruc, desde_epoch or 0, limite))
    for f in filas:
        f["boletas"] = json.loads(f["boletas"])
    return filas


# Qué dice el conjunto de resúmenes que llevaron una boleta (ver declaraciones).
ACEPTADA, EN_PROCESO, RECHAZADA = "aceptada", "en_proceso", "rechazada"
_PRIORIDAD = {ACEPTADA: 3, EN_PROCESO: 2, RECHAZADA: 1}


def _situacion_rc(empresa, numeracion_rc: str) -> str | None:
    """
    Cómo quedó un resumen: ACEPTADA, EN_PROCESO, RECHAZADA, o None si no llegó a salir ('01'/'02').
    El CDR manda sobre el estado de SFS: ticket_resumen cierra en '03' tanto un resumen
    aceptado como uno rechazado. Sin fila en SFS no se sabe cómo terminó: cuenta como en
    proceso, para no declarar dos veces.
    """
    ruc = empresa.ruc
    cdr = consultas.obtener_cdr_xml(empresa.rpta_dir, empresa.procesados_dir, ruc, "RC", numeracion_rc)
    codigo = re.search(r"<(?:\w+:)?ResponseCode[^>]*>\s*(\d+)\s*<", cdr or "")
    if codigo:
        # 0: aceptado; 4000 en adelante: aceptado con observaciones; el resto, rechazo.
        return ACEPTADA if int(codigo.group(1)) == 0 or int(codigo.group(1)) >= 4000 else RECHAZADA
    fila = consultas.consultar_estado(empresa.bd_path, ruc, "RC", numeracion_rc)
    if fila is None:
        return EN_PROCESO
    if fila["ind_situ"] in consultas._ESTADOS_CON_CDR:
        return ACEPTADA
    if fila["ind_situ"] in ("01", "02"):
        return None
    if fila["ind_situ"] in ("05", "06", "10"):
        # Con ticket SUNAT lo recibió y falta su veredicto, aunque SFS lo dé por fallido.
        return EN_PROCESO if ticket_resumen._obtener_ticket(empresa.bd_path, ruc, numeracion_rc) else RECHAZADA
    return EN_PROCESO


def declaraciones(empresa, numeros: list[str]) -> dict[str, tuple[str, str]]:
    """
    {boleta: (situación, RC)} de las que constan en algún resumen. Una boleta puede haber
    ido en varios (el primero falló y se volvió a declarar): se miran todos y gana el
    aceptado, luego el que está en proceso y al final el rechazado; a igualdad, el último.
    """
    buscadas = set(numeros)
    if not buscadas:
        return {}
    sql, parametros = "SELECT numeracion_rc, boletas FROM resumenes_enviados WHERE ruc=?", [empresa.ruc]
    if len(buscadas) == 1:
        sql += " AND instr(boletas, ?) > 0"
        parametros.append(json.dumps(numeros[0]))
    mejores: dict[str, tuple[str, str]] = {}
    for fila in _consultar(sql + " ORDER BY enviado_en DESC, numeracion_rc DESC", tuple(parametros)):
        suyas = buscadas.intersection(json.loads(fila["boletas"]))
        situacion = _situacion_rc(empresa, fila["numeracion_rc"]) if suyas else None
        if situacion is None:
            continue
        for numero in suyas:
            if numero not in mejores or _PRIORIDAD[situacion] > _PRIORIDAD[mejores[numero][0]]:
                mejores[numero] = (situacion, fila["numeracion_rc"])
    return mejores


def declaracion(empresa, numero: str) -> tuple[str, str] | None:
    return declaraciones(empresa, [numero]).get(numero)


def existe(ruc: str, numeracion_rc: str) -> bool:
    return bool(_consultar("SELECT 1 FROM resumenes_enviados WHERE ruc=? AND numeracion_rc=?", (ruc, numeracion_rc)))


def reconstruir(empresa, numeraciones_rc: list[str]) -> int:
    """
    Registra los resúmenes que la bandeja de SFS conoce pero este registro no (los enviados
    antes de que existiera), leyendo las boletas de su .RDI en DATA. Devuelve cuántos.
    Línea del .RDI: fecha_emision|fecha_resumen|03|<boleta>|...  (ver dominio/resumen_diario.py)
    """
    nuevos = 0
    for numeracion in numeraciones_rc:
        if existe(empresa.ruc, numeracion):
            continue
        sin_prefijo = numeracion[3:] if numeracion.startswith("RC-") else numeracion
        ruta = os.path.join(empresa.data_dir, f"{empresa.ruc}-RC-{sin_prefijo}.RDI")
        try:
            with open(ruta, encoding="utf-8") as fh:
                lineas = [l.rstrip("\n").split("|") for l in fh if l.strip()]
            # Una línea con estado 3 (columna 23) es la anulación de una boleta declarada en
            # otro resumen (ver app/anulaciones.py): no se registra como declarada acá.
            boletas = [c[3] for c in lineas if len(c) > 3 and not (len(c) > 22 and c[22] == "3")]
            fecha_ref = lineas[0][0] if lineas else None
        except (OSError, IndexError):
            continue
        if boletas:
            guardar(empresa.ruc, numeracion, fecha_ref, boletas, enviado_en=int(os.path.getmtime(ruta)))
            nuevos += 1
            logger.info("%s %s: registro reconstruido desde su .RDI (%s boletas)", empresa.ruc, numeracion, len(boletas))
    return nuevos


# --- corridas diarias del envío automático -------------------------------------------------

def corrida(ruc: str, fecha: str) -> dict | None:
    filas = _consultar("SELECT * FROM corridas_resumen WHERE ruc=? AND fecha=?", (ruc, fecha))
    return filas[0] if filas else None


def guardar_corrida(ruc: str, fecha: str, estado: str, intentos: int, proximo: int | None, detalle: str = "") -> None:
    with _lock, closing(_conectar()) as conexion:
        conexion.execute("INSERT OR REPLACE INTO corridas_resumen VALUES (?,?,?,?,?,?)",
                         (ruc, fecha, estado, intentos, proximo, detalle[:1000]))
        conexion.commit()

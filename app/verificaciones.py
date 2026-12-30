"""
Lo que se sabe de un comprobante problemático entre un intento y el siguiente, en la misma
SQLite de app/reintentos.py (sobrevive a los reinicios de cada despliegue):

  - La espera. Un comprobante que no se pudo verificar en SUNAT (NO_VERIFICABLE), o que SFS
    no procesó (SFS_DOCUMENTO), no se vuelve a intentar hasta `proximo_intento`: 15 min,
    30 min, 1 h y 2 h como máximo. Entretanto se responde lo guardado. Se anula si cambian
    sus datos (huella) o la credencial de consulta.
  - El envío iniciado: la hora en que se llamó a enviarXML. Si no quedó un resultado final,
    SUNAT pudo haberlo recibido y hay que preguntarle antes de reenviar.
  - La confirmación: SUNAT dijo que lo tiene (aceptado o de baja). Es definitiva: no se le
    vuelve a preguntar.

`consultar` es la única puerta a la consulta integrada para decidir un reenvío; la usan el
POST y el ciclo automático.
"""
import hashlib
import logging
import os
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta

from . import alertas, archivos, configuracion, consulta_integrada, qr

logger = logging.getLogger(__name__)

NO_VERIFICABLE, SFS_DOCUMENTO = alertas.NO_VERIFICABLE, alertas.SFS_DOCUMENTO
DESCRIPCIONES = {
    NO_VERIFICABLE: "La consulta a SUNAT no respondió o fue rechazada",
    SFS_DOCUMENTO: "El facturador no pudo procesar este comprobante",
}
ESPERAS_SEG = (15 * 60, 30 * 60, 60 * 60, 2 * 60 * 60)
# Un "no existe" a menos de esto del envío no prueba nada: podría seguir en curso.
ENVIO_RECIENTE_SEG = 2 * 60
# Consultas seguidas sin respuesta que alcanzan para dar por caída a SUNAT en un ciclo.
MAX_FALLOS_RED_CICLO = 3

_RAIZ_PROYECTO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_COLUMNAS = ("ruc", "tipo", "numero", "motivo", "detalle", "fallos", "proximo_intento", "huella",
             "credencial", "envio_iniciado", "confirmado", "confirmado_detalle")
_lock = threading.Lock()
_fallos_red_ciclo = 0


def _ahora() -> int:
    return int(time.time())


def _conectar() -> sqlite3.Connection:
    ruta = os.getenv("FACTURADOR_API_REINTENTOS_BD", os.path.join(_RAIZ_PROYECTO, "reintentos.db"))
    os.makedirs(os.path.dirname(ruta) or ".", exist_ok=True)
    conexion = sqlite3.connect(ruta, timeout=10)
    conexion.row_factory = sqlite3.Row
    conexion.execute(
        "CREATE TABLE IF NOT EXISTS verificaciones ("
        "ruc TEXT NOT NULL, tipo TEXT NOT NULL, numero TEXT NOT NULL, motivo TEXT, detalle TEXT, "
        "fallos INTEGER NOT NULL DEFAULT 0, proximo_intento INTEGER, huella TEXT, credencial TEXT, "
        "envio_iniciado INTEGER, confirmado TEXT, confirmado_detalle TEXT, "
        "PRIMARY KEY (ruc, tipo, numero))")
    return conexion


def obtener(ruc: str, tipo: str, numero: str) -> dict | None:
    with _lock, closing(_conectar()) as conexion:
        fila = conexion.execute("SELECT * FROM verificaciones WHERE ruc=? AND tipo=? AND numero=?",
                                (ruc, tipo, numero)).fetchone()
    return dict(fila) if fila else None


def _actualizar(ruc: str, tipo: str, numero: str, **campos) -> None:
    assert set(campos) <= set(_COLUMNAS)
    with _lock, closing(_conectar()) as conexion, conexion:
        conexion.execute("INSERT OR IGNORE INTO verificaciones (ruc, tipo, numero) VALUES (?,?,?)",
                         (ruc, tipo, numero))
        conexion.execute(
            f"UPDATE verificaciones SET {', '.join(f'{c}=?' for c in campos)} WHERE ruc=? AND tipo=? AND numero=?",
            (*campos.values(), ruc, tipo, numero))


# --- espera ---------------------------------------------------------------------------------

def huella(fecha: datetime, total: float, num_receptor: str) -> str:
    return hashlib.sha256(f"{fecha:%Y-%m-%d}|{total:.2f}|{num_receptor.strip()}".encode()).hexdigest()[:16]


def _credencial(empresa) -> str:
    """Resumen de los client_id con que se consultaría hoy; nunca el secreto."""
    ids = [c.client_id for c in configuracion.credenciales_consulta_candidatas(empresa)]
    return hashlib.sha256("|".join(ids).encode()).hexdigest()[:16]


def en_espera(empresa, tipo: str, numero: str, huella_actual: str | None = None) -> dict | None:
    """La verificación guardada, con `segundos` restantes, si todavía no toca reintentar."""
    fila = obtener(empresa.ruc, tipo, numero)
    if not fila or not fila["proximo_intento"] or fila["proximo_intento"] <= _ahora():
        return None
    if huella_actual and fila["huella"] and huella_actual != fila["huella"]:
        return None
    if fila["motivo"] == NO_VERIFICABLE and fila["credencial"] != _credencial(empresa):
        return None
    return dict(fila, segundos=fila["proximo_intento"] - _ahora())


def fallo(empresa, tipo: str, numero: str, motivo: str, detalle: str,
          huella_actual: str | None = None, espera: int | None = None) -> int:
    """Anota el fallo y devuelve cuántos segundos esperar. Con `espera` es un plazo puntual
    que no agranda los siguientes."""
    previo = obtener(empresa.ruc, tipo, numero) or {}
    otra = huella_actual and previo.get("huella") and huella_actual != previo["huella"]
    fallos = 0 if otra else previo.get("fallos") or 0
    if espera is None:
        espera = ESPERAS_SEG[min(fallos, len(ESPERAS_SEG) - 1)]
        fallos += 1
        alertas.emitir(motivo, empresa.ruc, f"{tipo}-{numero}: {detalle}")
    _actualizar(empresa.ruc, tipo, numero, motivo=motivo, detalle=detalle, fallos=fallos,
                proximo_intento=_ahora() + espera, huella=huella_actual or previo.get("huella"),
                credencial=_credencial(empresa))
    return espera


def limpiar(ruc: str, tipo: str, numero: str) -> None:
    """El comprobante avanzó: ni espera ni envío pendiente de aclarar."""
    if obtener(ruc, tipo, numero):
        _actualizar(ruc, tipo, numero, motivo=None, detalle=None, fallos=0, proximo_intento=None,
                    envio_iniciado=None)


# --- envío iniciado -------------------------------------------------------------------------

def iniciar_envio(ruc: str, tipo: str, numero: str) -> None:
    _actualizar(ruc, tipo, numero, envio_iniciado=_ahora())


def olvidar_envio(ruc: str, tipo: str, numero: str) -> None:
    """El envío que se iba a hacer no llegó a salir (ni siquiera hubo conexión con SFS)."""
    _actualizar(ruc, tipo, numero, envio_iniciado=None)


def envio_iniciado(ruc: str, tipo: str, numero: str) -> int | None:
    return (obtener(ruc, tipo, numero) or {}).get("envio_iniciado")


# --- consulta a SUNAT -----------------------------------------------------------------------

def confirmado(ruc: str, tipo: str, numero: str) -> tuple[str, str] | None:
    """(ACEPTADO | ANULADO, detalle) si SUNAT ya confirmó que lo tiene."""
    fila = obtener(ruc, tipo, numero)
    return (fila["confirmado"], fila["confirmado_detalle"] or "") if fila and fila["confirmado"] else None


def nuevo_ciclo() -> None:
    global _fallos_red_ciclo
    _fallos_red_ciclo = 0


def sunat_caida_en_ciclo() -> bool:
    return _fallos_red_ciclo >= MAX_FALLOS_RED_CICLO


def _declarado(empresa, tipo: str, numero: str, fecha: datetime, total: float) -> tuple[datetime, float]:
    """Fecha y total con que el comprobante pudo llegar a SUNAT: los del XML firmado; si no
    hay, los de DATA; y si tampoco, los que se pasan. Los del payload no bastan: si se
    corrigieron, SUNAT respondería "no existe" por el que ya tiene."""
    datos = qr.leer_xml(empresa.firma_dir, empresa.ruc, tipo, numero)
    if datos:
        return datos["fecha"], datos["total"]
    return archivos.leer_fecha_y_total(empresa.data_dir, empresa.ruc, tipo, numero) or (fecha, total)


def consultar(empresa, tipo: str, numero: str, fecha: datetime, total: float,
              huella_actual: str | None = None, automatico: bool = False) -> tuple[str, str]:
    """
    (estado, detalle) de consulta_integrada para decidir un reenvío. NO_EXISTE solo si SUNAT
    lo negó con la fecha declarada Y con la del día anterior (hubo facturas que salieron con
    un día menos), y si el último envío no es reciente. Un DESCONOCIDO queda en espera.
    """
    global _fallos_red_ciclo
    ruc = empresa.ruc
    previo = confirmado(ruc, tipo, numero)
    if previo:
        return previo
    if automatico and sunat_caida_en_ciclo():
        return consulta_integrada.DESCONOCIDO, "SUNAT no responde; se deja para el próximo ciclo"

    fecha, total = _declarado(empresa, tipo, numero, fecha, total)
    serie, correlativo = numero.split("-", 1) if "-" in numero else ("0000", numero)
    for dia in (fecha, fecha - timedelta(days=1)):
        estado, detalle = consulta_integrada.consultar_comprobante(
            empresa, ruc, tipo, serie, correlativo, dia, total)
        if estado != consulta_integrada.NO_EXISTE:
            break
    if automatico:
        sin_respuesta = estado == consulta_integrada.DESCONOCIDO and not consulta_integrada.es_rechazo(detalle)
        _fallos_red_ciclo = _fallos_red_ciclo + 1 if sin_respuesta else 0

    if estado in (consulta_integrada.ACEPTADO, consulta_integrada.ANULADO):
        _actualizar(ruc, tipo, numero, confirmado=estado, confirmado_detalle=detalle)
        limpiar(ruc, tipo, numero)
        return estado, detalle
    if estado == consulta_integrada.NO_EXISTE:
        iniciado = envio_iniciado(ruc, tipo, numero)
        falta = ENVIO_RECIENTE_SEG - (_ahora() - iniciado) if iniciado else 0
        if falta <= 0:
            return estado, detalle
        estado, detalle = consulta_integrada.DESCONOCIDO, "SUNAT aún no lo registra y el envío es reciente"
        fallo(empresa, tipo, numero, NO_VERIFICABLE, detalle, huella_actual, espera=falta)
        return estado, detalle
    fallo(empresa, tipo, numero, NO_VERIFICABLE, f"{estado}: {detalle}", huella_actual)
    return estado, detalle

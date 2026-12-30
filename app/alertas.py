"""
Avisos para quien administra el servicio, no para quien emite. `emitir` avisa como máximo
una vez por tipo y empresa cada hora; lo que pase entretanto se cuenta y va en el siguiente.

Cada aviso queda en el log y en el registro de rechazos (origen "alerta"). Además, si está
FACTURADOR_API_ALERTAS_URL, se manda ahí como POST JSON {tipo, ruc, detalle, cantidad}. Un
aviso que no se puede entregar nunca afecta al comprobante. Sin claves ni datos de clientes.
"""
import json
import logging
import os
import threading
import time
import urllib.request

from . import rechazos

logger = logging.getLogger(__name__)

CREDENCIAL_RECHAZADA = "CREDENCIAL_RECHAZADA"
NO_VERIFICABLE = "NO_VERIFICABLE"
SFS_DOCUMENTO = "SFS_DOCUMENTO"
SERVICIO_NO_DISPONIBLE = "SERVICIO_NO_DISPONIBLE"

INTERVALO_SEG = 60 * 60
_TIMEOUT_SEG = 5

_lock = threading.Lock()
_ultimas: dict[tuple, float] = {}
_acumuladas: dict[tuple, int] = {}


def _enviar(url: str, cuerpo: dict) -> None:
    try:
        req = urllib.request.Request(url, data=json.dumps(cuerpo).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=_TIMEOUT_SEG):
            pass
    except Exception as e:
        # Sin la URL: puede llevar una clave.
        logger.warning("No se pudo entregar la alerta %s: %s", cuerpo["tipo"], type(e).__name__)


def emitir(tipo: str, ruc: str, detalle: str) -> bool:
    """True si avisó; False si solo la contó."""
    clave, ahora = (tipo, ruc), time.monotonic()
    with _lock:
        _acumuladas[clave] = _acumuladas.get(clave, 0) + 1
        ultima = _ultimas.get(clave)
        if ultima is not None and ahora - ultima < INTERVALO_SEG:
            return False
        _ultimas[clave] = ahora
        cantidad = _acumuladas.pop(clave)
    logger.error("ALERTA %s %s (%s): %s", tipo, ruc, cantidad, detalle)
    rechazos.registrar(ruc, f"ALERTA-{tipo}", "alerta", detalle, "alerta", detalle={"cantidad": cantidad})
    url = os.getenv("FACTURADOR_API_ALERTAS_URL")
    if url:
        threading.Thread(target=_enviar, daemon=True, args=(
            url, {"tipo": tipo, "ruc": ruc, "detalle": detalle, "cantidad": cantidad})).start()
    return True

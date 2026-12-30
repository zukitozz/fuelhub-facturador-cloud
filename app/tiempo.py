"""
Límite total de un POST. La estación corta a los 120 s; si el servidor siguiera trabajando
después, ella daría el envío por perdido sin saber cómo terminó. Cada llamada de red pide
acá cuánto puede esperar, y nunca recibe más de lo que queda.

Solo rige dentro de un `con_limite(...)`; el hilo automático (app/ciclo.py) no lo usa.
"""
import time
from contextlib import contextmanager
from contextvars import ContextVar

LIMITE_POST_SEG = 100
# Lo que se guarda para preguntarle a SUNAT si el SFS falla (token + 2 fechas, ver
# consulta_integrada._TIMEOUT_SEG): las llamadas al SFS no pueden consumirlo.
RESERVA_CONSULTA_SEG = 30
_MINIMO_SEG = 0.5

_fin: ContextVar[float | None] = ContextVar("fin_del_post", default=None)


class SinTiempo(Exception):
    """Se agotó el límite del POST."""


@contextmanager
def con_limite(segundos: float = LIMITE_POST_SEG):
    marca = _fin.set(time.monotonic() + segundos)
    try:
        yield
    finally:
        _fin.reset(marca)


def acotar(segundos: float, reserva: float = 0) -> float:
    """`segundos`, o lo que quede del límite (menos `reserva`) si es menos."""
    fin = _fin.get()
    if fin is None:
        return segundos
    queda = fin - time.monotonic() - reserva
    if queda < _MINIMO_SEG:
        raise SinTiempo("se agotó el tiempo del envío")
    return min(segundos, queda)

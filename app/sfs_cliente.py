"""
Cliente HTTP del SFS de UNA empresa (su base_url, http://localhost:<puerto_sfs>).
Es la versión parametrizada de sfs/api.py: misma secuencia de llamadas
(ActualizarPantalla -> GenerarComprobante -> enviarXML) que ya usa el daemon, pero
recibiendo el host como argumento en vez de leerlo de SFS_BASE_URL en config.py —
acá hay una instancia de SFS por empresa, no una sola global.

Nota sobre por qué no hace falta tocar la SQLite de SFS para esto (a diferencia de
sfs/bd.py): cada respuesta de SFS ya trae el estado actual del documento en
"listaBandejaFacturador" — lo mismo que una fila de DOCUMENTO, pero sin abrir la
base. Confirmado en las pruebas manuales de la migración (ver memoria):
GenerarComprobante.htm y enviarXML.htm devuelven ind_situ/des_obse/fec_gene/fec_envi
del documento recién procesado.

Excepción (2026-11-28): con bandejas grandes esa lista llega incompleta, así que si el
documento no aparece se lee su estado de la SQLite de SFS (ver _fila_o_bd) antes de
dar error.
"""
import http.client
import json
import threading
import time
import urllib.error
import urllib.request

from . import consultas, tiempo

_TIMEOUT_SEG = 30
_ESPERA_XML_SEG = 2  # mismo valor que config.py: tiempo que tarda SFS en generar el XML tras registrarlo


# Para saber si SFS sigue vivo tras una respuesta dudosa. Con la bandeja de Pachacútec
# ActualizarPantalla tarda de 8 a 14 s (medido el 30/12/2026): menos que esto daría falsas caídas.
_TIMEOUT_PRUEBA_SEG = 20
# Documentos distintos seguidos sin respuesta (con SFS vivo) que alcanzan para decir que el
# problema es del servicio y no de cada comprobante.
MAX_DOCUMENTOS_DUDOSOS = 3
_ENVIAR = "api/enviarXML.htm"


class SfsError(Exception):
    """SFS no pudo procesar el documento. Ver las dos clases de abajo.

    envio_intentado: si se llegó a llamar a enviarXML, SUNAT pudo haberlo recibido y hay
    que preguntarle antes de dar el envío por perdido.
    documento_dudoso: el fallo pudo ser de este documento, así que también él debe esperar."""
    envio_intentado = True
    documento_dudoso = False


class SfsNoDisponible(SfsError):
    """El servicio no responde: ningún comprobante de la empresa puede salir ahora."""


class SfsDocumento(SfsError):
    """SFS funciona, pero no pudo con ESTE documento: los demás pueden seguir."""
    documento_dudoso = True


class _Dudoso(Exception):
    """Sin respuesta útil, y no se sabe si por el servicio o por el documento."""


_dudosos: dict[str, set] = {}   # base_url -> documentos sin respuesta desde el último éxito
_lock_dudosos = threading.Lock()


def _exito(base_url: str) -> None:
    with _lock_dudosos:
        _dudosos.pop(base_url, None)


def _anotar_dudoso(base_url: str, documento: tuple) -> int:
    with _lock_dudosos:
        documentos = _dudosos.setdefault(base_url, set())
        documentos.add(documento)
        return len(documentos)


def _post(base_url: str, path: str, payload: dict, timeout: float = _TIMEOUT_SEG,
          reserva: float = tiempo.RESERVA_CONSULTA_SEG) -> dict:
    """SfsNoDisponible si no se pudo ni conectar; _Dudoso si conectó y no respondió bien."""
    url = f"{base_url}/{path}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=tiempo.acotar(timeout, reserva)) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        if e.code < 500:
            raise SfsNoDisponible(f"SFS no disponible en {url}: {e}") from e
        raise _Dudoso(f"SFS respondió HTTP {e.code} en {path}") from e
    except urllib.error.URLError as e:
        if isinstance(e.reason, (TimeoutError, ConnectionResetError)):
            raise _Dudoso(f"SFS no respondió a tiempo en {path}: {e.reason}") from e
        raise SfsNoDisponible(f"SFS no disponible en {url}: {e}") from e
    except (OSError, http.client.HTTPException, tiempo.SinTiempo) as e:   # TimeoutError y cortes al leer
        raise _Dudoso(f"SFS no respondió a tiempo en {path}: {e}") from e
    except ValueError as e:   # JSON o texto ilegible
        raise _Dudoso(f"Respuesta de SFS no es JSON válido ({path}): {e}") from e


def _post_documento(base_url: str, path: str, payload: dict) -> dict:
    """
    _post de un documento. Una respuesta dudosa se aclara probando si SFS sigue vivo: si no
    lo está, SfsNoDisponible; si lo está, SfsDocumento, salvo que ya sean varios documentos
    seguidos en la misma situación.
    """
    enviando = path == _ENVIAR
    try:
        return _post(base_url, path, payload)
    except SfsNoDisponible as e:
        e.envio_intentado = False   # no hubo conexión: nada salió
        raise
    except _Dudoso as e:
        try:
            vivo = sincronizar_bandeja(base_url, timeout=_TIMEOUT_PRUEBA_SEG, reserva=0)
        except SfsNoDisponible:
            vivo = False
        documento = (payload["num_ruc"], payload["tip_docu"], payload["num_docu"])
        if vivo and _anotar_dudoso(base_url, documento) < MAX_DOCUMENTOS_DUDOSOS:
            error = SfsDocumento(str(e))
        else:
            error = SfsNoDisponible(str(e))
            error.documento_dudoso = vivo
        error.envio_intentado = enviando
        raise error from e



def _fila_documento(respuesta: dict, ruc: str, tipo: str, numero: str) -> dict | None:
    for fila in respuesta.get("listaBandejaFacturador") or []:
        if (fila.get("num_ruc"), fila.get("tip_docu"), fila.get("num_docu")) == (ruc, tipo, numero):
            return fila
    return None


def _fila_o_bd(respuesta: dict, bd_path: str | None, ruc: str, tipo: str, numero: str) -> dict | None:
    """
    La fila del documento en la respuesta de SFS y, si no viene, su estado leído directo
    de la SQLite de SFS. La lista "listaBandejaFacturador" no es confiable con bandejas
    grandes: el 2026-11-28 la B003-248733 de Pachacútec (bandeja de ~4.700 documentos)
    no vino en la lista aunque SFS sí la tenía en '02', y la estación la reintentó 62
    veces con 502. La SQLite es la fuente de verdad (la misma que usa el reintento).
    Solo la bandeja viva: un documento en el histórico no es uno que SFS acabe de procesar.
    """
    fila = _fila_documento(respuesta, ruc, tipo, numero)
    if fila is None and bd_path:
        fila = consultas.consultar_estado(bd_path, ruc, tipo, numero, incluir_historico=False)
    return fila


def sincronizar_bandeja(base_url: str, timeout: float = _TIMEOUT_SEG,
                        reserva: float = tiempo.RESERVA_CONSULTA_SEG) -> bool:
    """Fuerza a SFS a releer su carpeta DATA. Ver el docstring largo del equivalente
    en sfs/api.py:sincronizar_bandeja_sfs — resume por qué hace falta este endpoint
    puntual y no otro. No depende de ningún documento: si falla, SFS no está disponible."""
    try:
        r = _post(base_url, "api/ActualizarPantalla.htm", {}, timeout, reserva)
    except _Dudoso as e:
        raise SfsNoDisponible(str(e)) from e
    return r.get("validacion") == "EXITO"


def generar(base_url: str, ruc: str, tipo: str, numero: str, bd_path: str | None = None) -> dict:
    """
    Sincroniza y genera (firma) el XML, SIN enviarlo a SUNAT. Devuelve la fila de
    DOCUMENTO tal como la reporta SFS (ind_situ, des_obse, fec_gene, ...).

    Es el único paso válido para una BOLETA: ver TIPOS_SIN_ENVIO_INDIVIDUAL más
    abajo para el porqué. El documento queda firmado y a la espera en la bandeja
    de SFS (ind_situ='02') hasta que el resumen diario lo incluya.

    bd_path (la SQLite de SFS de la empresa): si se pasa y el documento no viene en la
    lista de la respuesta, se lee su estado de ahí antes de dar error (ver _fila_o_bd).
    """
    payload = {"num_ruc": ruc, "tip_docu": tipo, "num_docu": numero}

    try:
        if not sincronizar_bandeja(base_url):
            raise SfsNoDisponible("SFS no pudo releer su carpeta DATA (ActualizarPantalla.htm falló).")
    except SfsNoDisponible as e:
        e.envio_intentado = False
        raise

    r = _post_documento(base_url, "api/GenerarComprobante.htm", payload)
    fila = _fila_o_bd(r, bd_path, ruc, tipo, numero)
    if fila is None:
        error = SfsDocumento(f"SFS no registró el documento {numero} en su bandeja tras generarlo.")
        error.envio_intentado = False
        raise error

    # Primera pasada: SFS solo registró el archivo (ind_situ sigue '01'), el XML se
    # genera en una segunda pasada interna — igual que documenta sfs/api.py. Un
    # segundo intento después de una espera corta resuelve esto en la práctica.
    if fila.get("ind_situ") == "01":
        time.sleep(_ESPERA_XML_SEG)
        r = _post_documento(base_url, "api/GenerarComprobante.htm", payload)
        fila = _fila_o_bd(r, bd_path, ruc, tipo, numero) or fila

    if tipo in TIPOS_SIN_ENVIO_INDIVIDUAL:
        _exito(base_url)
    return fila


def generar_y_enviar(base_url: str, ruc: str, tipo: str, numero: str, bd_path: str | None = None,
                     al_enviar=None) -> dict:
    """
    generar() + enviar a SUNAT. NO usar para tipo="03" (boleta) — ver
    TIPOS_SIN_ENVIO_INDIVIDUAL: el daemon original (aplicacion/ciclo_generacion.py,
    comentario "Las boletas no entran al loop de arriba... se agrupan acá en un
    resumen diario") nunca envía una boleta suelta, siempre agrupada en el
    resumen del día — es ese resumen (tipo "RC"), no la boleta, el que pasa por
    enviarXML.htm. main.py hace cumplir esto antes de llamar acá.

    Para factura/nota, enviarXML.htm es síncrono: SUNAT responde en la misma
    llamada (confirmado en la migración: ind_situ pasó directo a '11' - CDR
    descargado - en el mismo request).

    `al_enviar()` se llama justo antes de enviarXML: deja constancia de que el comprobante
    pudo salir, por si la respuesta no llega (ver app/verificaciones.py).
    """
    fila = generar(base_url, ruc, tipo, numero, bd_path=bd_path)
    if fila.get("ind_situ") != "02":
        # No llegó a "XML generado": no tiene sentido pedirle a SFS que envíe algo
        # que no firmó. des_obse ya trae el motivo (p.ej. "Error al firma archivo XML").
        _exito(base_url)
        return fila

    payload = {"num_ruc": ruc, "tip_docu": tipo, "num_docu": numero}
    if al_enviar:
        al_enviar()
    r = _post_documento(base_url, _ENVIAR, payload)
    _exito(base_url)
    # Sin la fila en la respuesta, la SQLite dice el estado real tras el envío (si no,
    # se devolvería el '02' de antes de enviar aunque SUNAT ya lo haya aceptado).
    return _fila_o_bd(r, bd_path, ruc, tipo, numero) or fila


# Tipos que SUNAT/el sistema no declara de forma individual — ver docstring de
# generar_y_enviar. Hoy solo la boleta; el resumen diario (RC) todavía no se
# arma desde facturador-api (pendiente, ver memoria de la migración).
TIPOS_SIN_ENVIO_INDIVIDUAL = {"03"}

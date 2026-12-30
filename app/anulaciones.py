"""
Anulación de boletas ya declaradas: el sistema que emitió la boleta la vuelve a mandar con
`anulada: true` (POST /empresas/{ruc}/comprobantes) y el próximo resumen diario (RC) la
lleva con estado 3 (<cbc:ConditionCode>3</cbc:ConditionCode>, "anulado").

Por qué así y no de otra forma:
  - Una boleta no se da de baja con una comunicación de baja (RA) como una factura: su baja
    va en el resumen diario, con estado 3.
  - SUNAT acepta el estado 3 solo si la boleta ya fue informada antes (anexo V de la RS
    114-2019: "Para utilizar este estado, el documento debe estar previamente informado").
    Por eso la anulación se acepta solo si la boleta ya entró en un RC y SUNAT lo aceptó;
    si no, se responde 409 y quien llama reintenta más tarde (típicamente: la boleta se
    emite el día D, va con estado 1 en el RC de D+1, la anulación se pide el día D+1 y
    va con estado 3 en el RC de D+2).
  - La boleta no se vuelve a firmar ni pasa por SFS: lo único que hace falta es su línea
    en el .RDI. Se copia de la línea con que se declaró (el .RDI del RC original sigue en
    DATA, ver registro_resumenes.reconstruir); si ese archivo no está, se arma con lo que
    trae el payload.

Estados de una anulación (tabla anulaciones_boleta, en la misma SQLite que
registro_resumenes/reintentos):
  pendiente  -> espera al próximo resumen.
  declarada  -> entró en el RC `numeracion_rc`; su veredicto es el de ese RC.
  vencida    -> pasó el plazo de envío sin entrar en un resumen: ya no se puede mandar.
Hacia afuera (GET de la boleta y respuesta del POST) se ven como baja_pendiente,
baja_enviada, baja_aceptada o baja_rechazada (ver estado_publico). Son nombres nuevos a
propósito: "anulado" ya significa otra cosa en esta API (plazo vencido sin declarar).
"""
import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import closing
from datetime import date, datetime, timedelta, timezone

from dominio.montos import _base_e_igv, formatear_decimal

from . import consultas, estados, registro_resumenes, reintentos

logger = logging.getLogger(__name__)

_LIMA = timezone(timedelta(hours=-5))
_lock = threading.Lock()

# Plazo para informar la baja en un resumen. Aparte del de declarar boletas
# (reintentos.PLAZO_BOLETA_DIAS), que es más largo.
PLAZO_DIAS = reintentos._entero_de_entorno("FACTURADOR_API_PLAZO_ANULACION_DIAS", 3)

PENDIENTE, DECLARADA, VENCIDA = "pendiente", "declarada", "vencida"

BAJA_PENDIENTE = "baja_pendiente"
BAJA_ENVIADA = "baja_enviada"
BAJA_ACEPTADA = "baja_aceptada"
BAJA_RECHAZADA = "baja_rechazada"

# Estados de SFS de un RC aceptado por SUNAT (con CDR).
_RC_ACEPTADO = consultas._ESTADOS_CON_CDR
_RC_FALLIDO = {"05", "06", "10"}


class NoAnulable(Exception):
    """La boleta no se puede anular ahora. `http` es el código con que se responde."""

    def __init__(self, mensaje: str, http: int = 409):
        super().__init__(mensaje)
        self.http = http


def _conectar() -> sqlite3.Connection:
    ruta = registro_resumenes._ruta()
    os.makedirs(os.path.dirname(ruta) or ".", exist_ok=True)
    conexion = sqlite3.connect(ruta, timeout=10)
    conexion.row_factory = sqlite3.Row
    conexion.execute(
        "CREATE TABLE IF NOT EXISTS anulaciones_boleta ("
        "ruc TEXT NOT NULL, numero TEXT NOT NULL, fecha_emision TEXT NOT NULL, datos TEXT NOT NULL, "
        "rc_original TEXT, estado TEXT NOT NULL, numeracion_rc TEXT, solicitada_en INTEGER NOT NULL, "
        "declarada_en INTEGER, detalle TEXT, PRIMARY KEY (ruc, numero))"
    )
    return conexion


def _a_dict(fila: sqlite3.Row) -> dict:
    d = dict(fila)
    d["datos"] = json.loads(d["datos"])
    return d


def obtener(ruc: str, numero: str) -> dict | None:
    with _lock, closing(_conectar()) as conexion:
        fila = conexion.execute(
            "SELECT * FROM anulaciones_boleta WHERE ruc=? AND numero=?", (ruc, numero)).fetchone()
    return _a_dict(fila) if fila else None


def de_rc(ruc: str, numeracion_rc: str) -> list[str]:
    """Boletas que un RC llevó con estado 3."""
    with _lock, closing(_conectar()) as conexion:
        filas = conexion.execute(
            "SELECT numero FROM anulaciones_boleta WHERE ruc=? AND numeracion_rc=? ORDER BY numero",
            (ruc, numeracion_rc)).fetchall()
    return [f["numero"] for f in filas]


def _guardar(ruc: str, numero: str, fecha_emision: str, datos: dict, rc_original: str | None) -> None:
    with _lock, closing(_conectar()) as conexion:
        conexion.execute(
            "INSERT OR REPLACE INTO anulaciones_boleta "
            "(ruc, numero, fecha_emision, datos, rc_original, estado, numeracion_rc, solicitada_en, declarada_en, detalle) "
            "VALUES (?,?,?,?,?,?,NULL,?,NULL,NULL)",
            (ruc, numero, fecha_emision, json.dumps(datos), rc_original, PENDIENTE, int(time.time())))
        conexion.commit()


def _hoy() -> date:
    return datetime.fromtimestamp(reintentos._ahora(), _LIMA).date()


def _vencida(fecha_emision: str, dia_envio: date) -> bool:
    """El RC que lleve la anulación tiene que salir dentro de PLAZO_DIAS."""
    return (dia_envio - date.fromisoformat(fecha_emision)).days > PLAZO_DIAS


def _linea_original(empresa, ruc: str, rc: str, numero: str) -> dict | None:
    """Los datos con que la boleta se declaró, releídos del .RDI/.TRD de su RC."""
    sin_prefijo = rc[3:] if rc.startswith("RC-") else rc
    base = os.path.join(empresa.data_dir, f"{ruc}-RC-{sin_prefijo}")
    try:
        with open(f"{base}.RDI", encoding="utf-8") as fh:
            rdi = [l.rstrip("\n").split("|") for l in fh if l.strip()]
        with open(f"{base}.TRD", encoding="utf-8") as fh:
            trd = {c[0]: c for c in (l.rstrip("\n").split("|") for l in fh if l.strip())}
    except OSError:
        return None
    for posicion, c in enumerate(rdi, start=1):
        if len(c) > 13 and c[3] == numero:
            tributo = trd.get(str(posicion))
            if not tributo or len(tributo) < 6:
                return None
            try:
                return {
                    "fecha_emision": c[0],
                    "receptor": {"tipo_documento": c[4], "numero_documento": c[5]},
                    "gravadas": float(c[7]),
                    "igv": float(tributo[5]),
                    "total": float(c[13]),
                }
            except ValueError:
                return None
    return None


def _linea_de_payload(comprobante) -> dict:
    if comprobante.gravadas is not None and comprobante.igv is not None:
        gravadas, igv = float(formatear_decimal(comprobante.gravadas)), float(formatear_decimal(comprobante.igv))
    else:
        gravadas, igv = _base_e_igv(comprobante.total)
    return {
        "fecha_emision": comprobante.fecha_emision.date().isoformat(),
        "receptor": {"tipo_documento": comprobante.receptor.tipo_documento,
                     "numero_documento": comprobante.receptor.numero_documento},
        "gravadas": gravadas,
        "igv": igv,
        "total": float(formatear_decimal(comprobante.total)),
    }


def solicitar(empresa, ruc: str, comprobante) -> dict:
    """
    Registra la anulación de una boleta ya declarada y aceptada. Devuelve la anulación
    (ver obtener). Repetir el pedido no duplica nada: si ya está pendiente o enviada, se
    devuelve tal cual; si su RC fue rechazado o venció, vuelve a quedar pendiente.
    NoAnulable si la boleta todavía no se puede anular.
    """
    numero = comprobante.numeracion_comprobante
    previa = obtener(ruc, numero)
    if previa and estado_publico(empresa, previa)[0] != BAJA_RECHAZADA:
        return previa

    situacion, rc = registro_resumenes.declaracion(empresa, numero) or (None, None)
    if rc is None:
        raise NoAnulable(
            f"La boleta {numero} todavía no fue declarada en un resumen diario; SUNAT solo acepta "
            "anularla (estado 3) después de recibirla. Reintentar cuando su resumen esté aceptado.")
    if situacion != registro_resumenes.ACEPTADA:
        estado_rc = consultas.consultar_estado(empresa.bd_path, ruc, "RC", rc)
        legible = estados.legible(estado_rc["ind_situ"]) if estado_rc else "desconocido"
        raise NoAnulable(
            f"La boleta {numero} va en el resumen {rc}, que todavía no está aceptado por SUNAT "
            f"({legible}). Reintentar cuando quede aceptado.")

    datos = _linea_original(empresa, ruc, rc, numero) or _linea_de_payload(comprobante)
    # El RC con la anulación sale en la próxima corrida (pasada la medianoche): el plazo se
    # mide contra ese día, no contra hoy.
    if _vencida(datos["fecha_emision"], _hoy() + timedelta(days=1)):
        raise NoAnulable(
            f"La boleta {numero} (emitida el {datos['fecha_emision']}) ya no se puede anular en un "
            f"resumen: el plazo de {PLAZO_DIAS} días vence antes del próximo envío.", http=422)

    _guardar(ruc, numero, datos["fecha_emision"], datos, rc)
    logger.info("%s 03-%s: anulación registrada; va con estado 3 en el próximo resumen", ruc, numero)
    return obtener(ruc, numero)


def pendientes(ruc: str, dia_envio: date) -> list[dict]:
    """
    Anulaciones listas para el resumen de `dia_envio`, con la forma que espera
    app/resumenes.py (la misma que archivos.leer_cabecera_boleta, más "anulacion": True).
    Las que ya pasaron el plazo se marcan vencidas y no se devuelven: SUNAT rechazaría el
    resumen entero por una fecha de referencia fuera de plazo.
    """
    with _lock, closing(_conectar()) as conexion:
        filas = [_a_dict(f) for f in conexion.execute(
            "SELECT * FROM anulaciones_boleta WHERE ruc=? AND estado=? ORDER BY fecha_emision, numero",
            (ruc, PENDIENTE)).fetchall()]
        vigentes, vencidas = [], []
        for f in filas:
            (vencidas if _vencida(f["fecha_emision"], dia_envio) else vigentes).append(f)
        if vencidas:
            conexion.executemany(
                "UPDATE anulaciones_boleta SET estado=?, detalle=? WHERE ruc=? AND numero=? AND estado=?",
                [(VENCIDA, f"venció el plazo de {PLAZO_DIAS} días sin entrar en un resumen",
                  ruc, f["numero"], PENDIENTE) for f in vencidas])
            conexion.commit()
    for f in vencidas:
        logger.warning("%s 03-%s: anulación vencida, no entró en ningún resumen", ruc, f["numero"])
    return [dict(f["datos"], numeracion_comprobante=f["numero"], anulacion=True) for f in vigentes]


def marcar_declaradas(ruc: str, numeros: list[str], numeracion_rc: str) -> None:
    if not numeros:
        return
    ahora = int(time.time())
    with _lock, closing(_conectar()) as conexion:
        conexion.executemany(
            "UPDATE anulaciones_boleta SET estado=?, numeracion_rc=?, declarada_en=?, detalle=NULL "
            "WHERE ruc=? AND numero=? AND estado=?",
            [(DECLARADA, numeracion_rc, ahora, ruc, n, PENDIENTE) for n in numeros])
        conexion.commit()


def estado_publico(empresa, anulacion: dict) -> tuple[str, str, dict | None]:
    """(estado, des_obse, fila del RC en SFS o None) de una anulación, para el GET y el POST."""
    numero = anulacion["numero"]
    if anulacion["estado"] == PENDIENTE:
        return BAJA_PENDIENTE, f"Anulación de {numero} pendiente: va con estado 3 en el próximo resumen diario.", None
    if anulacion["estado"] == VENCIDA:
        return BAJA_RECHAZADA, f"Anulación de {numero} no enviada: {anulacion.get('detalle') or 'plazo vencido'}.", None
    rc = anulacion["numeracion_rc"]
    fila = consultas.consultar_estado(empresa.bd_path, empresa.ruc, "RC", rc)
    ind_situ = fila["ind_situ"] if fila else ""
    obse = f": {fila['des_obse']}" if fila and fila.get("des_obse") else ""
    if ind_situ in _RC_ACEPTADO:
        return BAJA_ACEPTADA, f"Anulada (estado 3) en el resumen {rc}{obse}", fila
    if ind_situ in _RC_FALLIDO:
        return BAJA_RECHAZADA, f"El resumen {rc} que llevaba la anulación quedó en {estados.legible(ind_situ)}{obse}", fila
    return BAJA_ENVIADA, f"Anulación enviada en el resumen {rc}, a la espera de SUNAT{obse}", fila

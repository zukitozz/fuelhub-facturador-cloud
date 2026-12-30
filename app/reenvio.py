"""
Qué hacer cuando llega un POST de un comprobante que SFS ya tiene en estado fallido.

El problema: SFS no reprocesa un comprobante que ya está en su bandeja con error ('06') o
rechazado ('10'). generar() devuelve esa fila tal cual, y como no está en "XML generado"
('02'), generar_y_enviar() se detiene ahí: el reintento "funcionaba" pero devolvía el
mismo estado viejo, sin enviar nada, aunque el dato ya se hubiera corregido. El daemon
original lo resolvía borrando la fila de DOCUMENTO antes de regenerar (ver
resetear_rechazados en fuelhub-facturador/aplicacion/ciclo_generacion.py); acá se hace lo
mismo, y solo en esos dos estados.

Regla (de lo más a lo menos peligroso):
  - '10' rechazado: SUNAT lo rechazó, no lo registró. Se limpia la fila y se reenvía.
    Salvo que el motivo sea una caída de SUNAT (ver app/errores.py): SFS también lo deja
    en '10' y ahí sí pudo haber llegado, así que se trata como el '06'.
  - '06' error, en factura/nota: pudo haber salido y perderse la respuesta, y reenviar un
    comprobante que SUNAT ya tiene lo duplica (solo se deshace con una nota de crédito).
    Antes de limpiar se le PREGUNTA a SUNAT (consulta integrada):
        aceptado/anulado -> no se reenvía; se responde que ya lo tiene
        no existe        -> se limpia y se reenvía
        cualquier duda   -> no se reenvía y queda en espera: ante la duda, nunca a ciegas
  - '06' en boleta: la boleta nunca se envía sola a SUNAT (solo se firma; ver
    sfs_cliente.TIPOS_SIN_ENVIO_INDIVIDUAL), así que un error acá es de firma y no hay nada
    que preguntar: se limpia y se vuelve a generar.
  - '05' sin la marca de plazo vencido, en factura/nota: SFS lo deja así tras un rechazo de
    SUNAT (p.ej. 3270). Se trata como el '06': se pregunta a SUNAT y solo si no existe se
    limpia y se reenvía. Con la marca de plazo (anulado por reintentos.py) no se reenvía.
  - Sin fila, '01' o '02', en factura/nota, con un envío que empezó y cuyo resultado no se
    conoce (verificaciones.envio_iniciado): se pregunta a SUNAT igual que en el '06'.
  - Plazo de envío vencido y sin constancia de que SUNAT lo tenga: no se manda. En
    factura/nota se pregunta a SUNAT; si no existe se anula ('05' con la marca de plazo). Una
    boleta, que solo sale en un resumen, se anula sin preguntar: quien llama ya revisó que no
    conste en ninguno (registro_resumenes.declaracion).
  - Cualquier otro estado (aceptado, enviado, en proceso, anulado por plazo): no se toca.
    Un comprobante aceptado jamás se reinicia.
"""
import logging
from datetime import datetime

from . import consulta_integrada, consultas, errores, historico, sfs_cliente, verificaciones

logger = logging.getLogger(__name__)

SEGUIR = "seguir"                  # flujo normal (tras limpiar la fila, si hacía falta)
YA_EN_SUNAT = "ya_en_sunat"        # SUNAT ya lo tiene aceptado: no reenviar
BAJA_EN_SUNAT = "baja_en_sunat"    # SUNAT lo tiene dado de baja: no reenviar
INDETERMINADO = "indeterminado"    # no se pudo verificar: no reenviar
ANULADO_POR_PLAZO = "anulado_por_plazo"   # venció el plazo de envío y se anuló: no reenviar
MARCA_VENCIDO = "venció el plazo"          # texto que queda en DES_OBSE al anular por plazo

_ESTADOS_REINICIABLES = ("05", "06", "10")
_ESTADOS_SIN_SALIR = ("01", "02")
# Los que todavía necesitan algo; los demás ya salieron y no se tocan.
ESTADOS_ABIERTOS = _ESTADOS_SIN_SALIR + _ESTADOS_REINICIABLES


def resultado_de_sunat(estado: str, detalle: str) -> tuple[str, str] | None:
    """La acción que corresponde a la respuesta de verificaciones.consultar; None si no existe."""
    accion = {consulta_integrada.ACEPTADO: YA_EN_SUNAT, consulta_integrada.ANULADO: BAJA_EN_SUNAT,
              consulta_integrada.NO_EXISTE: None}.get(estado, INDETERMINADO)
    return (accion, f"{estado}: {detalle}") if accion else None


def preparar(empresa, ruc: str, tipo: str, numero: str, fecha_emision: datetime, total: float,
             huella: str | None = None, automatico: bool = False, antes_de_limpiar=None) -> tuple[str, str]:
    """
    (accion, detalle). detalle explica por qué no se sigue; vacío en SEGUIR.

    `antes_de_limpiar()` se llama justo antes de borrar la fila de SFS: ahí el POST escribe
    DATA con los datos nuevos. Si se borrara antes, SFS podría registrar otra vez los viejos.
    """
    from . import reintentos   # reintentos importa este módulo

    previo = consultas.consultar_estado(empresa.bd_path, ruc, tipo, numero)
    if previo is not None and previo.get("archivado"):
        # Aceptado hace tiempo y ya pasado al histórico (app/historico.py): SFS no lo tiene
        # en su bandeja, así que generarlo lo mandaría otra vez a SUNAT. Se descarta lo que
        # quede en DATA para que SFS tampoco lo registre como nuevo.
        historico.descartar_reenvio(empresa.data_dir, ruc, tipo, numero)
        logger.warning("%s %s-%s: ya aceptado y archivado en el histórico; no se reenvía.", ruc, tipo, numero)
        return YA_EN_SUNAT, f"aceptado, en el histórico: {previo['des_obse']}"
    situ = previo["ind_situ"] if previo else None
    if situ is not None and situ not in ESTADOS_ABIERTOS:
        return SEGUIR, ""

    es_boleta = tipo in sfs_cliente.TIPOS_SIN_ENVIO_INDIVIDUAL
    confirmado = None if es_boleta else verificaciones.confirmado(ruc, tipo, numero)
    if confirmado:
        return resultado_de_sunat(*confirmado)
    if situ == "05" and MARCA_VENCIDO in previo["des_obse"]:
        # Anulado por vencer el plazo: reenviarlo lo dejaría otra vez en error y se volvería
        # a anular, en bucle mientras el emisor lo reenvíe.
        return ANULADO_POR_PLAZO, previo["des_obse"]
    dias = reintentos.dias_vencido(tipo, fecha_emision)
    if dias and previo is None:
        ya_anulado = reintentos.motivo_anulado(ruc, tipo, numero)
        if ya_anulado:
            return ANULADO_POR_PLAZO, ya_anulado

    # Un '10' por contenido no llegó a registrarse; por una caída de SUNAT, sí pudo.
    puede_haber_salido = (situ in ("05", "06")
                          or (situ == "10" and errores.es_transitorio(previo["des_obse"]))
                          or (situ != "10" and verificaciones.envio_iniciado(ruc, tipo, numero)))
    if not es_boleta and (puede_haber_salido or dias):
        resultado = resultado_de_sunat(*verificaciones.consultar(
            empresa, tipo, numero, fecha_emision, total, huella, automatico))
        if resultado:
            logger.warning("%s %s-%s (estado %s): no se reenvía, %s (%s).",
                           ruc, tipo, numero, situ or "sin registro", *resultado)
            return resultado
    if dias:
        return ANULADO_POR_PLAZO, reintentos.anular_vencido(
            empresa, tipo, numero, fecha_emision, dias, previo["des_obse"] if previo else "")

    # '05' en boleta sin la marca de plazo: no se toca (va por resumen).
    if situ in _ESTADOS_REINICIABLES and not (es_boleta and situ == "05"):
        if antes_de_limpiar:
            antes_de_limpiar()
        if consultas.reiniciar_documento(empresa.bd_path, empresa.firma_dir, ruc, tipo, numero,
                                         estados=_ESTADOS_REINICIABLES):
            logger.info("%s %s-%s: estaba en estado %s; se limpia en SFS para reenviarlo.", ruc, tipo, numero, situ)
    return SEGUIR, ""


def enviar(empresa, tipo: str, numero: str) -> dict:
    """
    Pasa el comprobante por SFS y devuelve su fila, llevando la cuenta del envío iniciado
    (ver app/verificaciones.py). Lanza sfs_cliente.SfsError.
    """
    ruc = empresa.ruc
    if tipo in sfs_cliente.TIPOS_SIN_ENVIO_INDIVIDUAL:
        # Boleta: se genera/firma y queda en la bandeja de SFS, pero NO se envía sola — ver
        # sfs_cliente.generar_y_enviar. La declara el resumen diario.
        fila = sfs_cliente.generar(empresa.sfs_base_url, ruc, tipo, numero, bd_path=empresa.bd_path)
    else:
        try:
            fila = sfs_cliente.generar_y_enviar(
                empresa.sfs_base_url, ruc, tipo, numero, bd_path=empresa.bd_path,
                al_enviar=lambda: verificaciones.iniciar_envio(ruc, tipo, numero))
        except sfs_cliente.SfsError as e:
            if not e.envio_intentado:
                verificaciones.olvidar_envio(ruc, tipo, numero)
            raise
    situ = fila.get("ind_situ", "")
    es_boleta = tipo in sfs_cliente.TIPOS_SIN_ENVIO_INDIVIDUAL
    con_dudas = situ in ("06", "10") and errores.es_transitorio(fila.get("des_obse"))
    if situ not in ("", "01", "02", "06") and not con_dudas or es_boleta and situ == "02":
        verificaciones.limpiar(ruc, tipo, numero)
    return fila

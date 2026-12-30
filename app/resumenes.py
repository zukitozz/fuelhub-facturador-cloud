"""
Arma y envía el resumen diario de boletas — ver sfs_cliente.TIPOS_SIN_ENVIO_INDIVIDUAL
para el porqué existe esto: una boleta nunca se envía sola, se agrupa en un RC
(confirmado en el daemon original, aplicacion/ciclo_generacion.py).

Sin base de datos propia: el "quién está pendiente" sale de la propia bandeja de
SFS (ver app/consultas.py — boletas en ind_situ='02', nunca enviadas), y el
detalle de cada boleta (fecha, receptor, montos) se relee de los .CAB que
escribir_comprobante() ya dejó en DATA — es la única copia persistente de esos
datos que facturador-api tiene, dado que no guarda nada de eso en ningún otro
lado. El correlativo del RC también sale de la bandeja de SFS (siguiente_
correlativo_rc), no de un contador propio.

Simplificaciones conscientes respecto del daemon original (ver
estado/resumenes.py de fuelhub-facturador para la versión completa):
  - No hay equivalente de resumenes.json ni de _motivo_para_frenar (cuántas
    veces se declaró cada boleta): acá no hay un ciclo automático que reintente
    solo, así que el riesgo de un bucle de redeclaración es menor — cada
    llamado a este endpoint es una decisión explícita de quien lo invoca. Sí se
    mantiene el freno simple de MAX_RESUMENES_DIA, derivado de la bandeja de
    SFS en vez de un archivo aparte.
  - No hay recuperación de CDR por ticket (recuperar_cdr_resumenes del daemon):
    GET /empresas/{ruc}/comprobantes/RC-{codigo} ya sirve para consultar el
    estado después, pero si SUNAT tarda en resolver el ticket, hay que
    reintentar esa consulta a mano o agregar ese mecanismo más adelante.
"""
import logging
from datetime import date, datetime, timedelta, timezone

from dominio.resumen_diario import _linea_rdi, _linea_trd

from . import anulaciones, archivos, consultas, estados, rechazos, registro_resumenes, sfs_cliente

logger = logging.getLogger(__name__)

# Perú no tiene horario de verano: un offset fijo alcanza, sin depender de qué
# zona horaria tenga configurado el sistema operativo del servidor (suele venir
# en UTC por defecto en una instancia nueva).
_LIMA = timezone(timedelta(hours=-5))

MAX_BOLETAS_RESUMEN = 200
MAX_RESUMENES_DIA = 40   # freno contra bucles; debe quedar por encima de MAX_RESUMENES_POR_CORRIDA


class SinPendientes(Exception):
    """No hay boletas de días anteriores (ni anulaciones) listas para resumir."""


def descartar_declaradas(empresa, ruc: str) -> list[str]:
    """Saca de la bandeja las boletas pendientes que ya van en un resumen aceptado o en
    proceso (la estación repitió el POST de una ya declarada): no se declaran dos veces."""
    pendientes = consultas.boletas_pendientes_resumen(empresa.bd_path, ruc)
    declaradas = [n for n, (situacion, _) in registro_resumenes.declaraciones(empresa, pendientes).items()
                  if situacion in (registro_resumenes.ACEPTADA, registro_resumenes.EN_PROCESO)]
    for numero in declaradas:
        archivos.limpiar_boleta(empresa.data_dir, ruc, numero)
        consultas.eliminar_documento(empresa.bd_path, ruc, "03", numero)
        logger.warning("%s 03-%s: ya declarada en otro resumen; se saca de los pendientes.", ruc, numero)
    return declaradas


def armar_y_enviar_resumen(empresa, ruc: str, omitir_fechas: frozenset | set = frozenset()) -> dict:
    """Declara la fecha pendiente más antigua que no esté en `omitir_fechas` (las que ya
    fallaron en esta corrida). Un SfsDocumento sale con `fecha_referencia`, para omitirla."""
    hoy = datetime.now(_LIMA).date()
    fecha_rc = hoy.strftime("%Y%m%d")

    if consultas.contar_resumenes_hoy(empresa.bd_path, ruc, fecha_rc) >= MAX_RESUMENES_DIA:
        raise RuntimeError(
            f"Ya se armaron {MAX_RESUMENES_DIA} resúmenes hoy para este RUC — "
            "freno de seguridad contra un bucle de reintentos; revisar a mano "
            "antes de forzar otro."
        )

    descartar_declaradas(empresa, ruc)
    pendientes = consultas.boletas_pendientes_resumen(empresa.bd_path, ruc)
    candidatas = []
    for numero in pendientes:
        cab = archivos.leer_cabecera_boleta(empresa.data_dir, ruc, numero)
        if cab is None:
            continue  # archivo ya no está; no hay de dónde sacar sus datos
        try:
            fecha_boleta = date.fromisoformat(cab["fecha_emision"])
        except ValueError:
            continue
        # Las de hoy se dejan para el resumen de un día siguiente — recién
        # "cerraron" su día una vez que termina (mismo criterio que
        # aplicacion/lecturas.py:obtener_boletas_para_resumen del daemon original:
        # mandar un resumen a medio día se presta a que lleguen más boletas
        # después y queden fuera).
        if fecha_boleta >= hoy:
            continue
        candidatas.append((fecha_boleta, cab))

    # Boletas ya declaradas cuya anulación se pidió: van con estado 3 (ver app/anulaciones.py).
    # Se agrupan por su fecha de emisión igual que las demás, porque un RC declara una sola
    # fecha de referencia.
    for anulada in anulaciones.pendientes(ruc, hoy):
        candidatas.append((date.fromisoformat(anulada["fecha_emision"]), anulada))
    candidatas = [c for c in candidatas if c[0] not in omitir_fechas]

    if not candidatas:
        raise SinPendientes()

    # Un resumen declara una sola fecha de referencia (<cbc:ReferenceDate> en
    # ConvertirRBoletasXML.ftl del SFS): se toma la más antigua pendiente, el
    # resto espera al próximo llamado (mismo criterio que
    # sfs/archivos.py:generar_resumen_diario del daemon original).
    dia = min(f for f, _ in candidatas)
    boletas = [c for f, c in candidatas if f == dia][:MAX_BOLETAS_RESUMEN]

    numeracion_rc = f"RC-{fecha_rc}-{consultas.siguiente_correlativo_rc(empresa.bd_path, ruc, fecha_rc):03d}"
    fecha_resumen_str = hoy.strftime("%Y-%m-%d")

    lineas_rdi, lineas_trd = [], []
    for i, boleta in enumerate(boletas, start=1):
        lineas_rdi.append(_linea_rdi(boleta["fecha_emision"], fecha_resumen_str, boleta, boleta["receptor"],
                                     estado="3" if boleta.get("anulacion") else "1"))
        lineas_trd.append(_linea_trd(i, boleta))
    archivos.escribir_resumen(empresa.data_dir, ruc, numeracion_rc, lineas_rdi, lineas_trd)

    nuevas = [b["numeracion_comprobante"] for b in boletas if not b.get("anulacion")]
    anuladas = [b["numeracion_comprobante"] for b in boletas if b.get("anulacion")]
    try:
        fila = sfs_cliente.generar_y_enviar(empresa.sfs_base_url, ruc, "RC", numeracion_rc, bd_path=empresa.bd_path)
    except sfs_cliente.SfsError as e:
        # Si alcanzó a salir, SFS lo pasará a enviado más tarde: con el registro, la próxima
        # corrida verá que estas boletas ya van en él (descartar_declaradas).
        if e.envio_intentado and consultas.consultar_estado(empresa.bd_path, ruc, "RC", numeracion_rc):
            registro_resumenes.guardar(ruc, numeracion_rc, dia.isoformat(), nuevas)
        e.fecha_referencia = dia
        raise

    # Una vez que el RC quedó firmado (ind_situ pasó de '01'/'06'), las boletas ya
    # están declaradas DENTRO de su XML — se consumen sin importar si SUNAT ya
    # confirmó el envío o sigue resolviendo el ticket (el resumen es asíncrono,
    # ver sfs_cliente.generar_y_enviar), porque reintentarlas sueltas después
    # sería declararlas dos veces.
    if fila.get("ind_situ") not in ("01", "06"):
        for numero in nuevas:
            archivos.limpiar_boleta(empresa.data_dir, ruc, numero)
            consultas.eliminar_documento(empresa.bd_path, ruc, "03", numero)
        # Las anuladas no están en la bandeja de SFS (salieron con su primer resumen): solo
        # se anota en qué RC fueron.
        anulaciones.marcar_declaradas(ruc, anuladas, numeracion_rc)
        # Recuerda qué boletas entraron (la bandeja de SFS ya las borró): ver registro_resumenes.
        # Solo las nuevas: una anulada sigue apuntando al RC que la declaró la primera vez.
        try:
            registro_resumenes.guardar(ruc, numeracion_rc, dia.isoformat(), nuevas)
        except Exception:
            logger.exception("No se pudo registrar el resumen %s %s", ruc, numeracion_rc)

    estado = estados.legible(fila.get("ind_situ", ""))
    des_obse = fila.get("des_obse", "")
    codigo_error = rechazos.extraer_codigo(des_obse) if estado in rechazos.ESTADOS_RECHAZO else None
    return {
        "numeracion_rc": numeracion_rc,
        "fecha_referencia": dia.isoformat(),
        "cantidad_boletas": len(nuevas),
        # Cuáles entraron: si el resumen se rechaza o SUNAT observa boletas, quien llama
        # necesita saber a cuáles marcar/reencolar (el RC ya no guarda esa relación).
        # Solo las declaradas con estado 1: quien reencola un resumen rechazado no debe
        # tocar las anuladas.
        "boletas": nuevas,
        "anuladas": anuladas,
        "estado": estado,
        "des_obse": des_obse,
        "codigo_error": codigo_error,
        "descripcion_error": consultas.descripcion_error(empresa.bd_path, codigo_error),
    }

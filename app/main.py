"""
API REST multiempresa: recibe un comprobante, lo hace firmar y enviar por la
instancia de SFS de esa empresa, y permite consultar después el XML de respuesta
de SUNAT (el CDR). Sin base de datos propia — el estado vive en la SQLite y las
carpetas que SFS ya mantiene por su cuenta (ver consultas.py).

Correr con: uvicorn app.main:app --host 0.0.0.0 --port 8000
"""
import logging
from contextlib import asynccontextmanager
from datetime import date, datetime
from typing import Optional

import os

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import alertas, anulaciones, archivos, ciclo, configuracion, consultas, estados, guias, qr, seguridad, rechazos, registro_resumenes, reenvio, reintentos, resumenes, sfs_cliente, simulado, ticket_resumen, tiempo, verificaciones
from .esquemas import ComprobanteAceptado, ComprobanteEntrada, EstadoComprobante, GuiaEntrada

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

# Un POST no espera más que esto a que termine otro envío del mismo comprobante.
_ESPERA_BLOQUEO_SEG = 10
_ESPERA_BLOQUEO_REINTENTO_SEG = 60
_RETRY_AFTER_SEG = 300

@asynccontextmanager
async def _ciclo_de_vida(app: FastAPI):
    # Las tareas automáticas (reintentos y resumen diario) viven en este mismo proceso
    # (app/ciclo.py): un hilo que se detiene al apagar el servicio.
    parar = ciclo.iniciar()
    yield
    if parar:
        parar.set()


app = FastAPI(
    title="facturador-api",
    description="Recibe comprobantes, los firma y envía a SUNAT vía SFS, y expone el CDR de respuesta.",
    lifespan=_ciclo_de_vida,
    dependencies=[Depends(seguridad.autorizar)],  # API key con alcance por RUC (ver app/seguridad.py)
    # FACTURADOR_API_DOCS=0 apaga Swagger y el esquema OpenAPI (no exponer el mapa de la API).
    **({} if os.getenv("FACTURADOR_API_DOCS", "1") != "0" else {"docs_url": None, "redoc_url": None, "openapi_url": None}),
)


def _empresa_o_404(ruc: str):
    empresa = configuracion.obtener_empresa(ruc)
    if empresa is None:
        raise HTTPException(status_code=404, detail=f"RUC {ruc} no está dado de alta.")
    return empresa


@app.exception_handler(RequestValidationError)
async def _registrar_validacion(request: Request, exc: RequestValidationError):
    """El payload ni llegó al handler (campo faltante, tipo incorrecto): FastAPI
    responde 422 por su cuenta. Se anota igual, para que soporte vea qué mandó mal
    cada sistema. Solo para empresas dadas de alta: con cualquier otro RUC cualquiera
    podría llenar el archivo de basura."""
    ruc = request.path_params.get("ruc")
    if (request.method == "POST" and request.url.path.endswith(("/comprobantes", "/guias"))
            and ruc and configuracion.obtener_empresa(ruc)):
        cuerpo = exc.body if isinstance(exc.body, dict) else {}
        errores = [
            {"campo": ".".join(str(p) for p in e["loc"] if p != "body"), "msg": e["msg"]}
            for e in exc.errors()
        ]
        rechazos.registrar(
            ruc, str(cuerpo.get("numeracion_comprobante") or cuerpo.get("numeracion") or "(sin numeración)"), "invalido",
            "; ".join(f"{e['campo']}: {e['msg']}" for e in errores), "validacion", detalle=errores,
        )
    return await request_validation_exception_handler(request, exc)


_INCLUIR_VALIDOS = {"xml", "cdr"}


def _incluir_o_400(incluir: Optional[str]) -> set:
    """?incluir=xml,cdr -> {"xml", "cdr"}. Un valor desconocido es un 400, no se
    ignora en silencio: quien escribe 'xlm' esperaría el XML y recibiría null."""
    pedido = {p.strip().lower() for p in (incluir or "").split(",") if p.strip()}
    desconocidos = pedido - _INCLUIR_VALIDOS
    if desconocidos:
        raise HTTPException(
            status_code=400,
            detail=f"incluir desconoce {sorted(desconocidos)}; valores válidos: {sorted(_INCLUIR_VALIDOS)}",
        )
    return pedido


def _adjuntos(empresa, ruc: str, tipo: str, numero: str, ind_situ: str, pedido: set):
    """(xml, cdr) de un comprobante: el XML firmado desde que SFS lo firma, el CDR
    (respuesta de SUNAT) desde que llega. Solo lo que esté en `pedido` y ya exista;
    lo demás, None. Ambos en texto plano."""
    xml = (consultas.obtener_xml_firmado(empresa.firma_dir, ruc, tipo, numero)
           if "xml" in pedido and estados.firmado(ind_situ) else None)
    cdr = (consultas.obtener_cdr_xml(empresa.rpta_dir, empresa.procesados_dir, ruc, tipo, numero,
                                     frio_dir=empresa.frio_dir)
           if "cdr" in pedido and ind_situ in consultas._ESTADOS_CON_CDR else None)
    return xml, cdr


@app.get("/salud")
def salud():
    return {"estado": "ok"}


@app.post(
    "/empresas/{ruc}/comprobantes",
    response_model=ComprobanteAceptado,
    status_code=201,
)
def crear_comprobante(
    ruc: str,
    comprobante: ComprobanteEntrada,
    incluir: Optional[str] = Query(
        None, description="xml y/o cdr, separados por coma: adjunta el XML firmado y/o el CDR en la respuesta"),
):
    pedido = _incluir_o_400(incluir)
    codigo = f"{comprobante.tipo_comprobante}-{comprobante.numeracion_comprobante}"
    if comprobante.anulada and comprobante.tipo_comprobante != "03":
        if configuracion.obtener_empresa(ruc):
            rechazos.registrar(ruc, codigo, "invalido", "anulada=true solo aplica a boletas", "validacion")
        raise HTTPException(status_code=422, detail="anulada=true solo aplica a boletas (03); "
                                                    "una factura o nota se anula con una nota de crédito.")
    if simulado.es_simulado(ruc):
        if comprobante.anulada:
            return ComprobanteAceptado(codigo=codigo, estado=anulaciones.BAJA_PENDIENTE,
                                       des_obse="Simulado: anulación registrada.")
        return simulado.aceptar(comprobante, pedido)
    empresa = _empresa_o_404(ruc)
    # Un solo envío a la vez por comprobante: el reintento automático no debe cruzarse
    # con este POST (ver app/reintentos.py).
    with tiempo.con_limite(), reintentos.bloqueo(ruc, codigo, maximo_seg=_ESPERA_BLOQUEO_SEG) as libre:
        if not libre:
            mensaje = "Otro envío de este mismo comprobante está en curso; reintentar en un momento."
            if comprobante.anulada:
                raise HTTPException(status_code=409, detail=mensaje)
            return _en_error(codigo, "EN_PROCESO", mensaje, _ESPERA_BLOQUEO_REINTENTO_SEG)
        if comprobante.anulada:
            return _anular_boleta(empresa, ruc, comprobante, codigo)
        return _procesar_comprobante(empresa, ruc, comprobante, pedido)


def _en_error(codigo: str, codigo_error: str, detalle: str, segundos: int | None = None) -> ComprobanteAceptado:
    """El problema es de este comprobante: 201 con estado error, para que quien envía siga con
    los demás. (Un 503, en cambio, dice que ninguno puede salir ahora.)"""
    return ComprobanteAceptado(codigo=codigo, estado="error", des_obse=detalle, codigo_error=codigo_error,
                               descripcion_error=verificaciones.DESCRIPCIONES.get(codigo_error),
                               reintentar_despues_seg=segundos)


def _en_espera(codigo: str, espera: dict | None) -> ComprobanteAceptado:
    if espera is None:   # venció entre que se anotó y se leyó: le quedaba un segundo
        espera = {"motivo": verificaciones.NO_VERIFICABLE, "segundos": 1,
                  "detalle": verificaciones.DESCRIPCIONES[verificaciones.NO_VERIFICABLE]}
    return _en_error(codigo, espera["motivo"], espera["detalle"], espera["segundos"])


def _no_disponible(detalle: str) -> JSONResponse:
    return JSONResponse(status_code=503, headers={"Retry-After": str(_RETRY_AFTER_SEG)},
                        content={"detail": f"SFS no disponible: {detalle}", "codigo": alertas.SERVICIO_NO_DISPONIBLE})


def _anular_boleta(empresa, ruc: str, comprobante: ComprobanteEntrada, codigo: str) -> ComprobanteAceptado:
    """Boleta ya declarada que se anula: no pasa por SFS, queda pendiente para ir con estado 3
    en el próximo resumen diario. Ver app/anulaciones.py."""
    try:
        anulacion = anulaciones.solicitar(empresa, ruc, comprobante)
    except anulaciones.NoAnulable as e:
        raise HTTPException(status_code=e.http, detail=str(e)) from e
    estado, des_obse, _ = anulaciones.estado_publico(empresa, anulacion)
    return ComprobanteAceptado(codigo=codigo, estado=estado, des_obse=des_obse)


def _boleta_anulada(empresa, ruc: str, tipo: str, numero: str, codigo: str) -> EstadoComprobante | None:
    """Si se pidió anular esta boleta, su estado es el de la anulación (ver app/anulaciones.py)."""
    if tipo != "03":
        return None
    anulacion = anulaciones.obtener(ruc, numero)
    if anulacion is None:
        return None
    estado, des_obse, fila_rc = anulaciones.estado_publico(empresa, anulacion)
    cdr = None
    if estado == anulaciones.BAJA_ACEPTADA and fila_rc:
        cdr = consultas.obtener_cdr_xml(empresa.rpta_dir, empresa.procesados_dir, ruc, "RC",
                                        anulacion["numeracion_rc"])
    return EstadoComprobante(
        codigo=codigo, estado=estado, des_obse=des_obse,
        fec_gene=fila_rc["fec_gene"] if fila_rc else None,
        fec_envi=fila_rc["fec_envi"] if fila_rc else None,
        cdr=cdr,
    )


@app.post(
    "/empresas/{ruc}/guias",
    response_model=ComprobanteAceptado,
    status_code=201,
)
def crear_guia(
    ruc: str,
    guia: GuiaEntrada,
    incluir: Optional[str] = Query(
        None, description="xml y/o cdr, separados por coma: adjunta el XML firmado y/o el CDR en la respuesta"),
):
    """GRE remitente (09) o transportista (31): se firma y se envía directo a la API de guías
    de SUNAT (no pasa por SFS). El envío es asíncrono: lo normal es `enviado`; el veredicto se
    consulta con GET /comprobantes/{09|31}-{numeración}. Ver app/guias.py."""
    pedido = _incluir_o_400(incluir)
    empresa = _empresa_o_404(ruc)
    codigo = f"{guia.tipo_guia}-{guia.numeracion}"
    try:
        with reintentos.bloqueo(ruc, codigo):
            fila = guias.emitir(empresa, guia)
    except guias.GuiaInvalida as e:
        rechazos.registrar(ruc, codigo, "invalido", str(e), "validacion")
        raise HTTPException(status_code=422, detail=str(e)) from e
    except guias.GuiaNoEnviable as e:
        raise HTTPException(status_code=e.http, detail=str(e)) from e
    return guias.a_aceptado(fila, pedido)


def _ya_en_sunat(empresa, tipo: str, numero: str, detalle: str, pedido: set) -> dict:
    """
    Campos de la respuesta para una factura o nota que SUNAT ya tiene, aunque SFS diga otra
    cosa. "aceptado" solo si está el XML firmado: quien recibe un aceptado guarda el hash, el
    QR y el XML de la respuesta, y vacíos borrarían los suyos.
    """
    datos = qr.leer_xml(empresa.firma_dir, empresa.ruc, tipo, numero)
    campos = {"codigo": f"{tipo}-{numero}", "estado": "aceptado" if datos else "enviado",
              "des_obse": f"SUNAT ya registró este comprobante ({detalle}); CDR pendiente de descarga, no reenviar."}
    if datos:
        xml, _ = _adjuntos(empresa, empresa.ruc, tipo, numero, "02", pedido & {"xml"})
        campos.update(hash=datos["hash"], qr=datos["qr"], xml=xml)
    return campos


def _baja_en_sunat(codigo: str, detalle: str) -> dict:
    return {"codigo": codigo, "estado": "enviado",
            "des_obse": f"SUNAT ya registró este comprobante y lo tiene de baja ({detalle}); no reenviar."}


def _post_de_boleta_declarada(empresa, numero: str, codigo: str, pedido: set) -> ComprobanteAceptado | None:
    """Repetir el POST de una boleta que ya va en un resumen no la firma ni la declara de nuevo."""
    declarada = _boleta_en_resumen(empresa, numero, codigo)
    if declarada is None or declarada.estado not in ("aceptado", "aceptado_con_observaciones", "enviado"):
        return None
    if not declarada.hash:
        return _en_error(codigo, "DECLARADA_SIN_XML",
                         f"{declarada.des_obse}. El servidor ya no tiene su XML firmado; no reenviar.")
    return ComprobanteAceptado(codigo=codigo, estado=declarada.estado, des_obse=declarada.des_obse,
                               hash=declarada.hash, qr=declarada.qr,
                               xml=declarada.xml if "xml" in pedido else None,
                               cdr=declarada.cdr if "cdr" in pedido else None)


def _fallo_sfs(empresa, tipo: str, numero: str, huella: str, comprobante: ComprobanteEntrada,
               total: float, pedido: set, e: sfs_cliente.SfsError):
    """La respuesta cuando SFS falló a mitad de un POST."""
    ruc, codigo = empresa.ruc, f"{tipo}-{numero}"
    logger.error("SFS falló con %s %s: %s", ruc, codigo, e)
    rechazos.registrar(ruc, codigo, "no_disponible", str(e), "red")
    # El corte pudo ocurrir después de que SUNAT recibió el comprobante: se le pregunta antes
    # de que el caller reintente y duplique.
    if e.envio_intentado and tipo not in sfs_cliente.TIPOS_SIN_ENVIO_INDIVIDUAL:
        accion, detalle = reenvio.resultado_de_sunat(*verificaciones.consultar(
            empresa, tipo, numero, comprobante.fecha_emision, total, huella)) or (None, "")
        if accion == reenvio.YA_EN_SUNAT:
            return ComprobanteAceptado(**_ya_en_sunat(empresa, tipo, numero, detalle, pedido))
        if accion == reenvio.BAJA_EN_SUNAT:
            return ComprobanteAceptado(**_baja_en_sunat(codigo, detalle))
    if e.documento_dudoso:
        espera = verificaciones.en_espera(empresa, tipo, numero, huella)
        if not espera or espera["segundos"] <= verificaciones.ENVIO_RECIENTE_SEG:
            verificaciones.fallo(empresa, tipo, numero, verificaciones.SFS_DOCUMENTO, str(e), huella)
    if isinstance(e, sfs_cliente.SfsDocumento):
        return _en_espera(codigo, verificaciones.en_espera(empresa, tipo, numero, huella))
    alertas.emitir(alertas.SERVICIO_NO_DISPONIBLE, ruc, str(e))
    return _no_disponible(str(e))


def _procesar_comprobante(empresa, ruc: str, comprobante: ComprobanteEntrada, pedido: set):
    tipo = comprobante.tipo_comprobante
    numero = comprobante.numeracion_comprobante
    codigo = f"{tipo}-{numero}"
    try:
        archivos.validar(comprobante)
    except ValueError as e:
        # Dato de entrada incompleto (p.ej. nota sin 'referencia') — responsabilidad
        # de quien llama, no un fallo del servicio.
        rechazos.registrar(ruc, codigo, "invalido", str(e), "validacion")
        raise HTTPException(status_code=422, detail=str(e)) from e
    total = float(archivos.totales(comprobante)[2])
    huella = verificaciones.huella(comprobante.fecha_emision, total, comprobante.receptor.numero_documento)

    # Mientras siga abierto en SFS (o no esté), lo que ya se sabe de él decide sin tocar nada.
    previo = consultas.consultar_estado(empresa.bd_path, ruc, tipo, numero)
    if previo is None or previo["ind_situ"] in reenvio.ESTADOS_ABIERTOS:
        if tipo == "03":
            declarada = _post_de_boleta_declarada(empresa, numero, codigo, pedido)
            if declarada:
                return declarada
        espera = verificaciones.en_espera(empresa, tipo, numero, huella)
        if espera:
            return _en_espera(codigo, espera)

    escrito = {}
    def escribir():
        escrito.update(archivos.escribir_comprobante(comprobante, ruc, empresa.data_dir))

    # Un reintento de algo que quedó en error o rechazado: se limpia en SFS para que el
    # reenvío sea real (si no, SFS devuelve el mismo estado viejo sin enviar nada), y si pudo
    # haber llegado a SUNAT, o venció su plazo, se verifica antes. Ver app/reenvio.py.
    accion, detalle_previo = reenvio.preparar(empresa, ruc, tipo, numero, comprobante.fecha_emision,
                                              total, huella=huella, antes_de_limpiar=escribir)
    if accion == reenvio.YA_EN_SUNAT:
        return ComprobanteAceptado(**_ya_en_sunat(empresa, tipo, numero, detalle_previo, pedido))
    if accion == reenvio.BAJA_EN_SUNAT:
        return ComprobanteAceptado(**_baja_en_sunat(codigo, detalle_previo))
    if accion == reenvio.ANULADO_POR_PLAZO:
        return ComprobanteAceptado(codigo=codigo, estado="anulado", des_obse=detalle_previo)
    if accion == reenvio.INDETERMINADO:
        rechazos.registrar(ruc, codigo, "no_verificable", detalle_previo, "red")
        return _en_espera(codigo, verificaciones.en_espera(empresa, tipo, numero, huella))

    if not escrito:
        escribir()
    try:
        fila = reenvio.enviar(empresa, tipo, numero)
    except sfs_cliente.SfsError as e:
        return _fallo_sfs(empresa, tipo, numero, huella, comprobante, total, pedido, e)

    ind_situ = fila.get("ind_situ", "")
    estado = estados.legible(ind_situ)
    codigo_error = descripcion_error = None
    if estado in rechazos.ESTADOS_RECHAZO:
        codigo_error = rechazos.extraer_codigo(fila.get("des_obse", ""))
        descripcion_error = consultas.descripcion_error(empresa.bd_path, codigo_error)
        logger.warning("%s %s: %s (%s)", ruc, codigo, estado, fila.get("des_obse", ""))
        rechazos.registrar(ruc, codigo, estado, fila.get("des_obse", ""),
                           "sunat" if estado == "rechazado" else "sfs",
                           descripcion_error=descripcion_error)
    hash_, qr_str = None, None
    if estados.firmado(ind_situ):
        hash_ = qr.extraer_hash(empresa.firma_dir, ruc, tipo, numero)
        if hash_:
            serie, correlativo = numero.split("-", 1) if "-" in numero else ("0000", numero)
            qr_str = qr.construir(
                ruc_emisor=ruc, tipo=tipo, serie=serie, correlativo=correlativo,
                igv=escrito["igv"], total=escrito["total"],
                fecha_emision=comprobante.fecha_emision.strftime("%Y-%m-%d"),
                tipo_doc_receptor=comprobante.receptor.tipo_documento,
                num_doc_receptor=comprobante.receptor.numero_documento,
                hash_=hash_,
            )

    # Una boleta en error nunca salió, así que nada impide volver a firmarla en cada POST, y
    # con los mismos datos da el mismo error: se espacia. (Una factura la sigue reintentos.py.)
    reintentar = None
    if tipo == "03" and ind_situ == "06":
        reintentar = verificaciones.fallo(empresa, tipo, numero, verificaciones.SFS_DOCUMENTO,
                                          fila.get("des_obse", ""), huella)

    # Se piden en este mismo POST porque en una BOLETA no hay otra oportunidad: una vez
    # que el resumen la consume, su fila sale de la bandeja de SFS y el GET da 404.
    xml, cdr = _adjuntos(empresa, ruc, tipo, numero, ind_situ, pedido)

    return ComprobanteAceptado(
        codigo=codigo,
        estado=estado,
        des_obse=fila.get("des_obse", ""),
        hash=hash_,
        qr=qr_str,
        codigo_error=codigo_error,
        descripcion_error=descripcion_error,
        xml=xml,
        cdr=cdr,
        reintentar_despues_seg=reintentar,
    )


def _boleta_en_resumen(empresa, numero: str, codigo: str) -> EstadoComprobante | None:
    """Una boleta ya declarada sale de la bandeja de SFS (queda dentro de su resumen): su
    estado es el del resumen que la llevó. None si no consta en ningún resumen."""
    ruc = empresa.ruc
    declaracion = registro_resumenes.declaracion(empresa, numero)
    if declaracion is None:
        return None
    situacion, rc = declaracion
    estado_rc = consultas.consultar_estado(empresa.bd_path, ruc, "RC", rc)
    ind_situ = estado_rc["ind_situ"] if estado_rc else ""
    cdr = (consultas.obtener_cdr_xml(empresa.rpta_dir, empresa.procesados_dir, ruc, "RC", rc)
           if ind_situ in consultas._ESTADOS_CON_CDR else None)
    # El resumen puede seguir en error en SFS con el ticket por resolver, o cerrado como
    # aceptado con un CDR que lo rechaza: manda la situación, no la fila.
    estado = {
        registro_resumenes.ACEPTADA: estados.legible(ind_situ) if ind_situ in consultas._ESTADOS_CON_CDR else "aceptado",
        registro_resumenes.EN_PROCESO: "enviado",
        registro_resumenes.RECHAZADA: estados.legible(ind_situ) if ind_situ in ("05", "06", "10") else "rechazado",
    }[situacion]
    datos = qr.leer_xml(empresa.firma_dir, ruc, "03", numero)
    return EstadoComprobante(
        codigo=codigo,
        estado=estado,
        des_obse=f"Declarada en el resumen {rc}" + (f": {estado_rc['des_obse']}" if estado_rc else ""),
        fec_gene=estado_rc["fec_gene"] if estado_rc else None,
        fec_envi=estado_rc["fec_envi"] if estado_rc else None,
        hash=datos["hash"] if datos else None,
        qr=datos["qr"] if datos else None,
        xml=consultas.obtener_xml_firmado(empresa.firma_dir, ruc, "03", numero) if datos else None,
        cdr=cdr,
    )


@app.get(
    "/empresas/{ruc}/comprobantes/{codigo}",
    response_model=EstadoComprobante,
)
def consultar_comprobante(ruc: str, codigo: str):
    if "-" not in codigo:
        raise HTTPException(status_code=400, detail="Formato esperado: {tipo}-{numeracion}, ej. 01-F002-000001")
    if simulado.es_simulado(ruc):
        return simulado.consultar(codigo)
    empresa = _empresa_o_404(ruc)
    tipo, numero = codigo.split("-", 1)

    if guias.es_guia(codigo):
        # Las guías no viven en SFS: su estado está en app/registro_guias.py.
        fila = guias.consultar(empresa, codigo)
        if fila is None:
            raise HTTPException(status_code=404, detail=f"No existe la guía {codigo} para el RUC {ruc}.")
        return guias.a_estado(fila)

    estado_sfs = consultas.consultar_estado(empresa.bd_path, ruc, tipo, numero)
    if tipo == "03" and (estado_sfs is None or estado_sfs["ind_situ"] in reenvio.ESTADOS_ABIERTOS):
        # Lo que conste en un resumen vale más que una fila que haya quedado abierta en SFS
        # por repetir el POST de una boleta ya declarada.
        encontrada = (_boleta_anulada(empresa, ruc, tipo, numero, codigo)
                      or _boleta_en_resumen(empresa, numero, codigo))
        if encontrada and (estado_sfs is None or encontrada.estado not in rechazos.ESTADOS_RECHAZO | {"anulado"}):
            return encontrada
    if tipo in ("01", "07", "08") and (estado_sfs is None or estado_sfs["ind_situ"] in reenvio.ESTADOS_ABIERTOS):
        confirmado = verificaciones.confirmado(ruc, tipo, numero)
        accion, detalle = reenvio.resultado_de_sunat(*confirmado) if confirmado else (None, "")
        if accion == reenvio.YA_EN_SUNAT:
            return EstadoComprobante(**_ya_en_sunat(empresa, tipo, numero, detalle, _INCLUIR_VALIDOS))
        if accion == reenvio.BAJA_EN_SUNAT:
            return EstadoComprobante(**_baja_en_sunat(codigo, detalle))
    if estado_sfs is None:
        raise HTTPException(status_code=404, detail=f"No existe el comprobante {codigo} para el RUC {ruc}.")

    if tipo == "RC" and estado_sfs["ind_situ"] not in consultas._ESTADOS_CON_CDR:
        # El resumen diario es asíncrono en SUNAT (ticket, no CDR inmediato) — si
        # ya hay veredicto, esto lo resuelve acá mismo. Ver app/ticket_resumen.py
        # para el porqué no lo hace SFS solo.
        diagnostico = ticket_resumen.resolver_ticket_pendiente(empresa, ruc, numero)
        if diagnostico:
            logger.info("Resumen %s-%s: %s", ruc, numero, diagnostico)
            estado_sfs = consultas.consultar_estado(empresa.bd_path, ruc, tipo, numero)

    # El GET siempre adjunta ambos (cuando ya existen): lo usa quien necesita archivar
    # el comprobante una vez aceptado, y pesan pocos KB.
    xml, cdr = _adjuntos(empresa, ruc, tipo, numero, estado_sfs["ind_situ"], _INCLUIR_VALIDOS)

    estado = estados.legible(estado_sfs["ind_situ"])
    codigo_error = descripcion_error = None
    if estado in rechazos.ESTADOS_RECHAZO:
        codigo_error = rechazos.extraer_codigo(estado_sfs["des_obse"])
        descripcion_error = consultas.descripcion_error(empresa.bd_path, codigo_error)
        # Cubre lo que no pasó por un POST (un resumen resuelto por ticket, o un
        # rechazo anterior a este registro); no repite el que ya se anotó.
        rechazos.registrar(ruc, codigo, estado, estado_sfs["des_obse"], "consulta",
                           descripcion_error=descripcion_error)

    datos = qr.leer_xml(empresa.firma_dir, ruc, tipo, numero) if estados.firmado(estado_sfs["ind_situ"]) else None
    return EstadoComprobante(
        codigo=codigo,
        estado=estado,
        des_obse=estado_sfs["des_obse"],
        fec_gene=estado_sfs["fec_gene"],
        fec_envi=estado_sfs["fec_envi"],
        hash=datos["hash"] if datos else None,
        qr=datos["qr"] if datos else None,
        codigo_error=codigo_error,
        descripcion_error=descripcion_error,
        xml=xml,
        cdr=cdr,
    )


@app.get("/empresas/{ruc}/rechazos")
def listar_rechazos(
    ruc: str,
    desde: Optional[date] = Query(None, description="Solo desde este día (hora de Lima), AAAA-MM-DD"),
    origen: Optional[str] = Query(None, description="sunat | sfs | validacion | red | resumen | consulta | reintento | alerta"),
    limite: int = Query(100, ge=1, le=1000),
):
    """
    Lo que salió mal con los comprobantes de esta empresa, lo más reciente primero:
    rechazos de SUNAT, fallos de SFS, payloads inválidos y cortes. Es el registro que
    no se pisa cuando un comprobante se corrige y se reenvía bien. Ver app/rechazos.py.
    """
    _empresa_o_404(ruc)
    # Lo anulado por plazo vencido ya está cerrado (ver /reintentos?estado=anulado): sus
    # fallos viejos no se vuelven a mostrar como rechazos.
    anulados = {f["codigo"] for f in reintentos.listar(ruc, reintentos.ANULADO)}
    items = [e for e in rechazos.listar(ruc, desde=desde, origen=origen, limite=1000000)
             if e.get("codigo") not in anulados][:limite]
    return {"ruc": ruc, "total": len(items), "rechazos": items}


@app.get("/empresas/{ruc}/reintentos")
def listar_reintentos(
    ruc: str,
    estado: Optional[str] = Query(None, description="activo | manual | resuelto | anulado"),
):
    """
    Seguimiento del reintento automático de los comprobantes que fallaron por un motivo
    transitorio, y de los que quedaron para intervención manual (`estado=manual`: un
    error definitivo, o se agotaron las rondas). Ver app/reintentos.py.
    """
    _empresa_o_404(ruc)
    if estado and estado not in (reintentos.ACTIVO, reintentos.MANUAL, reintentos.RESUELTO, reintentos.ANULADO):
        raise HTTPException(status_code=400, detail="estado debe ser activo, manual, resuelto o anulado")
    items = reintentos.listar(ruc, estado)
    return {"ruc": ruc, "total": len(items), "reintentos": items}


@app.get("/empresas/{ruc}/resumenes")
def listar_resumenes(
    ruc: str,
    desde: Optional[date] = Query(None, description="Solo resúmenes enviados desde este día (hora de Lima), AAAA-MM-DD"),
    limite: int = Query(100, ge=1, le=1000),
):
    """
    Los resúmenes diarios de boletas de esta empresa, el más reciente primero: qué boletas
    declaró cada uno y cómo va (el estado se lee en vivo). Los resúmenes ahora los envía la
    API sola al terminar el día (ver app/resumen_automatico.py); esta es la forma de saber en
    cuál quedó cada boleta. Una boleta también responde con el estado de su resumen en
    GET /comprobantes/03-{numeración}.
    """
    empresa = _empresa_o_404(ruc)
    desde_epoch = int(datetime.combine(desde, datetime.min.time(), tzinfo=rechazos._LIMA).timestamp()) if desde else None
    items = []
    for r in registro_resumenes.listar(ruc, desde_epoch, limite):
        sfs = consultas.consultar_estado(empresa.bd_path, ruc, "RC", r["numeracion_rc"])
        estado, des_obse = (estados.legible(sfs["ind_situ"]), sfs["des_obse"]) if sfs else ("desconocido", "")
        if (estado in ("aceptado", "aceptado_con_observaciones")
                and registro_resumenes.situacion_rc(empresa, r["numeracion_rc"]) == registro_resumenes.RECHAZADA):
            # SFS lo muestra cerrado, pero su CDR es un rechazo: quien emitió debe saberlo para
            # volver a mandar esas boletas (las que ya consten en otro resumen no se repiten).
            estado, des_obse = "rechazado", "SUNAT rechazó este resumen, según su CDR"
        items.append({
            "numeracion_rc": r["numeracion_rc"],
            "codigo": f"RC-{r['numeracion_rc']}",
            "fecha_referencia": r["fecha_referencia"],
            "enviado_en": datetime.fromtimestamp(r["enviado_en"], rechazos._LIMA).isoformat(timespec="seconds"),
            "cantidad_boletas": len(r["boletas"]),
            "boletas": r["boletas"],
            # Boletas de resúmenes anteriores que este RC llevó con estado 3 (anuladas).
            "anuladas": anulaciones.de_rc(ruc, r["numeracion_rc"]),
            "estado": estado,
            "des_obse": des_obse,
        })
    return {"ruc": ruc, "total": len(items), "resumenes": items}


@app.post("/empresas/{ruc}/resumenes-diarios")
def crear_resumen_diario(ruc: str):
    """
    Arma y envía el resumen diario (RC) con las boletas de días anteriores que
    quedaron generadas y a la espera (ver sfs_cliente.TIPOS_SIN_ENVIO_INDIVIDUAL).
    Desde que la API los envía sola al terminar el día (app/resumen_automatico.py) ya
    no hace falta llamarlo; sigue disponible para forzarlo a mano y no hace nada malo
    si se llama de más: sin boletas pendientes, responde sin crear un RC vacío.
    """
    empresa = _empresa_o_404(ruc)
    try:
        # El mismo candado que el envío automático (app/resumen_automatico.py): no se cruzan.
        with reintentos.bloqueo(ruc, "RESUMEN"):
            resultado = resumenes.armar_y_enviar_resumen(empresa, ruc)
        if resultado["estado"] in rechazos.ESTADOS_RECHAZO:
            # Las boletas van en el detalle: es lo que permite saber cuáles reencolar
            rechazos.registrar(ruc, resultado["numeracion_rc"], resultado["estado"],
                               resultado["des_obse"], "resumen",
                               detalle={"boletas": resultado["boletas"], "anuladas": resultado["anuladas"]},
                               descripcion_error=resultado["descripcion_error"])
        return resultado
    except resumenes.SinPendientes:
        return {"mensaje": "No hay boletas de días anteriores pendientes de resumir."}
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except sfs_cliente.SfsDocumento as e:
        logger.error("SFS no pudo con el resumen de %s: %s", ruc, e)
        raise HTTPException(status_code=409, detail=f"SFS no pudo procesar el resumen: {e}") from e
    except sfs_cliente.SfsError as e:
        logger.error("SFS no disponible armando resumen para %s: %s", ruc, e)
        alertas.emitir(alertas.SERVICIO_NO_DISPONIBLE, ruc, str(e))
        return _no_disponible(str(e))

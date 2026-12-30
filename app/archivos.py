"""
Escritura de los 5 archivos que SFS lee de su carpeta DATA, a partir del payload
que llega por REST — no de una fila de BD, así que no hace falta obtener_items()
ni obtener_receptor() (ver sfs/archivos.py, la versión del daemon): acá el
receptor y los ítems ya vienen completos en el request.

Dos diferencias a propósito respecto de sfs/archivos.py:
  1. Extensiones en MAYÚSCULAS. El jar de SFS las busca así (.CAB/.DET/.TRI/.LEY),
     y en Windows nunca importó porque NTFS no distingue mayúsculas de minúsculas;
     en Linux sí. Confirmado a la fuerza migrando SFS a Lightsail — ver la memoria
     de esa migración. sfs/archivos.py sigue en minúsculas porque hoy solo corre en
     Windows; el día que el daemon también corra en Linux, aplica el mismo cambio.
  2. fecha_emision se usa tal cual llega, sin pasar por fecha_local()/desfase de
     reloj de BD: ese ajuste existía porque el daemon leía fechas en UTC desde SQL
     Server. Acá el caller ya manda la hora local de Lima directamente — es su
     responsabilidad, se documenta en el esquema de entrada.
"""
import os
from datetime import datetime

from dominio.comprobante import _nombre_base, _linea_detalle, _linea_placa, _placa
from dominio.montos import formatear_decimal, _base_e_igv
from dominio.texto import _campo_pipe

from .esquemas import ComprobanteEntrada

_EXT_CABECERA = {"07": "NOT", "08": "NOT"}
_EXT_CABECERA_POR_DEFECTO = "CAB"
_EXT_DATA = ("CAB", "NOT", "DET", "TRI", "LEY", "PAG", "ADE")
_TIPOS_SIN_FORMA_PAGO = {"03", "07", "08"}
_TIPOS_NOTA = {"07", "08"}
_TIPO_FACTURA = "01"


def _escribir_archivo(ruta: str, contenido: str):
    """Escritura atómica (tmp + rename), igual que utilidades_files.escribir_archivo
    — duplicada acá en vez de importada para no arrastrar config.py (ver __init__.py
    de este paquete: esa importación dispara logging.basicConfig() del daemon)."""
    tmp = ruta + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(contenido)
    os.replace(tmp, ruta)


def _borrar_si_existe(ruta: str):
    """Limpia un archivo de una generación anterior que ya no corresponde (p.ej. un
    .CAB viejo si ahora el mismo número se reenvía como nota) — sin esto, SFS vería
    los dos y tomaría el que no es."""
    try:
        os.remove(ruta)
    except FileNotFoundError:
        pass


def validar(comp: ComprobanteEntrada) -> None:
    """ValueError si el dato no se puede emitir. No escribe nada."""
    tipo_comp = comp.tipo_comprobante  # ya normalizado a código por el validator

    if tipo_comp in _TIPOS_NOTA:
        ref = comp.referencia
        if ref is None:
            raise ValueError("Una nota de crédito/débito requiere 'referencia'.")
        # Sin motivo (catálogo 09/10) o sin documento afectado no se emite: inventarlos
        # solo mueve el rechazo a SUNAT, donde no se puede deshacer.
        if not ref.tipo_nota.strip():
            raise ValueError("La nota requiere 'referencia.tipo_nota' (código del catálogo 09/10).")
        if not ref.numeracion_documento_afectado.strip() or not ref.tipo_documento_afectado.strip():
            raise ValueError("La nota requiere el documento afectado (tipo y numeración).")

    # SUNAT da 2800 si una factura no trae RUC (tipo 6) del receptor, y reenviar no
    # lo arregla; el valor por defecto "0"/"00000000" solo sirve para una boleta.
    if tipo_comp == "01":
        rec = comp.receptor
        if rec.tipo_documento != "6" or not (rec.numero_documento.isdigit() and len(rec.numero_documento) == 11):
            raise ValueError("Una factura requiere receptor con tipo_documento '6' y RUC de 11 dígitos.")

    # Boleta de más de S/ 700: el receptor debe estar identificado con DNI (tipo "1",
    # 8 dígitos) o carnet de extranjería (tipo "4", hasta 12 caracteres), y el número
    # no puede ser todo ceros (el "00000000" por defecto es el cliente anónimo).
    if tipo_comp == "03" and comp.total > 700:
        rec = comp.receptor
        num = rec.numero_documento.strip()
        valido = (
            (rec.tipo_documento == "1" and num.isdigit() and len(num) == 8)
            or (rec.tipo_documento == "4" and num.isalnum() and len(num) <= 12)
        ) and num.strip("0") != ""
        if not valido:
            raise ValueError(
                "Una boleta mayor a S/ 700 requiere receptor identificado con DNI "
                "(tipo_documento '1', 8 dígitos) o carnet de extranjería "
                "(tipo_documento '4'), con número distinto de 0."
            )


def totales(comp: ComprobanteEntrada) -> tuple:
    """(gravadas, igv, total) que se declaran, calculando lo que no vino.

    Sin gravadas/igv se asume todo gravado al 18% — mismo criterio que
    dominio/montos.py:_base_e_igv (ver su docstring: es lo que corresponde salvo que haya
    ítems exonerados/gratuitos, que necesitarían el tipo de afectación, no soportado acá)."""
    if comp.gravadas is not None and comp.igv is not None:
        gravadas, igv = comp.gravadas, comp.igv
    else:
        gravadas, igv = _base_e_igv(comp.total)
    return formatear_decimal(gravadas), formatear_decimal(igv), formatear_decimal(comp.total)


def escribir_comprobante(comp: ComprobanteEntrada, ruc_emisor: str, data_dir: str) -> dict:
    """
    Escribe los 5 archivos en data_dir. Devuelve {"base", "igv", "total"}:
    - "base" (<ruc>-<tipo>-<serie>-<correlativo>) es el NOM_ARCH que usa SFS —
      para después consultar su estado por sfs_cliente/consultas.
    - "igv"/"total" son los montos que de verdad quedaron escritos (si no
      vinieron en el request, se calculan acá) — el caller los necesita tal
      cual para armar el QR (ver app/qr.py), que debe coincidir con lo firmado.
    """
    validar(comp)
    tipo_comp = comp.tipo_comprobante  # ya normalizado a código por el validator
    num_comp = comp.numeracion_comprobante
    es_nota = tipo_comp in _TIPOS_NOTA

    base = _nombre_base(ruc_emisor, tipo_comp, num_comp)
    os.makedirs(data_dir, exist_ok=True)
    ext_cab = _EXT_CABECERA.get(tipo_comp, _EXT_CABECERA_POR_DEFECTO)
    rutas = {e: os.path.join(data_dir, f"{base}.{e}") for e in _EXT_DATA}

    tipo_doc_rec = _campo_pipe(comp.receptor.tipo_documento, "0")
    num_doc_rec = _campo_pipe(comp.receptor.numero_documento, "00000000")
    razon_social = _campo_pipe(comp.receptor.razon_social, "CLIENTE VARIOS")
    moneda = _campo_pipe(comp.tipo_moneda, "PEN")
    monto_letras = _campo_pipe(comp.monto_letras, "SIN DESCRIPCION")

    fecha_str = comp.fecha_emision.strftime("%Y-%m-%d")
    hora_str = comp.fecha_emision.strftime("%H:%M:%S")

    tot_grav, tot_igv, tot_venta = totales(comp)
    linea_totales = (
        f"{tot_igv:.2f}|{tot_grav:.2f}|{tot_venta:.2f}|"
        f"0.00|0.00|0.00|{tot_venta:.2f}|2.1|2.0|\n"
    )

    if es_nota:
        ref = comp.referencia
        cod_motivo = _campo_pipe(ref.tipo_nota)
        tip_afectado = _campo_pipe(ref.tipo_documento_afectado)
        num_afectado = _campo_pipe(ref.numeracion_documento_afectado)
        des_motivo = _campo_pipe(ref.motivo_documento_afectado, "OTROS CONCEPTOS")
        _escribir_archivo(rutas["NOT"],
            f"0101|{fecha_str}|{hora_str}|0000|{tipo_doc_rec}|{num_doc_rec}|"
            f"{razon_social}|{moneda}|{cod_motivo}|{des_motivo}|{tip_afectado}|{num_afectado}|"
            + linea_totales
        )
        # Un .CAB sobrante haría que SFS tome la nota por una factura/boleta (SFS
        # reconoce el tipo por la extensión de la cabecera, no por el contenido).
        _borrar_si_existe(rutas["CAB"])
    else:
        _escribir_archivo(rutas["CAB"],
            f"0101|{fecha_str}|{hora_str}|-|0000|{tipo_doc_rec}|{num_doc_rec}|"
            f"{razon_social}|{moneda}|" + linea_totales
        )
        _borrar_si_existe(rutas["NOT"])

    if tipo_comp in _TIPOS_SIN_FORMA_PAGO:
        _borrar_si_existe(rutas["PAG"])
    else:
        _escribir_archivo(rutas["PAG"], f"Contado|{tot_venta:.2f}|{moneda}|\n")

    _escribir_archivo(rutas["TRI"], f"1000|IGV|VAT|{tot_grav:.2f}|{tot_igv:.2f}|\n")
    _escribir_archivo(rutas["LEY"], f"1000|{monto_letras}|\n")

    lineas_det = [_linea_detalle(item.model_dump()) for item in comp.items]
    _escribir_archivo(rutas["DET"], "".join(lineas_det))

    # .ADE: la placa por ítem, solo en facturas (sustento de gasto del art. 37). Es
    # opcional: sin ninguna placa no se escribe, y se borra el de un envío anterior.
    placas = [_placa(item.placa) for item in comp.items] if tipo_comp == _TIPO_FACTURA else []
    lineas_ade = [_linea_placa(i, p) for i, p in enumerate(placas, start=1) if p]
    if lineas_ade:
        _escribir_archivo(rutas["ADE"], "".join(lineas_ade))
    else:
        _borrar_si_existe(rutas["ADE"])

    return {"base": base, "igv": float(tot_igv), "total": float(tot_venta)}


def leer_cabecera_boleta(data_dir: str, ruc_emisor: str, numero: str) -> dict | None:
    """
    Relee el .CAB que escribir_comprobante() ya dejó para esta boleta, para
    reconstruir sus datos sin tener una BD propia — los necesita
    app/resumenes.py para armar la línea del .RDI/.TRD. None si el archivo no
    está (boleta ya consumida, o nunca existió).

    Columnas del .CAB de una boleta/factura (ver escribir_comprobante, rama no
    nota): 0101|fecha|hora|-|0000|tipoDocRec|numDocRec|razonSocial|moneda|
    igv|grav|total|0.00|0.00|0.00|total|2.1|2.0|
    """
    base = _nombre_base(ruc_emisor, "03", numero)
    ruta = os.path.join(data_dir, f"{base}.CAB")
    try:
        with open(ruta, encoding="utf-8") as fh:
            campos = fh.readline().rstrip("\n").split("|")
    except FileNotFoundError:
        return None
    if len(campos) < 12:
        return None
    return {
        "numeracion_comprobante": numero,
        "fecha_emision": campos[1],
        "receptor": {"tipo_documento": campos[5], "numero_documento": campos[6]},
        "igv": float(campos[9]),
        "gravadas": float(campos[10]),
        "total": float(campos[11]),
    }


def leer_fecha_y_total(data_dir: str, ruc_emisor: str, tipo: str, numero: str) -> tuple[datetime, float] | None:
    """
    (fecha de emisión, total) de una factura o nota, releídos de la cabecera que
    escribir_comprobante() dejó en DATA. Los necesita la consulta a SUNAT antes de un
    reenvío (ver app/consulta_integrada.py) cuando nadie está mandando el payload: el
    reintento automático de app/reintentos.py. None si los archivos ya no están.

    Cabecera de factura (.CAB): 0101|fecha|hora|-|0000|tipoDoc|numDoc|razón|moneda|igv|grav|total|...
    Cabecera de nota (.NOT):    0101|fecha|hora|0000|tipoDoc|numDoc|razón|moneda|motivo|desc|
                                tipoAfectado|numAfectado|igv|grav|total|...
    """
    ext, col_total = ("NOT", 14) if tipo in _TIPOS_NOTA else ("CAB", 11)
    ruta = os.path.join(data_dir, f"{_nombre_base(ruc_emisor, tipo, numero)}.{ext}")
    try:
        with open(ruta, encoding="utf-8") as fh:
            campos = fh.readline().rstrip("\n").split("|")
        fecha = datetime.strptime(f"{campos[1]} {campos[2]}", "%Y-%m-%d %H:%M:%S")
        return fecha, float(campos[col_total])
    except (OSError, IndexError, ValueError):
        return None


def escribir_resumen(data_dir: str, ruc_emisor: str, numeracion_rc: str, lineas_rdi: list, lineas_trd: list) -> str:
    """Escribe el .RDI/.TRD de un resumen diario. numeracion_rc lleva el prefijo
    completo ("RC-20261003-001"); el nombre de archivo en DATA va sin él —
    validarNombreArchivo() del SFS exige exactamente 4 tramos (ruc-tipo-serie-
    numero), y con el prefijo serían 5 y el SFS lo descarta en silencio."""
    sin_prefijo = numeracion_rc[3:] if numeracion_rc.startswith("RC-") else numeracion_rc
    base = _nombre_base(ruc_emisor, "RC", sin_prefijo)
    os.makedirs(data_dir, exist_ok=True)
    _escribir_archivo(os.path.join(data_dir, f"{base}.RDI"), "".join(lineas_rdi))
    _escribir_archivo(os.path.join(data_dir, f"{base}.TRD"), "".join(lineas_trd))
    return base


def limpiar_boleta(data_dir: str, ruc_emisor: str, numero: str):
    """Borra los archivos de una boleta ya incluida y enviada dentro de un
    resumen — queda 'consumida', igual que _limpiar_data_cerrados() del daemon
    hace con cualquier documento ya cerrado."""
    base = _nombre_base(ruc_emisor, "03", numero)
    for ext in ("CAB", "DET", "TRI", "LEY"):
        _borrar_si_existe(os.path.join(data_dir, f"{base}.{ext}"))

"""
QR de SUNAT: 10 campos separados por "|" (RUC emisor, tipo, serie, correlativo,
IGV, total, fecha de emisión, tipo y número de documento del receptor, hash).

Los primeros 9 ya los tiene facturador-api del propio request — el único que
hace falta sacar del XML firmado es el hash (el DigestValue de la firma
XML-DSig). Confirmado inspeccionando un XML real generado por esta instalación
de SFS: NO arma el QR solo — el <cbc:Note languageLocaleID="1000"> lo usa para
el monto en letras, no para el QR — así que lo arma facturador-api.
"""
import os
import xml.etree.ElementTree as ET

from datetime import datetime

from dominio.comprobante import _nombre_base

_NS_DS = "{http://www.w3.org/2000/09/xmldsig#}"


def extraer_hash(firma_dir: str, ruc_emisor: str, tipo: str, numero: str) -> str | None:
    """DigestValue del XML firmado que SFS dejó en FIRMA/, o None si el archivo
    no existe todavía o no se pudo leer (p.ej. llamado antes de que SFS termine
    de escribirlo)."""
    base = _nombre_base(ruc_emisor, tipo, numero)
    ruta = os.path.join(firma_dir, f"{base}.xml")
    try:
        root = ET.parse(ruta).getroot()
    except (OSError, ET.ParseError):
        return None
    digest = root.find(f".//{_NS_DS}DigestValue")
    return digest.text if digest is not None else None


def _texto(nodo, *ruta) -> str | None:
    """Texto del primer descendiente por nombre local, sin atarse a los prefijos del XML."""
    for nombre in ruta:
        nodo = next((h for h in nodo if h.tag.rsplit("}", 1)[-1] == nombre), None)
        if nodo is None:
            return None
    return (nodo.text or "").strip() or None


def leer_xml(firma_dir: str, ruc_emisor: str, tipo: str, numero: str) -> dict | None:
    """Los datos que declara el XML firmado: fecha, total, igv, receptor, hash y el qr ya
    armado. None si no hay XML o le falta alguno."""
    try:
        raiz = ET.parse(os.path.join(firma_dir, f"{_nombre_base(ruc_emisor, tipo, numero)}.xml")).getroot()
        total = _texto(raiz, "LegalMonetaryTotal", "PayableAmount") or _texto(raiz, "RequestedMonetaryTotal", "PayableAmount")
        fecha = datetime.strptime(_texto(raiz, "IssueDate"), "%Y-%m-%d")
        total, igv = float(total), float(_texto(raiz, "TaxTotal", "TaxAmount"))
    except (OSError, ET.ParseError, TypeError, ValueError):
        return None
    nodo = raiz
    for nombre in ("AccountingCustomerParty", "Party", "PartyIdentification", "ID"):
        nodo = next((h for h in nodo if h.tag.rsplit("}", 1)[-1] == nombre), None)
        if nodo is None:
            return None
    digest = raiz.find(f".//{_NS_DS}DigestValue")
    if digest is None or not digest.text:
        return None
    serie, correlativo = numero.split("-", 1) if "-" in numero else ("0000", numero)
    tipo_doc, num_doc = nodo.get("schemeID") or "0", (nodo.text or "").strip()
    return {
        "fecha": fecha, "total": total, "igv": igv, "hash": digest.text,
        "qr": construir(ruc_emisor=ruc_emisor, tipo=tipo, serie=serie, correlativo=correlativo, igv=igv, total=total,
                        fecha_emision=f"{fecha:%Y-%m-%d}", tipo_doc_receptor=tipo_doc, num_doc_receptor=num_doc,
                        hash_=digest.text),
    }


def construir(
    ruc_emisor: str, tipo: str, serie: str, correlativo: str,
    igv: float, total: float, fecha_emision: str,
    tipo_doc_receptor: str, num_doc_receptor: str, hash_: str,
) -> str:
    return "|".join([
        ruc_emisor, tipo, serie, correlativo,
        f"{igv:.2f}", f"{total:.2f}", fecha_emision,
        tipo_doc_receptor, num_doc_receptor, hash_,
    ])

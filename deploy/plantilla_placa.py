"""
Ajusta la plantilla ConvertirFacturaXML.ftl de SFS para la placa (propiedad 7000).

La plantilla original ya convierte el .ADE en cac:AdditionalItemProperty, pero:
  - no pone listURI en cbc:NameCode;
  - SFS escribe los textos en UTF-8 y declara ISO-8859-1, así que la "ú" de "Número"
    llegaría dañada a SUNAT. Para el código 7000 el nombre se escribe acá como entidad
    XML; el .ADE lo manda sin tilde, por si una instancia no tuviera este ajuste.

Es repetible: si ya está aplicado no toca nada. Deja un respaldo <plantilla>.antes_placa.

    python3 deploy/plantilla_placa.py /home/ubuntu/empresas/mala/sunat_archivos/sfs/VALI [...]
"""
import os
import sys

NOMBRE_ANTES = b"<cbc:Name><![CDATA[${detalleAdicional.nomPropiedad}]]></cbc:Name>"
NOMBRE_DESPUES = (
    b'<#if detalleAdicional.codPropiedad == "7000"><cbc:Name>Gastos Art.37 Renta: N&#250;mero de Placa</cbc:Name>'
    b"<#else>" + NOMBRE_ANTES + b"</#if>"
)
CODIGO_ANTES = b'listAgencyName="PE:SUNAT">${detalleAdicional.codPropiedad}</cbc:NameCode>'
CODIGO_DESPUES = (
    b'listAgencyName="PE:SUNAT" listURI="urn:pe:gob:sunat:cpe:see:gem:catalogos:catalogo55">'
    b"${detalleAdicional.codPropiedad}</cbc:NameCode>"
)


def ajustar(vali: str) -> str:
    ruta = os.path.join(vali, "ConvertirFacturaXML.ftl")
    with open(ruta, "rb") as fh:
        original = fh.read()
    if NOMBRE_DESPUES in original and CODIGO_DESPUES in original:
        return "ya estaba aplicado"
    if original.count(NOMBRE_ANTES) != 1 or original.count(CODIGO_ANTES) != 1:
        raise SystemExit(f"{ruta}: la plantilla no es la esperada; no se tocó.")
    nuevo = original.replace(NOMBRE_ANTES, NOMBRE_DESPUES).replace(CODIGO_ANTES, CODIGO_DESPUES)
    with open(ruta + ".antes_placa", "wb") as fh:
        fh.write(original)
    tmp = ruta + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(nuevo)
    os.replace(tmp, ruta)
    return "aplicado"


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    for carpeta in sys.argv[1:]:
        print(carpeta, "->", ajustar(carpeta))

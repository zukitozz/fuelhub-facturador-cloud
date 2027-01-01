"""
Agrega la tasa del IGV (cbc:Percent) a la plantilla ConvertirRBoletasXML.ftl de SFS.

Desde el 1/1/2027 SUNAT rechaza entero, con 2992 "Tasa del tributo faltante para código
1000", todo resumen diario cuyas líneas no lleven la tasa, y la plantilla original no la
pone. Va antes de cac:TaxScheme: en otro lugar no cumple el esquema. Solo para el tributo
1000; las operaciones gratuitas (9996) también la exigirían, pero hoy no se declaran.

SFS lee la plantilla en cada documento, así que no hay que reiniciarlo. Es repetible: si
ya está aplicado no toca nada. Deja un respaldo <plantilla>.antes_tasa.

    python3 deploy/plantilla_resumen.py /home/ubuntu/empresas/mala/sunat_archivos/sfs/VALI [...]
"""
import os
import re
import sys

TASA = (
    b'<#if detalleTributosDocResumen.ideTributoRd == "1000">'
    b"<cbc:Percent>18.00</cbc:Percent></#if>"
)
ANTES = re.compile(
    rb"(<cac:TaxCategory>)(\s*)(<cac:TaxScheme>\s*<cbc:ID>\$\{detalleTributosDocResumen\.ideTributoRd\}</cbc:ID>)"
)


def ajustar(vali: str) -> str:
    ruta = os.path.join(vali, "ConvertirRBoletasXML.ftl")
    with open(ruta, "rb") as fh:
        original = fh.read()
    if TASA in original:
        return "ya estaba aplicado"
    nuevo, cambios = ANTES.subn(lambda m: m[1] + m[2] + TASA + m[2] + m[3], original)
    if cambios != 1 or b"cbc:Percent" in original:
        raise SystemExit(f"{ruta}: la plantilla no es la esperada; no se tocó.")
    with open(ruta + ".antes_tasa", "wb") as fh:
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

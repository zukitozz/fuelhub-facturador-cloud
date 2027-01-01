"""La tasa del IGV en la plantilla del resumen diario. Correr: python pruebas/test_plantilla_resumen.py"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "deploy"))
from plantilla_resumen import TASA, ajustar  # noqa: E402

ORIGINAL = (
    b"<cac:TaxSubtotal>\r\n  <cac:TaxCategory>\r\n    <cac:TaxScheme>\r\n"
    b"      <cbc:ID>${detalleTributosDocResumen.ideTributoRd}</cbc:ID>\r\n"
    b"    </cac:TaxScheme>\r\n  </cac:TaxCategory>\r\n</cac:TaxSubtotal>\r\n"
)


def leer(ruta):
    with open(ruta, "rb") as fh:
        return fh.read()


with tempfile.TemporaryDirectory() as vali:
    ruta = os.path.join(vali, "ConvertirRBoletasXML.ftl")
    with open(ruta, "wb") as fh:
        fh.write(ORIGINAL)

    assert ajustar(vali) == "aplicado"
    nuevo = leer(ruta)
    assert nuevo.count(TASA) == 1
    assert nuevo.index(b"<cac:TaxCategory>") < nuevo.index(TASA) < nuevo.index(b"<cac:TaxScheme>")
    assert nuevo.replace(TASA + b"\r\n    ", b"") == ORIGINAL, "solo debe agregar la tasa"
    assert leer(ruta + ".antes_tasa") == ORIGINAL

    assert ajustar(vali) == "ya estaba aplicado"
    assert leer(ruta) == nuevo and leer(ruta + ".antes_tasa") == ORIGINAL

    with open(ruta, "wb") as fh:
        fh.write(b"<otra/>")
    try:
        ajustar(vali)
        raise AssertionError("una plantilla desconocida no se debe tocar")
    except SystemExit:
        pass
    assert leer(ruta) == b"<otra/>"

print("OK: plantilla del resumen con la tasa del IGV")

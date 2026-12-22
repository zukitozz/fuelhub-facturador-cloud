"""El código de producto SUNAT va en la columna 4 del .DET y nunca impide emitir."""
import os, sys, tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.archivos import escribir_comprobante
from app.esquemas import ComprobanteEntrada

SIN = object()


def columna(dir_, codigo, tipo):
    it = {"descripcion": "DIESEL", "cantidad": 1, "medida": "GLL", "codigo_producto": "5", "valor": 10.0,
          "valor_venta": 10.0, "igv_venta": 1.8, "precio": 11.8}
    if codigo is not SIN:
        it["codigo_sunat"] = codigo
    datos = {"numeracion_comprobante": {"01": "F003-000001", "03": "B003-000001", "07": "FC03-000001"}[tipo],
             "tipo_comprobante": tipo, "fecha_emision": "2026-12-21T10:00:00", "total": 11.8, "items": [it],
             "receptor": {"tipo_documento": "6", "numero_documento": "20497728071", "razon_social": "X"}}
    if tipo == "07":
        datos["referencia"] = {"tipo_nota": "01", "tipo_documento_afectado": "01",
                               "numeracion_documento_afectado": "F003-000001"}
    base = escribir_comprobante(ComprobanteEntrada(**datos), "20605858601", dir_)["base"]
    campos = open(os.path.join(dir_, base + ".DET"), encoding="utf-8").read().rstrip("\n").split("|")
    assert len(campos) == 37 and campos[2] == "5" and campos[4] == "DIESEL", campos
    return campos[3]


with tempfile.TemporaryDirectory() as d:
    for tipo in ("01", "03", "07"):
        assert columna(d, "15101505", tipo) == "15101505" and columna(d, 15101506, tipo) == "15101506"
        for malo in (SIN, None, "", "-", "1510150", "151015055", "ABCDEFGH", "15100000", "1510|505", ["x"], {}):
            assert columna(d, malo, tipo) == "-", malo

print("TODO OK")

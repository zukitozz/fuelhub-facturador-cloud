"""La placa va al .ADE por ítem, solo en facturas, y nunca impide emitir."""
import os, sys, tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.archivos import escribir_comprobante
from app.esquemas import ComprobanteEntrada
from dominio.comprobante import _placa

assert _placa("v8c-932") == "V8C932" and _placa(" AMY 888 ") == "AMY888"
for mala in (None, "", "-", "0", "000000", "SINPLACA", "S/P", "V8C932/AMY888", "A|1234", "ÑÑ1234", 123, ["x"], {}):
    assert _placa(mala) == "", mala

RUC = "20605858601"
SIN = object()


def emitir(dir_, placas, tipo="01"):
    items = []
    for p in placas:
        it = {"descripcion": "DIESEL", "cantidad": 1, "medida": "GLL", "valor": 10.0,
              "valor_venta": 10.0, "igv_venta": 1.8, "precio": 11.8}
        if p is not SIN:
            it["placa"] = p
        items.append(it)
    total = round(11.8 * len(items), 2)
    datos = {"numeracion_comprobante": {"01": "F003-000001", "03": "B003-000001", "07": "FC03-000001"}[tipo],
             "tipo_comprobante": tipo, "fecha_emision": "2026-12-21T10:00:00", "total": total, "items": items,
             "receptor": {"tipo_documento": "6", "numero_documento": "20497728071", "razon_social": "X"}}
    if tipo == "07":
        datos["referencia"] = {"tipo_nota": "01", "tipo_documento_afectado": "01",
                               "numeracion_documento_afectado": "F003-000001"}
    base = escribir_comprobante(ComprobanteEntrada(**datos), RUC, dir_)["base"]
    ruta = os.path.join(dir_, base + ".ADE")
    return open(ruta, encoding="utf-8").read().splitlines() if os.path.exists(ruta) else None


with tempfile.TemporaryDirectory() as d:
    # Varias placas: cada línea la suya; la que no tiene no hereda la de otra
    lineas = emitir(d, ["V8C-932", None, "AMY888"])
    assert [l.split("|")[0] for l in lineas] == ["1", "3"]
    assert [l.split("|")[3] for l in lineas] == ["V8C932", "AMY888"]
    assert all(l.split("|")[2] == "7000" and len(l.split("|")) == 17 for l in lineas)
    # Reenvío del mismo número sin placa: no queda el .ADE viejo
    assert emitir(d, [None]) is None
    # Payload de una estación sin actualizar, placas inválidas o de otro tipo: se emite igual
    for p in (SIN, "", "SIN PLACA", 123, ["x"]):
        assert emitir(d, [p]) is None
    # Boletas y notas: sin placa
    assert emitir(d, ["V8C932"], "03") is None
    assert emitir(d, ["V8C932"], "07") is None

print("TODO OK")

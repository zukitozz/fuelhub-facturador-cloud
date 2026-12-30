"""
sfs_cliente.generar / generar_y_enviar: si el documento no viene en "listaBandejaFacturador"
(con bandejas grandes SFS la devuelve incompleta), se lee su estado de la SQLite de SFS
antes de dar error. Caso real: B003-248733 de Pachacútec, 2026-11-28, bandeja de ~4.700
documentos; SFS la tenía en '02' y la estación recibió 502 en 62 reintentos.
    python pruebas/test_sfs_cliente_bandeja.py
"""
import os, sys, sqlite3, tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app.sfs_cliente as sfs

RUC = "20100000001"
bd = os.path.join(tempfile.mkdtemp(), "BDFacturador.db")
with sqlite3.connect(bd) as c:
    c.execute("CREATE TABLE DOCUMENTO (NUM_RUC TEXT, TIP_DOCU TEXT, NUM_DOCU TEXT, "
              "IND_SITU TEXT, DES_OBSE TEXT, FEC_GENE TEXT, FEC_ENVI TEXT)")


def _set(tipo, numero, situ, obse="-"):
    with sqlite3.connect(bd) as c:
        c.execute("DELETE FROM DOCUMENTO WHERE NUM_RUC=? AND TIP_DOCU=? AND NUM_DOCU=?", (RUC, tipo, numero))
        c.execute("INSERT INTO DOCUMENTO VALUES (?,?,?,?,?,?,?)", (RUC, tipo, numero, situ, obse, "28/11/2026", None))


# Doble de la red: ActualizarPantalla siempre OK; las demás devuelven una lista que NO trae
# el documento (solo otros), como la respuesta truncada de SFS.
llamadas = []
lista_truncada = {"validacion": "EXITO", "listaBandejaFacturador": [
    {"num_ruc": RUC, "tip_docu": "03", "num_docu": "B003-000001", "ind_situ": "02"}]}
al_enviar = None  # efecto en la SQLite al llamar enviarXML


def _post(base_url, path, payload, *_):
    llamadas.append(path)
    if path.endswith("enviarXML.htm") and al_enviar:
        al_enviar()
    return lista_truncada


sfs._post = _post
sfs.time.sleep = lambda s: None

# 1) Boleta ausente de la lista pero en '02' en la SQLite -> se devuelve, sin error.
_set("03", "B003-248733", "02")
fila = sfs.generar("http://x", RUC, "03", "B003-248733", bd_path=bd)
assert fila["ind_situ"] == "02", fila
print("1. Boleta fuera de la lista, leída de la SQLite ->", fila)

# 2) Sin bd_path se mantiene el comportamiento anterior: error.
try:
    sfs.generar("http://x", RUC, "03", "B003-248733")
    raise AssertionError("debió fallar sin bd_path")
except sfs.SfsError as e:
    print("2. Sin bd_path sigue el error ->", e)

# 3) Ni en la lista ni en la SQLite -> error (de verdad no se registró).
try:
    sfs.generar("http://x", RUC, "03", "B003-999999", bd_path=bd)
    raise AssertionError("debió fallar: no está en ningún lado")
except sfs.SfsError as e:
    print("3. Ausente en lista y SQLite -> error ->", e)

# 4) En '01' en la primera pasada: segunda pasada, también leída de la SQLite.
_set("03", "B003-248734", "01")
n = len(llamadas)
orig = sfs._post
def _post_segunda(base_url, path, payload, *_):
    if path.endswith("GenerarComprobante.htm") and llamadas[n:].count("api/GenerarComprobante.htm") == 1:
        _set("03", "B003-248734", "02")  # SFS terminó de firmar entre pasadas
    return orig(base_url, path, payload)
sfs._post = _post_segunda
fila = sfs.generar("http://x", RUC, "03", "B003-248734", bd_path=bd)
assert fila["ind_situ"] == "02", fila
assert llamadas[n:].count("api/GenerarComprobante.htm") == 2, llamadas[n:]
sfs._post = orig
print("4. '01' -> segunda pasada leída de la SQLite ->", fila)

# 5) Factura: generar_y_enviar lee el estado real tras el envío (no el '02' previo).
_set("01", "F003-000100", "02")
al_enviar = lambda: _set("01", "F003-000100", "03", "La Factura numero F003-000100, ha sido aceptada")
fila = sfs.generar_y_enviar("http://x", RUC, "01", "F003-000100", bd_path=bd)
assert fila["ind_situ"] == "03", fila
assert "api/enviarXML.htm" in llamadas
print("5. Factura fuera de la lista tras enviar -> estado real de la SQLite ->", fila)

# 6) Si el documento sí viene en la lista, se usa esa fila (no se abre la SQLite).
lista_truncada["listaBandejaFacturador"].append(
    {"num_ruc": RUC, "tip_docu": "03", "num_docu": "B003-000002", "ind_situ": "02", "des_obse": "de-la-lista"})
fila = sfs.generar("http://x", RUC, "03", "B003-000002", bd_path="/no/existe.db")
assert fila["des_obse"] == "de-la-lista", fila
print("6. En la lista -> se usa la respuesta de SFS ->", fila)

print("OK")

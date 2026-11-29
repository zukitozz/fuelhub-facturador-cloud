"""
Histórico de DOCUMENTO (app/historico.py) e índice por estado: qué se mueve, qué no, y que
lo movido siga consultable y no se reenvíe a SUNAT. Sin SFS ni SUNAT reales.
    python pruebas/test_historico.py
"""
import os, sys, sqlite3, tempfile
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient

import app.configuracion as configuracion
import app.consulta_integrada as ci
import app.sfs_cliente as sfs_cliente
import app.main as main_mod
from app import consultas, historico, reenvio

RUC = "20612016527"
base = tempfile.mkdtemp()
os.environ["FACTURADOR_API_RECHAZOS_LOG"] = os.path.join(base, "rechazos.jsonl")
data_dir = os.path.join(base, "sunat_archivos", "sfs", "DATA")
bd_dir = os.path.join(base, "bd")
for d in (data_dir, os.path.join(base, "sunat_archivos", "sfs", "FIRMA"),
          os.path.join(base, "sunat_archivos", "sfs", "RPTA", "procesados"), bd_dir):
    os.makedirs(d, exist_ok=True)
empresa = configuracion.Empresa(ruc=RUC, nombre="PRUEBA", sfs_base_url="http://localhost:0", ruta_base=base)
bd = empresa.bd_path
main_mod.configuracion.obtener_empresa = lambda ruc: empresa if ruc == RUC else None

with sqlite3.connect(bd) as c:  # esquema real (deploy/esquema_bd.sql), con su llave primaria
    c.executescript(open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                      "deploy", "esquema_bd.sql"), encoding="utf-8").read()
                    .replace("CREATE INDEX IF NOT EXISTS IDX_DOCUMENTO_RUC_SITU_TIPO", "-- "))

AHORA = datetime(2026, 12, 31, 12, 0, 0)
filas = [
    # (tipo, numero, situ, fec_envi)                                  ¿se archiva?
    ("01", "F003-000001", "03", "01/11/2026 10:00:00"),               # sí: aceptada, 60 días
    ("07", "FC03-000001", "11", "2026-11-15 08:00:00.0"),             # sí: nota aceptada, otro formato
    ("01", "F003-000002", "12", "1793000000000"),                     # sí: epoch en ms (oct-2026)
    ("01", "F003-000003", "03", "20/12/2026 10:00:00"),               # no: aceptada hace 11 días
    ("01", "F003-000004", "06", "01/10/2026 10:00:00"),               # no: en error
    ("01", "F003-000005", "10", "01/10/2026 10:00:00"),               # no: rechazada
    ("01", "F003-000006", "05", "01/10/2026 10:00:00"),               # no: anulada ('05' se puede reenviar)
    ("03", "B003-000001", "03", "01/10/2026 10:00:00"),               # no: boleta
    ("RC", "RC-20261001-001", "03", "01/10/2026 10:00:00"),           # no: resumen
    ("01", "F003-000007", "03", "fecha rara"),                        # no: fecha ilegible
    ("01", "F003-000008", "03", None),                                # no: sin fecha
]
with sqlite3.connect(bd) as c:
    for tipo, numero, situ, fec in filas:
        c.execute("INSERT INTO DOCUMENTO (NUM_RUC, TIP_DOCU, NUM_DOCU, IND_SITU, DES_OBSE, FEC_GENE, FEC_ENVI, NOM_ARCH) "
                  "VALUES (?,?,?,?,?,?,?,?)", (RUC, tipo, numero, situ, f"La {numero} ha sido aceptada", fec, fec, f"{RUC}-{tipo}-{numero}"))
ARCHIVABLES = {"F003-000001", "FC03-000001", "F003-000002"}


def en_documento():
    with sqlite3.connect(bd) as c:
        return {n for (n,) in c.execute("SELECT NUM_DOCU FROM DOCUMENTO")}


# 1) Índice: se crea y es idempotente; las búsquedas por estado lo usan.
assert historico.asegurar_indice(bd) and historico.asegurar_indice(bd)
with sqlite3.connect(bd) as c:
    plan = " ".join(r[-1] for r in c.execute(
        "EXPLAIN QUERY PLAN SELECT NUM_DOCU FROM DOCUMENTO WHERE NUM_RUC=? AND TIP_DOCU='03' AND IND_SITU='02'", (RUC,)))
assert historico.INDICE in plan, plan
print("1. Índice creado y usado ->", plan)

# 2) Simular no mueve nada.
r = historico.archivar_aceptados(bd, RUC, 30, ahora=AHORA, simular=True)
assert r == {"archivados": 0, "candidatos": 3, "sin_fecha": 2}, r
assert len(en_documento()) == len(filas) and not os.path.exists(historico.ruta(bd))
print("2. Simulación ->", r)

# 3) Archivar: solo facturas/notas aceptadas con más de 30 días.
r = historico.archivar_aceptados(bd, RUC, 30, ahora=AHORA)
assert r["archivados"] == 3, r
quedan = en_documento()
assert not (quedan & ARCHIVABLES), quedan
assert quedan == {f[1] for f in filas} - ARCHIVABLES, quedan
with sqlite3.connect(historico.ruta(bd)) as c:
    hist = {n: (s, nom, arch) for n, s, nom, arch in c.execute("SELECT NUM_DOCU, IND_SITU, NOM_ARCH, ARCHIVADO_EN FROM DOCUMENTO")}
assert set(hist) == ARCHIVABLES and hist["F003-000001"][1] == f"{RUC}-01-F003-000001" and hist["F003-000001"][2], hist
print("3. Archivados ->", sorted(hist))

# 4) Re-entrante: una segunda corrida no hace nada ni duplica.
r = historico.archivar_aceptados(bd, RUC, 30, ahora=AHORA)
assert r["archivados"] == 0, r
print("4. Segunda corrida ->", r)

# 5) Consulta: cae al histórico; incluir_historico=False mira solo la bandeja viva.
e = consultas.consultar_estado(bd, RUC, "01", "F003-000001")
assert e["ind_situ"] == "03" and e["archivado"] is True, e
assert consultas.consultar_estado(bd, RUC, "01", "F003-000001", incluir_historico=False) is None
assert "archivado" not in consultas.consultar_estado(bd, RUC, "01", "F003-000003")
assert consultas.consultar_estado(bd, RUC, "01", "F003-999999") is None
print("5. consultar_estado ->", e)

# 6) GET /comprobantes de uno archivado: 200 con su estado.
client = TestClient(main_mod.app)
g = client.get(f"/empresas/{RUC}/comprobantes/01-F003-000001")
assert g.status_code == 200 and g.json()["estado"] == "aceptado", (g.status_code, g.text)
print("6. GET de un archivado ->", g.json()["estado"], g.json()["des_obse"])

# 7) El emisor vuelve a mandar uno archivado: no se pregunta a SUNAT, no se genera ni se
#    envía, y los archivos recién escritos en DATA se descartan (SFS no lo registra de nuevo).
def _no_llamar(*a, **k):
    raise AssertionError("un comprobante archivado no debe volver a SFS/SUNAT")
sfs_cliente.generar_y_enviar = _no_llamar
sfs_cliente.generar = _no_llamar
ci.consultar_comprobante = _no_llamar
for ext in ("CAB", "DET", "LEY", "TRI"):
    open(os.path.join(data_dir, f"{RUC}-01-F003-000001.{ext}"), "w").close()
accion, detalle = reenvio.preparar(empresa, RUC, "01", "F003-000001", AHORA, 10.0)
assert accion == reenvio.YA_EN_SUNAT and "histórico" in detalle, (accion, detalle)
assert not [f for f in os.listdir(data_dir) if "F003-000001" in f], os.listdir(data_dir)
print("7. Reenvío de un archivado ->", accion, "|", detalle)

r = client.post(f"/empresas/{RUC}/comprobantes", json={
    "numeracion_comprobante": "F003-000001", "tipo_comprobante": "FACTURA",
    "fecha_emision": "2026-11-01T10:00:00", "total": 1.00, "monto_letras": "UN CON 00/100 SOLES",
    "receptor": {"tipo_documento": "6", "numero_documento": "20123456789", "razon_social": "C"},
    "items": [{"descripcion": "ITEM", "valor": 0.847458, "valor_venta": 0.85, "igv_venta": 0.15, "precio": 1.0}],
})
assert r.status_code in (200, 201), (r.status_code, r.text)
assert "no reenviar" in r.json()["des_obse"], r.json()
assert not [f for f in os.listdir(data_dir) if "F003-000001" in f], os.listdir(data_dir)
print("7b. POST de un archivado ->", r.status_code, r.json()["des_obse"])

# 8) Si SFS cambió la fila entretanto (ya no está aceptada), no se mueve.
with sqlite3.connect(bd) as c:
    c.execute("UPDATE DOCUMENTO SET FEC_ENVI='01/10/2026 10:00:00' WHERE NUM_DOCU='F003-000003'")
orig_fecha = historico._fecha
def _fecha_y_cambio(v):  # simula que SFS la pasa a '10' justo después de leerla
    with sqlite3.connect(bd) as c:
        c.execute("UPDATE DOCUMENTO SET IND_SITU='10' WHERE NUM_DOCU='F003-000003'")
    return orig_fecha(v)
historico._fecha = _fecha_y_cambio
r = historico.archivar_aceptados(bd, RUC, 30, ahora=AHORA)
historico._fecha = orig_fecha
assert r["archivados"] == 0 and "F003-000003" in en_documento(), r
print("8. Cambió de estado entre lectura y archivo -> se queda ->", r)

print("OK")

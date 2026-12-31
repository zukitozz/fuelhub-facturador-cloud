"""
deploy/redeclarar_resumen.py: un resumen con CDR de rechazo se declara de nuevo, una sola vez.
    python pruebas/test_redeclarar_resumen.py
"""
import os, sqlite3, sys, tempfile, zipfile
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app.anulaciones as anulaciones
import app.configuracion as configuracion
import app.registro_resumenes as registro
import app.sfs_cliente as sfs
import deploy.redeclarar_resumen as red
from dominio.resumen_diario import _linea_rdi, _linea_trd

RUC = "20612024821"
hoy = datetime.now(timezone(timedelta(hours=-5))).date()
base = tempfile.mkdtemp()
os.environ["FACTURADOR_API_REINTENTOS_BD"] = os.path.join(base, "reintentos.db")
e = configuracion.Empresa(ruc=RUC, nombre="PRUEBA", sfs_base_url="http://localhost:0", ruta_base=base)
configuracion.obtener_empresa = lambda ruc: e if ruc == RUC else None
for d in (e.data_dir, e.procesados_dir, os.path.dirname(e.bd_path)):
    os.makedirs(d)


def bd(sql, p=()):
    with sqlite3.connect(e.bd_path) as c:
        return c.execute(sql, p).fetchall()


bd("CREATE TABLE DOCUMENTO (NUM_RUC TEXT, TIP_DOCU TEXT, NUM_DOCU TEXT, IND_SITU TEXT, DES_OBSE TEXT, "
   "FEC_GENE TEXT, FEC_ENVI TEXT, NUM_TICKET TEXT)")


def cdr(rc, codigo):
    with zipfile.ZipFile(os.path.join(e.rpta_dir, f"R{RUC}-RC-{rc}.zip"), "w") as z:
        z.writestr("R.xml", f'<a xmlns:cbc="u"><cbc:ResponseCode>{codigo}</cbc:ResponseCode></a>')


def resumen(rc, numeros, dias=1, codigo=None, anuladas=()):
    f = hoy - timedelta(days=dias)
    rdi, trd = [], []
    for i, n in enumerate([*numeros, *anuladas], start=1):
        b = {"numeracion_comprobante": n, "gravadas": 100 + i, "igv": 18, "total": 118 + i}
        rdi.append(_linea_rdi(str(f), str(f), b, {"tipo_documento": "1", "numero_documento": f"4000000{i}"},
                              "3" if n in anuladas else "1"))
        trd.append(_linea_trd(i, b))
    for ext, lineas in (("RDI", rdi), ("TRD", trd)):
        open(os.path.join(e.data_dir, f"{RUC}-{rc}.{ext}"), "w").write("".join(lineas))
    bd("INSERT INTO DOCUMENTO VALUES (?,?,?,?,'','','','T')", (RUC, "RC", rc, "03"))
    registro.guardar(RUC, rc, str(f), list(numeros), enviado_en=1)
    if codigo is not None:
        cdr(rc, codigo)


enviados, como = [], ["08"]
def _enviar(url, ruc, tipo, numero, bd_path=None, **_):
    enviados.append(numero)
    bd("INSERT INTO DOCUMENTO VALUES (?,?,?,?,'','','','T')", (RUC, "RC", numero, como[0]))
    if como[0] == "duda":
        ex = sfs.SfsDocumento("sin respuesta"); ex.envio_intentado = True
        raise ex
    return {"ind_situ": como[0], "des_obse": "x"}
sfs.generar_y_enviar = _enviar
leer = lambda rc, ext: [l.split("|") for l in open(os.path.join(e.data_dir, f"{RUC}-{rc}.{ext}")).read().splitlines()]

# Tres boletas; una ya consta en otro resumen aceptado. Más la anulación de una anterior.
resumen("RC-20260101-001", ["B001-1", "B001-2", "B001-3"], codigo=2325, anuladas=["B001-9"])
resumen("RC-20260101-002", ["B001-2"], codigo=0)
anulaciones._guardar(RUC, "B001-9", str(hoy - timedelta(days=1)), {}, "RC-20260101-000")
anulaciones.marcar_declaradas(RUC, ["B001-9"], "RC-20260101-001")

assert red.main([RUC, "RC-20260101-001"]) == 0 and not enviados, "sin --enviar solo muestra"
assert red.main([RUC, "RC-20260101-001", "--enviar"]) == 0
(nuevo,) = enviados
assert nuevo == f"RC-{hoy:%Y%m%d}-001"
viejo, rdi, trd = leer("RC-20260101-001", "RDI"), leer(nuevo, "RDI"), leer(nuevo, "TRD")
assert [c[3] for c in rdi] == ["B001-1", "B001-3", "B001-9"] and [c[22] for c in rdi] == ["1", "1", "3"]
assert all(c[1] == str(hoy) for c in rdi)
for c in rdi:   # todo lo demás, igual al original
    (v,) = [x for x in viejo if x[3] == c[3]]
    assert c[:1] + c[2:] == v[:1] + v[2:]
assert [t[0] for t in trd] == ["1", "2", "3"] and [t[4] for t in trd] == [c[7] for c in rdi], "cada tributo con su boleta"
assert registro.declaracion(e, "B001-1") == ("en_proceso", nuevo)
assert anulaciones.obtener(RUC, "B001-9")["numeracion_rc"] == nuevo

assert red.main([RUC, "RC-20260101-001", "--enviar"]) == 0 and len(enviados) == 1, "repetirlo no declara dos veces"
cdr(nuevo, 2325)        # si el nuevo también se rechaza, se puede volver a intentar
assert registro.declaracion(e, "B001-1")[0] == "rechazada"
assert red.main([RUC, "RC-20260101-001", "--enviar"]) == 0 and len(enviados) == 2
assert [c[3] for c in leer(enviados[-1], "RDI")] == ["B001-1", "B001-3"], "la anulación ya va en el anterior"

# No se toca lo aceptado, lo que no tiene CDR ni lo vencido.
resumen("RC-20260101-003", ["B001-4"])
resumen("RC-20260101-004", ["B001-5"], dias=8, codigo=200)
n = len(enviados)
assert red.main([RUC, "RC-20260101-002", "--enviar"]) == 1 and red.main([RUC, "RC-20260101-003", "--enviar"]) == 1
assert red.main([RUC, "RC-20260101-004", "--enviar"]) == 0 and len(enviados) == n

# Un envío que falla detiene los demás; uno dudoso queda registrado para no repetirlo.
resumen("RC-20260101-005", ["B001-6"], codigo=200); resumen("RC-20260101-006", ["B001-7"], codigo=200)
como[0] = "06"
assert red.main([RUC, "RC-20260101-005", "RC-20260101-006", "--enviar"]) == 1 and len(enviados) == n + 1
assert registro.declaracion(e, "B001-6")[0] == "rechazada"
como[0] = "duda"
assert red.main([RUC, "RC-20260101-005", "--enviar"]) == 1 and registro.declaracion(e, "B001-6")[0] == "en_proceso"
print("TODO OK")

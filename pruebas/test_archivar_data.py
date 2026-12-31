"""
deploy/archivar_data.py: solo mueve lo que tiene constancia de SUNAT, y se puede deshacer.
    python pruebas/test_archivar_data.py
"""
import io, os, sqlite3, sys, tarfile, tempfile, zipfile
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app.configuracion as configuracion
import app.registro_resumenes as registro
import deploy.archivar_data as archivar

RUC, HOY = "20612024821", date(2026, 12, 31)
base = tempfile.mkdtemp()
os.environ["FACTURADOR_API_REINTENTOS_BD"] = os.path.join(base, "reintentos.db")
e = configuracion.Empresa(ruc=RUC, nombre="PRUEBA", sfs_base_url="http://localhost:0", ruta_base=base)
configuracion.listar_empresas = lambda: [e]
for d in (e.data_dir, e.firma_dir, e.procesados_dir, e.frio_dir, os.path.dirname(e.bd_path)):
    os.makedirs(d)
with sqlite3.connect(e.bd_path) as c:
    c.execute("CREATE TABLE DOCUMENTO (NUM_RUC TEXT, TIP_DOCU TEXT, NUM_DOCU TEXT, IND_SITU TEXT, "
              "DES_OBSE TEXT, FEC_GENE TEXT, FEC_ENVI TEXT, NUM_TICKET TEXT)")


def zip_cdr(codigo, fecha="2026-12-31"):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("R.xml", f'<a xmlns:cbc="u"><cbc:ResponseDate>{fecha}</cbc:ResponseDate>'
                                f'<cbc:ResponseCode>{codigo}</cbc:ResponseCode></a>')
    return b.getvalue()


def doc(tipo, numero, situ, fecha="2026-12-10", cdr=None, frio=False, xml=True):
    nucleo = f"{RUC}-{tipo}-{numero.removeprefix('RC-')}"
    for ext in {"RC": ("RDI", "TRD"), "07": ("NOT", "DET")}.get(tipo, ("CAB", "DET")):
        texto = f"0101|{fecha}|10:00:00|-|0000|1|1|X|PEN|18|100|118|1|2|118|\n"
        open(os.path.join(e.data_dir, f"{nucleo}.{ext}"), "w").write(texto)
    if situ:
        with sqlite3.connect(e.bd_path) as c:
            c.execute("INSERT INTO DOCUMENTO VALUES (?,?,?,?,'','','','')", (RUC, tipo, numero, situ))
    if cdr is not None and not frio:
        open(os.path.join(e.rpta_dir, f"R{RUC}-{tipo}-{numero}.zip"), "wb").write(zip_cdr(cdr))
    if cdr is not None and frio:
        with tarfile.open(os.path.join(e.frio_dir, f"{RUC}-{tipo}-{numero}.tar.gz"), "w:gz") as t:
            info, datos = tarfile.TarInfo(f"R{RUC}-{tipo}-{numero}.zip"), zip_cdr(cdr)
            info.size = len(datos)
            t.addfile(info, io.BytesIO(datos))
    if tipo == "03" and xml:
        open(os.path.join(e.firma_dir, f"{nucleo}.xml"), "w").write(
            f'<I xmlns:ds="http://www.w3.org/2000/09/xmldsig#"><ds:DigestValue>H</ds:DigestValue><IssueDate>{fecha}'
            '</IssueDate><AccountingCustomerParty><Party><PartyIdentification><ID schemeID="1">1</ID></PartyIdentification>'
            '</Party></AccountingCustomerParty><TaxTotal><TaxAmount>18</TaxAmount></TaxTotal>'
            '<LegalMonetaryTotal><PayableAmount>118</PayableAmount></LegalMonetaryTotal></I>')


# Se mueven
doc("01", "F001-1", "03", cdr=0)
doc("01", "F001-2", "04", cdr=4252)
doc("07", "FC01-1", "11", cdr=0)
doc("RC", "RC-20261210-001", "03", cdr=0)
doc("RC", "RC-20261210-002", "03", cdr=0, frio=True)       # su CDR está en archivo_frio
doc("03", "B001-1", "05")                                   # declarada en el 001
doc("03", "B001-2", "05")                                   # declarada en el 002
# Se quedan
doc("01", "F001-3", "03")                                   # sin CDR
doc("01", "F001-4", "03", cdr=2282)                         # el CDR es un rechazo
doc("01", "F001-5", "06", cdr=0)                            # sigue abierta
doc("01", "F001-6", "03", cdr=0, fecha="2026-12-24")        # 7 días justos
doc("01", "F001-7", "03", cdr=0, fecha="2026-11-27")        # lo anterior al 28/11 no se toca
doc("07", "FC01-2", "03")                                   # su CDR es de otra nota, de años antes
open(os.path.join(e.rpta_dir, f"R{RUC}-07-FC01-2.zip"), "wb").write(zip_cdr(0, "2025-01-20"))
doc("RC", "RC-20261210-003", "03", cdr=2282)                # rechazado aunque diga '03'
doc("RC", "RC-20261210-004", "03", cdr=0)                   # sin registro: su .RDI es la única constancia
doc("RC", "RC-20261210-005", "03")                          # sin CDR
doc("03", "B001-3", "02")                                   # espera su resumen
doc("03", "B001-4", "05")                                   # solo en el rechazado
doc("03", "B001-5", "05")                                   # en ninguno
doc("03", "B001-6", "02")                                   # declarada, pero la bandeja la tiene por enviar
doc("03", "B001-7", "05")                                   # en uno sin CDR
doc("03", "B001-8", "06", xml=False)                        # perdió su XML: DATA es lo único que queda
open(os.path.join(e.data_dir, "ajeno.txt"), "w").close()
registro.guardar(RUC, "RC-20261210-001", None, ["B001-1", "B001-6", "B001-8"])
registro.guardar(RUC, "RC-20261210-002", None, ["B001-2"])
registro.guardar(RUC, "RC-20261210-003", None, ["B001-4"])
registro.guardar(RUC, "RC-20261210-005", None, ["B001-7"])

ESPERADO = {("01", "F001-1"), ("01", "F001-2"), ("07", "FC01-1"), ("RC", "RC-20261210-001"),
            ("RC", "RC-20261210-002"), ("03", "B001-1"), ("03", "B001-2")}
assert set(archivar.elegibles(e, HOY)) == ESPERADO, set(archivar.elegibles(e, HOY)) ^ ESPERADO

# Con las opciones: facturas de hace más de un día y boletas vencidas en error, declaradas o no.
doc("01", "F001-8", "03", cdr=0, fecha="2026-12-29")
doc("01", "F001-9", "03", cdr=0, fecha="2026-12-30")        # un día justo
doc("03", "B001-10", "06", xml=False)                       # vencida, en ningún resumen
doc("03", "B001-11", "06", fecha="2026-12-26", xml=False)   # en plazo: todavía puede salir
doc("03", "B001-12", "06", xml=False)                       # su resumen sigue en curso
doc("RC", "RC-20261210-006", "08")
registro.guardar(RUC, "RC-20261210-006", None, ["B001-12"])
assert set(archivar.elegibles(e, HOY)) == ESPERADO, "sin opciones no cambia"
assert set(archivar.elegibles(e, HOY, 1, True)) == ESPERADO | {
    ("01", "F001-6"), ("01", "F001-8"), ("03", "B001-8"), ("03", "B001-10")}

# Un resumen rechazado cuyo CDR ya pasó a archivo_frio sigue contando como rechazado.
doc("RC", "RC-20261209-001", "03", fecha="2026-12-09", cdr=2282, frio=True)
registro.guardar(RUC, "RC-20261209-001", None, ["B001-9"])
assert registro.declaracion(e, "B001-9") == ("rechazada", "RC-20261209-001")

# Contar no mueve; mover y deshacer dejan DATA igual, y la bandeja no cambia.
real = archivar.elegibles
archivar.elegibles = lambda emp, hoy, *op: real(emp, HOY, *op)
contenido = lambda: {n: open(os.path.join(e.data_dir, n)).read() for n in os.listdir(e.data_dir)}
bandeja = lambda: sqlite3.connect(e.bd_path).execute("SELECT * FROM DOCUMENTO").fetchall()
antes, filas = contenido(), bandeja()
archivar.main([])
assert contenido() == antes and not os.path.exists(os.path.join(base, "archivo_data"))
archivar.main(["--mover"])
(corrida,) = os.listdir(os.path.join(base, "archivo_data"))
assert len(antes) - len(contenido()) == 14 and bandeja() == filas
assert real(e, HOY) == {}
assert registro.declaracion(e, "B001-1") == ("aceptada", "RC-20261210-001"), "moverla no cambia lo que se responde"

# Al deshacer no se pisa un archivo que haya vuelto a aparecer.
nuevo = os.path.join(e.data_dir, f"{RUC}-01-F001-1.CAB")
open(nuevo, "w").write("nuevo")
archivar.main(["--deshacer", corrida])
assert open(nuevo).read() == "nuevo"
os.replace(os.path.join(base, "archivo_data", corrida, os.path.basename(nuevo)), nuevo)
assert contenido() == antes and bandeja() == filas
print("TODO OK")

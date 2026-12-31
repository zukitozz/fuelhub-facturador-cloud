"""
Que un comprobante trabado no detenga los envíos (paquete 1 del spec del 30/12/2026): fallas de
SFS, espera única, plazos, boletas ya declaradas, resúmenes y alertas.

SFS y SUNAT son dobles a nivel de red (urlopen), así que se ejercita el código real de
sfs_cliente y consulta_integrada. Los números entre corchetes son los casos de aceptación del
spec v2; los [R1]..[R6], los agregados en su revisión.
    python pruebas/test_cola_trabada.py
"""
import io, json, logging, os, sqlite3, sys, tempfile, threading, time, types, urllib.error, urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient

import app.alertas as alertas
import app.anulaciones as anulaciones
import app.ciclo as ciclo_mod
import app.configuracion as configuracion
import app.consulta_integrada as ci
import app.main as main_mod
import app.rechazos as rechazos
import app.registro_resumenes as registro
import app.reintentos as reintentos
import app.resumen_automatico as auto
import app.resumenes as resumenes
import app.sfs_cliente as sfs
import app.tiempo as tiempo
import app.verificaciones as verif

logging.disable(logging.CRITICAL)
RUC, RUC2 = "20612024821", "20612016527"
LIMA = timezone(timedelta(hours=-5))
base = tempfile.mkdtemp()
os.environ["FACTURADOR_API_RECHAZOS_LOG"] = os.path.join(base, "rechazos.jsonl")
os.environ["FACTURADOR_API_REINTENTOS_BD"] = os.path.join(base, "reintentos.db")
os.environ.pop("FACTURADOR_API_ALERTAS_URL", None)


def _empresa(ruc, puerto, **mas):
    raiz = os.path.join(base, ruc)
    e = configuracion.Empresa(ruc=ruc, nombre="PRUEBA", sfs_base_url=f"http://localhost:{puerto}",
                              ruta_base=raiz, **mas)
    for d in (e.data_dir, e.firma_dir, e.procesados_dir, os.path.dirname(e.bd_path)):
        os.makedirs(d, exist_ok=True)
    with sqlite3.connect(e.bd_path) as c:
        c.execute("CREATE TABLE DOCUMENTO (NUM_RUC TEXT, TIP_DOCU TEXT, NUM_DOCU TEXT, NOM_ARCH TEXT, "
                  "IND_SITU TEXT, DES_OBSE TEXT, FEC_GENE TEXT, FEC_ENVI TEXT, NUM_TICKET TEXT)")
        c.execute("CREATE TABLE ERROR (COD_CATAERRO TEXT, NOM_CATAERRO TEXT, IND_ESTADO TEXT)")
    return e


E1 = _empresa(RUC, 9001, sol_client_id="propia", sol_client_secret="secreto-propio")
E2 = _empresa(RUC2, 9002)
EMPRESAS = {RUC: E1, RUC2: E2}
configuracion.obtener_empresa = lambda ruc: EMPRESAS.get(ruc)
configuracion.listar_empresas = lambda: list(EMPRESAS.values())
configuracion._RUTA_EMPRESAS = os.path.join(base, "empresas.yaml")
with open(configuracion._RUTA_EMPRESAS, "w") as fh:
    fh.write("consulta_integrada: {ruc: '20111111111', client_id: comun, client_secret: s}\nempresas: {}\n")

# --- reloj ----------------------------------------------------------------------------------
reloj = [time.time()]
reintentos._ahora = verif._ahora = lambda: int(reloj[0])
sfs._ESPERA_XML_SEG = 0


def hoy():
    return datetime.fromtimestamp(reloj[0], LIMA).date()


class _Reloj(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime.fromtimestamp(reloj[0], tz)
resumenes.datetime = _Reloj


# --- dobles de red --------------------------------------------------------------------------
mundo = types.SimpleNamespace(sfs={}, docs={}, sunat={}, sunat_modo="ok", credenciales_malas=set())
llamadas = []           # ("sfs"|"sunat"|"token"|"alerta", dato)
alertas_recibidas = []


def bd(e, sql, p=()):
    with sqlite3.connect(e.bd_path, timeout=10) as c:
        return c.execute(sql, p).fetchall()


def fila(e, tipo, numero):
    r = bd(e, "SELECT IND_SITU, DES_OBSE FROM DOCUMENTO WHERE TIP_DOCU=? AND NUM_DOCU=?", (tipo, numero))
    return r[0] if r else None


def poner(e, tipo, numero, situ, obse="-", ticket=None):
    bd(e, "DELETE FROM DOCUMENTO WHERE TIP_DOCU=? AND NUM_DOCU=?", (tipo, numero))
    bd(e, "INSERT INTO DOCUMENTO VALUES (?,?,?,?,?,?,?,?,?)",
       (e.ruc, tipo, numero, "x", situ, obse, "x", None, ticket))


def firmar(e, tipo, numero, fecha=None, total=118.0):
    """Deja en FIRMA un XML como el del SFS."""
    with open(os.path.join(e.firma_dir, f"{e.ruc}-{tipo}-{numero}.xml"), "w", encoding="ISO-8859-1") as fh:
        fh.write(f'''<?xml version="1.0" encoding="ISO-8859-1"?>
<Invoice xmlns="urn:i" xmlns:cac="urn:a" xmlns:cbc="urn:b" xmlns:ds="http://www.w3.org/2000/09/xmldsig#">
<ds:DigestValue>HASH-{numero}</ds:DigestValue><cbc:IssueDate>{fecha or hoy()}</cbc:IssueDate>
<cac:AccountingCustomerParty><cac:Party><cac:PartyIdentification><cbc:ID schemeID="6">20123456789</cbc:ID>
</cac:PartyIdentification></cac:Party></cac:AccountingCustomerParty>
<cac:TaxTotal><cbc:TaxAmount>18.00</cbc:TaxAmount></cac:TaxTotal>
<cac:LegalMonetaryTotal><cbc:PayableAmount>{total:.2f}</cbc:PayableAmount></cac:LegalMonetaryTotal></Invoice>''')


def _http(codigo):
    return urllib.error.HTTPError("u", codigo, "x", {}, io.BytesIO(b""))


def _sfs(e, path, cuerpo):
    modo = mundo.sfs.get(e.ruc, "ok")
    if modo == "caido":
        raise urllib.error.URLError(ConnectionRefusedError("rechazada"))
    if modo == "mudo":
        raise TimeoutError("timed out")
    if modo == "corta":
        raise ConnectionResetError("cortada")
    if path == "ActualizarPantalla.htm":
        for nombre in os.listdir(e.data_dir):
            nucleo, ext = os.path.splitext(nombre)
            if ext in (".CAB", ".NOT", ".RDI"):
                _, tipo, numero = nucleo.split("-", 2)
                numero = f"RC-{numero}" if tipo == "RC" else numero
                if fila(e, tipo, numero) is None and mundo.docs.get(numero) != "no_registra":
                    poner(e, tipo, numero, "01")
        return {"validacion": "EXITO"}
    tipo, numero = cuerpo["tip_docu"], cuerpo["num_docu"]
    doc = mundo.docs.get(numero) or (mundo.docs.get("RC-*") if tipo == "RC" else None)
    if path == "GenerarComprobante.htm":
        if doc == "timeout":
            raise TimeoutError("timed out")
        if doc == "http500":
            raise _http(500)
        if (fila(e, tipo, numero) or ("",))[0] == "01":
            if doc == "no_firma":
                poner(e, tipo, numero, "06", "El XML fue generado, pero el Comprobante tiene más de 5 días")
            else:
                firmar(e, tipo, numero)
                poner(e, tipo, numero, "02")
    else:
        if doc == "timeout_envio":
            raise TimeoutError("timed out")
        if doc and doc.startswith("situ:"):
            _, situ, obse = doc.split(":", 2)
            poner(e, tipo, numero, situ, obse)
        else:
            poner(e, tipo, numero, "08" if tipo == "RC" else "11", "-", "T1" if tipo == "RC" else None)
    f = fila(e, tipo, numero)
    return {"listaBandejaFacturador": [{"num_ruc": e.ruc, "tip_docu": tipo, "num_docu": numero,
                                        "ind_situ": f[0], "des_obse": f[1]}] if f else []}


def _urlopen(req, timeout=None):
    url, datos = req.full_url, req.data.decode()
    if "localhost:900" in url:
        e = E1 if ":9001" in url else E2
        path, cuerpo = url.rsplit("/", 1)[1], json.loads(datos)
        llamadas.append(("sfs", (path, cuerpo.get("num_docu"))))
        r = _sfs(e, path, cuerpo)
    elif "alertas.prueba" in url:
        alertas_recibidas.append(json.loads(datos))
        raise OSError("destino caído")
    else:
        if mundo.sunat_modo == "sin_red":
            llamadas.append(("sunat", None))
            raise urllib.error.URLError("sin red")
        if "oauth2" in url:
            cid = url.split("/clientesextranet/")[1].split("/")[0]
            llamadas.append(("token", cid))
            if cid in mundo.credenciales_malas:
                raise _http(400)
            r = {"access_token": cid, "expires_in": 3600}
        else:
            c = json.loads(datos)
            numero = f"{c['numeroSerie']}-{int(c['numero']):06d}"
            llamadas.append(("sunat", (numero, c["fechaEmision"], c["monto"])))
            if mundo.sunat_modo == "http500":
                raise _http(500)
            esperado = mundo.sunat.get(numero, "0")   # estadoCp, o (estadoCp, fecha con que existe)
            if isinstance(esperado, tuple):
                esperado = esperado[0] if c["fechaEmision"] == esperado[1] else "0"
            r = {"data": {"estadoCp": esperado}, "message": "Operation Success!"}
    return io.BytesIO(json.dumps(r).encode())


urllib.request.urlopen = _urlopen
client = TestClient(main_mod.app)


def reiniciar_dobles():
    mundo.sfs.clear(); mundo.docs.clear(); mundo.sunat.clear(); mundo.credenciales_malas.clear()
    mundo.sunat_modo = "ok"
    llamadas.clear(); sfs._dudosos.clear(); ci._tokens.clear(); alertas_recibidas.clear()
    alertas._ultimas.clear(); alertas._acumuladas.clear(); verif.nuevo_ciclo()


def cuantas(clase, contiene=None):
    return sum(1 for c, d in llamadas if c == clase and (contiene is None or contiene in (d or ())))


def envios(numero):
    return sum(1 for c, d in llamadas if c == "sfs" and d == ("enviarXML.htm", numero))


def post(numero, tipo="FACTURA", dias=0, total=118.0, ruc=RUC, receptor="20123456789", incluir="xml,cdr", dia=None, **mas):
    boleta = tipo == "BOLETA"
    return client.post(f"/empresas/{ruc}/comprobantes?incluir={incluir}", json={
        "numeracion_comprobante": numero, "tipo_comprobante": tipo,
        "fecha_emision": f"{dia or hoy() - timedelta(days=dias)}T10:00:00", "total": total,
        "receptor": {"tipo_documento": "0" if boleta else "6",
                     "numero_documento": "00000000" if boleta else receptor, "razon_social": "C"},
        "items": [{"descripcion": "X", "valor": 100, "valor_venta": 100, "igv_venta": 18, "precio": 118}], **mas})


def get(codigo, ruc=RUC):
    return client.get(f"/empresas/{ruc}/comprobantes/{codigo}")


def data(e, tipo, numero, dias=0, total=118.0):
    with open(os.path.join(e.data_dir, f"{e.ruc}-{tipo}-{numero}.CAB"), "w") as fh:
        fh.write(f"0101|{hoy() - timedelta(days=dias)}|10:00:00|-|0000|6|20123456789|C|PEN|18.00|100.00|"
                 f"{total:.2f}|0.00|0.00|0.00|{total:.2f}|2.1|2.0|\n")


def pasada(numeros, **kw):
    """Una pasada de la estación actual: corta a la tercera falla de servicio seguida."""
    salieron, seguidas = [], 0
    for n in numeros:
        r = post(n, **kw)
        seguidas = seguidas + 1 if r.status_code in (502, 503) else 0
        if r.status_code == 201 and r.json()["estado"] == "aceptado":
            salieron.append(n)
        if seguidas == 3:
            break
    return salieron


def es_error(r, codigo):
    c = r.json()
    assert r.status_code == 201 and c["estado"] == "error" and c["codigo_error"] == codigo, r.text
    assert c["reintentar_despues_seg"] is None or c["reintentar_despues_seg"] > 0, c
    return True


serie = iter(range(1, 1000))
def nums(n):
    return [f"F001-{next(serie):06d}" for _ in range(n)]


# ============================== Cola ==============================
reiniciar_dobles()
malas, buenas = nums(3), nums(40)
for n in malas:
    poner(E1, "01", n, "06", "Could not send Message")
mundo.sunat_modo = "http500"
assert pasada(malas + buenas) == buenas
assert all(envios(n) == 0 for n in malas), "nunca a ciegas"
r = post(malas[0]); es_error(r, "NO_VERIFICABLE")
print("[1] Tres no verificables al inicio: salen las 40 siguientes OK")

reiniciar_dobles()
malas, buenas = nums(3), nums(10)
mundo.docs.update({n: "no_registra" for n in malas})
assert pasada(malas + buenas) == buenas
es_error(post(malas[0]), "SFS_DOCUMENTO")
print("[2] Tres que el SFS no registra: los demás salen OK")

reiniciar_dobles()
malas = nums(3)
mundo.docs.update({n: "timeout" for n in malas})
rs = [post(n) for n in malas]
assert [r.status_code for r in rs] == [201, 201, 503], [r.text for r in rs]
assert rs[2].json()["codigo"] == "SERVICIO_NO_DISPONIBLE" and rs[2].headers["retry-after"] == "300"
es_error(post(malas[2]), "SFS_DOCUMENTO")   # ese también queda esperando
assert post(nums(1)[0]).json()["estado"] == "aceptado" and not sfs._dudosos, "un éxito reinicia la cuenta"
print("[3] Tercer timeout seguido de documentos distintos: 503 OK")

reiniciar_dobles()
n = nums(1)[0]
for modo in ("timeout", "http500"):
    mundo.docs[n] = modo
    for _ in range(5):
        es_error(post(n), "SFS_DOCUMENTO"); reloj[0] += 3 * 3600
print("[4] Un documento que siempre falla, con el SFS sano: SFS_DOCUMENTO OK")

reiniciar_dobles()
malas, buenas = nums(5), nums(10)
mundo.docs.update({n: "timeout" for n in malas})
pasada(malas + buenas)
assert pasada(malas + buenas) == buenas
print("[R6] Cinco timeouts al inicio: los demás salen a más tardar en la segunda pasada OK")

# ============================== Servicio caído ==============================
for modo in ("mudo", "corta", "caido"):
    reiniciar_dobles()
    mundo.sfs[RUC] = modo
    n = nums(1)[0]
    r = post(n)
    assert r.status_code == 503 and r.json()["codigo"] == "SERVICIO_NO_DISPONIBLE", (modo, r.text)
    assert client.post(f"/empresas/{RUC}/resumenes-diarios").status_code == 200, "sin pendientes no toca SFS"
    mundo.sfs.clear()
    assert post(n).json()["estado"] == "aceptado", "se recupera solo"
print("[5][6] SFS mudo, que corta o que rechaza: 503 y se recupera OK")

# Peor caso de tiempo: cada llamada agota su límite. El reloj lo mueve el doble.
reiniciar_dobles()
crono = [0.0]
tiempo.time = types.SimpleNamespace(monotonic=lambda: crono[0])
sfs.time = types.SimpleNamespace(sleep=lambda s: crono.__setitem__(0, crono[0] + 2))
real = urllib.request.urlopen
def lento(sfs_lento, sunat_lenta):
    def f(req, timeout=None):
        es_sfs = "localhost" in req.full_url
        if es_sfs and req.full_url.rsplit("/", 1)[1] in sfs_lento or not es_sfs and sunat_lenta:
            crono[0] += timeout
            raise TimeoutError("timed out")
        crono[0] += max(0, timeout - 0.01)     # contesta a último momento
        return real(req, timeout)
    return f
todo = ("ActualizarPantalla.htm", "GenerarComprobante.htm", "enviarXML.htm")
for lentos in ((), ("enviarXML.htm",), ("GenerarComprobante.htm",), todo):
    for sunat_lenta in (False, True):
        for previo in (None, "06"):
            n = nums(1)[0]
            if previo:
                poner(E1, "01", n, previo, "Read timed out")
            crono[0] = 0.0
            sfs._dudosos.clear()
            urllib.request.urlopen = lento(lentos, sunat_lenta)
            r = post(n)
            assert crono[0] <= 100, (lentos, sunat_lenta, previo, crono[0])
            assert r.status_code in (201, 503), r.text
urllib.request.urlopen, tiempo.time, sfs.time = real, time, time
print("[7] El POST nunca pasa de 100 s OK")

# ============================== Espera ==============================
reiniciar_dobles()
n = nums(1)[0]
poner(E1, "01", n, "06", "Could not send Message")
mundo.sunat_modo = "http500"
assert post(n).json()["reintentar_despues_seg"] == 900
llamadas.clear()
antes = sorted(os.listdir(E1.data_dir))
r = post(n); es_error(r, "NO_VERIFICABLE")
assert llamadas == [] and sorted(os.listdir(E1.data_dir)) == antes and 0 < r.json()["reintentar_despues_seg"] <= 900
print("[8] POST dentro de la espera: ni SUNAT, ni SFS, ni DATA OK")
esperas, dia = [], hoy()
for _ in range(5):
    reloj[0] += esperas[-1] if esperas else 900
    esperas.append(post(n, dia=dia).json()["reintentar_despues_seg"])
assert esperas == [1800, 3600, 7200, 7200, 7200], esperas

import importlib
verif2 = importlib.reload(verif)       # como tras reiniciar el proceso: solo queda el disco
verif._ahora = lambda: int(reloj[0])
assert verif.en_espera(E1, "01", n)["motivo"] == "NO_VERIFICABLE"
print("[10] La espera sobrevive a un reinicio; 15 min, 30 min, 1 h, 2 h como máximo OK")

for cambio in ({"total": 119.0}, {"receptor": "20999999991"}):
    llamadas.clear(); post(n, dia=dia, **cambio); assert cuantas("sunat") or cuantas("token"), cambio
llamadas.clear(); post(n, dia=dia, receptor="20999999991"); assert llamadas == []
import dataclasses
EMPRESAS[RUC] = dataclasses.replace(E1, sol_client_id="nueva")
post(n, dia=dia, receptor="20999999991"); assert ("token", "nueva") in llamadas
EMPRESAS[RUC] = E1
guardado = open(os.environ["FACTURADOR_API_REINTENTOS_BD"], "rb").read()
assert b"secreto-propio" not in guardado and b"20999999991" not in guardado
print("[11] Cambiar total, receptor o credencial anula la espera OK")

reiniciar_dobles()
n = nums(1)[0]
data(E1, "01", n, dias=9); poner(E1, "01", n, "06", "Could not send Message")
mundo.sunat_modo = "sin_red"
bd(E1, "DELETE FROM DOCUMENTO WHERE NUM_DOCU<>?", (n,))
for _ in range(10):
    ciclo_mod.ciclo(); reloj[0] += 60
assert cuantas("sunat") == 1, llamadas
assert reintentos._seleccionar("SELECT intentos FROM reintentos WHERE numero=?", (n,))[0]["intentos"] == 0
print("[9] Vencida no verificable: 10 ciclos, una consulta, sin gastar intentos OK")

reiniciar_dobles()
reloj[0] += 86400      # el resumen de hoy ya corrió en el caso anterior
bd(E1, "DELETE FROM DOCUMENTO"); bd(E2, "DELETE FROM DOCUMENTO")
for e in (E1, E2):
    for n in nums(5):
        data(e, "01", n, dias=9); poner(e, "01", n, "06", "Could not send Message")
data(E2, "03", "B001-000001", dias=1); poner(E2, "03", "B001-000001", "02")
mundo.sunat_modo = "sin_red"
hora = auto.HORA_TEXTO; auto.HORA_TEXTO = "00:00"
ciclo_mod.ciclo()
assert cuantas("sunat") == 3, cuantas("sunat")
assert fila(E2, "03", "B001-000001") is None and len(registro.listar(RUC2)) == 1
ciclo_mod.ciclo()
assert cuantas("sunat") == 6, "el siguiente ciclo sigue con los demás"
bd(E1, "DELETE FROM DOCUMENTO"); bd(E2, "DELETE FROM DOCUMENTO")
print("[12] SUNAT sin red: corta a la tercera consulta y el resumen sale igual OK")

# ============================== Sin duplicados ==============================
reiniciar_dobles()
n = nums(1)[0]
rs = []
hilos = [threading.Thread(target=lambda: rs.append(post(n))) for _ in range(2)]
[h.start() for h in hilos]; [h.join() for h in hilos]
assert [r.json()["estado"] for r in rs] == ["aceptado"] * 2 and envios(n) == 1
main_mod._ESPERA_BLOQUEO_SEG = 0.05
with reintentos.bloqueo(RUC, f"01-{n}"), reintentos.bloqueo(RUC, "03-B001-000009"):
    es_error(post(n), "EN_PROCESO")
    assert post("B001-000009", "BOLETA", anulada=True).status_code == 409
print("[13] Dos POST simultáneos: un solo envío; bloqueo ocupado -> EN_PROCESO OK")

reiniciar_dobles()
n = nums(1)[0]
mundo.docs[n] = "timeout_envio"
es_error(post(n), "SFS_DOCUMENTO")
assert fila(E1, "01", n)[0] == "02" and verif.envio_iniciado(RUC, "01", n)
mundo.docs.clear(); mundo.sunat[n] = "1"; reloj[0] += 1000; llamadas.clear()
r = post(n)
assert r.json()["estado"] == "aceptado" and r.json()["hash"] == f"HASH-{n}" and envios(n) == 0, r.text
print("[14] En '02' con intento previo que SUNAT ya tiene: sin reenvío OK")

reiniciar_dobles()
n = nums(1)[0]
poner(E1, "01", n, "02"); verif.iniciar_envio(RUC, "01", n)
r = post(n); es_error(r, "NO_VERIFICABLE")
assert envios(n) == 0 and r.json()["reintentar_despues_seg"] <= 120
reloj[0] += 121
assert post(n).json()["estado"] == "aceptado" and envios(n) == 1
n = nums(1)[0]
poner(E1, "01", n, "02"); llamadas.clear()
assert post(n).json()["estado"] == "aceptado" and cuantas("sunat") == 0, "sin intento previo no se consulta"
print("[15] 'No existe' a menos de 2 minutos: se espera OK")

reiniciar_dobles()
n = nums(1)[0]
poner(E1, "01", n, "06", "Read timed out"); firmar(E1, "01", n, fecha=hoy(), total=118.0)
mundo.sunat[n] = ("1", f"{hoy() - timedelta(days=1):%d/%m/%Y}")
r = post(n, total=200.0)
assert r.json()["estado"] == "aceptado" and envios(n) == 0
assert [d[2] for c, d in llamadas if c == "sunat"] == ["118.00"] * 2, "se consulta con el total declarado"
print("[16] SUNAT la tiene con la fecha del día anterior: sin reenvío OK")

reiniciar_dobles()
n = nums(1)[0]
poner(E1, "01", n, "06", "Read timed out"); mundo.sunat[n] = "2"
for _ in range(3):
    r = post(n); assert r.json()["estado"] == "enviado" and "de baja" in r.json()["des_obse"]
assert get(f"01-{n}").json()["estado"] == "enviado" and cuantas("sunat") == 1
print("[17] De baja en SUNAT: enviado con el motivo, una sola consulta OK")

reiniciar_dobles()
n, sin_xml = nums(2)
for x in (n, sin_xml):
    poner(E1, "01", x, "06", "Read timed out"); mundo.sunat[x] = "1"
firmar(E1, "01", n)
for _ in range(5):
    p, g = post(n).json(), get(f"01-{n}").json()
    assert p["estado"] == g["estado"] == "aceptado" and p["hash"] == g["hash"] == f"HASH-{n}"
    assert p["qr"] == g["qr"] and p["qr"].startswith(f"{RUC}|01|F001|") and p["xml"] == g["xml"] and p["xml"]
    assert "CDR pendiente" in p["des_obse"]
assert cuantas("sunat") == 1
assert post(sin_xml).json()["estado"] == get(f"01-{sin_xml}").json()["estado"] == "enviado"
print("[R5] En error que SUNAT ya tiene: una consulta, POST y GET coinciden OK")

# ============================== Plazos ==============================
reiniciar_dobles()
for previo in (None, "02", "06", "10", "05"):
    en_plazo, vencida = nums(2)
    for n in (en_plazo, vencida):
        if previo:
            poner(E1, "01", n, previo, "2800 - dato invalido")
    assert post(en_plazo, dias=3).json()["estado"] == "aceptado", previo
    for _ in range(2):
        r = post(vencida, dias=4)
        assert r.json()["estado"] == "anulado" and "venció el plazo" in r.json()["des_obse"], (previo, r.text)
    assert envios(vencida) == 0
    assert not previo or fila(E1, "01", vencida)[0] == "05" and "2800" in r.json()["des_obse"]
    assert cuantas("sunat", vencida) == 2, "dos fechas, una sola vez"
n = nums(1)[0]; mundo.sunat[n] = "1"
assert post(n, dias=4).json()["estado"] == "enviado"
n = nums(1)[0]; mundo.sunat_modo = "http500"
es_error(post(n, dias=4), "NO_VERIFICABLE"); assert envios(n) == 0
print("[18] Factura de 3 días sale; de 4, anulada sin envío OK")

fecha = datetime(2027, 1, 10, 10, 0)
ahora = reintentos._ahora
for hora_lima, vence in ((datetime(2027, 1, 13, 23, 59, tzinfo=LIMA), 0), (datetime(2027, 1, 14, 0, 1, tzinfo=LIMA), 4)):
    reintentos._ahora = lambda: int(hora_lima.timestamp())
    assert reintentos.dias_vencido("01", fecha) == vence
reintentos._ahora = ahora
print("[19] El día cambia a medianoche de Lima OK")

reiniciar_dobles()
bd(E2, "DELETE FROM DOCUMENTO")
for d in (4, 7, 8):
    data(E2, "03", f"B002-{d:06d}", dias=d); poner(E2, "03", f"B002-{d:06d}", "02")
enviados, anuladas, fallo = auto._correr(E2, hoy())
assert sorted(sum((r["boletas"] for r in enviados), [])) == ["B002-000004", "B002-000007"] and fallo is None
assert anuladas == ["B002-000008"] and fila(E2, "03", "B002-000008")[0] == "05"
assert anulaciones.PLAZO_DIAS == 3
print("[20] Boletas de 4 a 7 días entran al resumen; de 8, se anulan OK")

# ============================== Boletas ==============================
def rc(numero, situ, boletas, e=E1, ticket=None, cuando=None, cdr=None):
    if situ:
        poner(e, "RC", numero, situ, "-", ticket)
    registro.guardar(e.ruc, numero, str(hoy()), boletas, enviado_en=cuando)
    if cdr:
        import zipfile
        with zipfile.ZipFile(os.path.join(e.rpta_dir, f"R{e.ruc}-RC-{numero}.zip"), "w") as z:
            z.writestr("R.xml", f'<ar:A xmlns:ar="a" xmlns:cbc="b"><cbc:ResponseCode>{cdr}</cbc:ResponseCode></ar:A>')

reiniciar_dobles()
for i, orden in enumerate(((1, 2), (2, 1))):
    b = f"B003-00000{i}"
    firmar(E1, "03", b); poner(E1, "03", b, "06", "más de 5 días")
    rc(f"RC-20260101-1{i}0", "10", [b], cuando=orden[0]); rc(f"RC-20260101-1{i}1", "03", [b], cuando=orden[1])
    r = post(b, "BOLETA", dias=20).json(); g = get(f"03-{b}").json()
    assert r["estado"] == g["estado"] == "aceptado" and f"1{i}1" in r["des_obse"], (r, g)
    assert r["hash"] == g["hash"] == f"HASH-{b}" and r["qr"] == g["qr"] and r["xml"] == g["xml"] and r["xml"]
assert llamadas == []
b = "B003-000005"      # un resumen cerrado en '03' por ticket, pero con CDR de rechazo
firmar(E1, "03", b); rc("RC-20260101-150", "03", [b], cdr="2335")
assert get(f"03-{b}").json()["estado"] == "rechazado" and registro.declaracion(E1, b)[0] == "rechazada"
assert post(b, "BOLETA", dias=1).json()["estado"] == "generado", "rechazada y en plazo: se firma de nuevo"
print("[21] En un resumen rechazado y otro aceptado: aceptado OK")

b = "B003-000006"; llamadas.clear()
data(E1, "03", b, dias=20); poner(E1, "03", b, "06", "El XML fue generado, pero el Comprobante tiene más de 5 días")
for _ in range(2):
    assert post(b, "BOLETA", dias=20).json()["estado"] == "anulado"
assert llamadas == [] and fila(E1, "03", b)[0] == "05"
print("[22] Boleta vencida en error y sin resumen: anulada, no se regenera OK")

for i, (situ, ticket) in enumerate((("08", "T"), (None, None), ("06", "T"))):
    b = f"B003-00001{i}"
    firmar(E1, "03", b); poner(E1, "03", b, "01"); rc(f"RC-20260101-2{i}0", situ, [b], ticket=ticket)
    assert post(b, "BOLETA").json()["estado"] == get(f"03-{b}").json()["estado"] == "enviado", situ
assert llamadas == []
print("[23] En un resumen en proceso: enviado, no se regenera OK")

b = "B003-000020"; llamadas.clear()
data(E1, "03", b); poner(E1, "03", b, "06", "x"); mundo.docs[b] = "no_firma"
r = post(b, "BOLETA", dias=6)
assert r.json()["estado"] == "error" and r.json()["reintentar_despues_seg"] == 900
n = len(llamadas); es_error(post(b, "BOLETA", dias=6), "SFS_DOCUMENTO"); assert len(llamadas) == n
print("     Boleta que el SFS no firma: se espacia (caso B003-267026) OK")

reiniciar_dobles()
bd(E2, "DELETE FROM DOCUMENTO")
b = "B004-000001"
assert post(b, "BOLETA", dias=1, ruc=RUC2).json()["estado"] == "generado"
enviados, _, _ = auto._correr(E2, hoy())
assert [r["boletas"] for r in enviados] == [[b]] and fila(E2, "03", b) is None
llamadas.clear()
p = post(b, "BOLETA", dias=1, ruc=RUC2).json()
assert p["estado"] == "enviado" and p["hash"] and llamadas == [] and fila(E2, "03", b) is None
data(E2, "03", b, dias=1); poner(E2, "03", b, "02")      # quedó firmada de nuevo antes de este cambio
assert auto._correr(E2, hoy())[0] == [] and fila(E2, "03", b) is None
print("[R1] Repetir una boleta ya declarada no la firma ni la declara otra vez OK")

bd(E2, "UPDATE DOCUMENTO SET IND_SITU='03' WHERE TIP_DOCU='RC'")
g = get(f"03-{b}", RUC2).json()
assert g["estado"] == "aceptado" and (g["hash"], g["qr"], g["xml"]) == (p["hash"], p["qr"], p["xml"]) and p["xml"]
os.remove(os.path.join(E2.firma_dir, f"{RUC2}-03-{b}.xml"))
es_error(post(b, "BOLETA", dias=1, ruc=RUC2), "DECLARADA_SIN_XML")
print("[R3][R4] El GET conserva hash, QR y XML; sin XML en el servidor, DECLARADA_SIN_XML OK")

for modo in ("situ:06:Could not send Message", "timeout"):
    reiniciar_dobles()
    bd(E2, "DELETE FROM DOCUMENTO")
    vieja, nueva = f"B005-{next(serie):06d}", f"B005-{next(serie):06d}"
    data(E2, "03", vieja, dias=3); poner(E2, "03", vieja, "02")
    data(E2, "03", nueva, dias=1); poner(E2, "03", nueva, "02")
    normal, dia_malo = _sfs, str(hoy() - timedelta(days=3))
    def _sfs(e, path, cuerpo, normal=normal):
        mundo.docs.pop("RC-*", None)
        numero = cuerpo.get("num_docu") or ""
        if numero.startswith("RC-") and dia_malo in open(os.path.join(e.data_dir, f"{e.ruc}-{numero}.RDI")).read():
            mundo.docs["RC-*"] = modo
        return normal(e, path, cuerpo)
    enviados, _, fallo = auto._correr(E2, hoy())
    _sfs = normal
    assert fila(E2, "03", vieja)[0] == "02" and fila(E2, "03", nueva) is None, modo
    assert fallo, "la corrida se repite por la fecha que falló"
    assert auto._correr(E2, hoy())[2] is None and fila(E2, "03", vieja) is None
print("[R2] El resumen de una fecha falla: las demás salen en la misma corrida OK")

reiniciar_dobles()
bd(E2, "DELETE FROM DOCUMENTO")
data(E2, "03", "B006-000001", dias=1); poner(E2, "03", "B006-000001", "02")
mundo.docs["RC-*"] = "timeout_envio"
assert client.post(f"/empresas/{RUC2}/resumenes-diarios").status_code == 409
mundo.docs.clear()
bd(E2, "UPDATE DOCUMENTO SET IND_SITU='08', NUM_TICKET='T' WHERE TIP_DOCU='RC'")   # sí había salido
assert "mensaje" in client.post(f"/empresas/{RUC2}/resumenes-diarios").json(), "no se declara dos veces"
data(E2, "03", "B006-000002", dias=1); poner(E2, "03", "B006-000002", "02"); mundo.sfs[RUC2] = "caido"
assert client.post(f"/empresas/{RUC2}/resumenes-diarios").status_code == 503
print("     Resumen sin respuesta que sí salió: no se repite; SFS caído, 503 OK")

reiniciar_dobles()
n, otra = nums(2)
mundo.docs[n] = "situ:06:Hubo un problema al invocar servicio SUNAT: Error al verificar estado del ticket"
esperas = []
for _ in range(240):          # cuatro horas de la estación repitiéndola cada minuto
    r = post(n).json()
    assert r["estado"] == "error" and r["reintentar_despues_seg"] > 0, r
    if envios(n) > len(esperas):
        esperas.append(r["reintentar_despues_seg"])
    reloj[0] += 60
assert esperas == [900, 1800, 3600, 7200, 7200], esperas
assert post(otra).json()["estado"] == "aceptado", "las demás no esperan"
mundo.docs.clear(); reloj[0] += 7200
assert post(n).json()["estado"] == "aceptado" and envios(n) == 6
print("     Error que se repite en una factura o nota: se espacia y luego sale OK")

# ============================== Alertas ==============================
reiniciar_dobles()
mundo.credenciales_malas.add("propia")
os.environ["FACTURADOR_API_ALERTAS_URL"] = "https://alertas.prueba/x?clave=1"
total = lambda: sum(e["codigo"] == "ALERTA-CREDENCIAL_RECHAZADA" for e in rechazos.listar(RUC, limite=10000))
antes = total()
for n in nums(3):
    poner(E1, "01", n, "06", "Read timed out")
    assert post(n).json()["estado"] == "aceptado", "con la compartida se pudo verificar"
time.sleep(0.2)
assert total() == antes + 1 and [a["tipo"] for a in alertas_recibidas] == ["CREDENCIAL_RECHAZADA"]
alertas._ultimas[("CREDENCIAL_RECHAZADA", RUC)] -= 3601
alertas.emitir("CREDENCIAL_RECHAZADA", RUC, "x"); time.sleep(0.2)
assert alertas_recibidas[-1]["cantidad"] >= 3 and "secreto" not in json.dumps(alertas_recibidas)
print("[24][25] Credencial rechazada: usa la compartida, una alerta por hora; su destino caído no afecta OK")
print("TODO OK")

"""
Mapeo RUC -> instancia de SFS de esa empresa. Un archivo YAML a propósito, no una
BD: son cinco filas hoy y unas pocas más el día que se sume una empresa — una BD
para esto sería más infraestructura que datos. Lo edita deploy/alta_empresa.sh.

IMPORTANTE: en producción, FACTURADOR_API_EMPRESAS_YAML apunta FUERA del repo
(ver README — "Dónde vive empresas.yaml en producción"). Es estado vivo del
servidor, no código: si viviera dentro del repo, el próximo `git reset --hard`
de un deploy borraría las empresas dadas de alta después del último commit.
Pasó de verdad dando de alta la segunda empresa — por eso la ruta por defecto de
acá abajo (la del repo) es solo para desarrollo local, nunca para el servidor.
"""
import os
import threading
from dataclasses import dataclass

import yaml

_RAIZ_PROYECTO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # app/ -> raíz del repo
_RUTA_EMPRESAS = os.getenv(
    "FACTURADOR_API_EMPRESAS_YAML",
    os.path.join(_RAIZ_PROYECTO, "empresas.example.yaml"),
)

# Se relee en cada request (ver obtener_empresa): dar de alta una empresa nueva no
# debe exigir reiniciar facturador-api, que para las demás empresas sigue atendiendo
# tráfico real. El lock es solo para no leer el archivo a medio escribir si el alta
# ocurre justo en ese instante.
_lock = threading.Lock()


@dataclass(frozen=True)
class Empresa:
    ruc: str
    nombre: str
    # http://localhost:PUERTO — cada empresa tiene su propia instancia de SFS,
    # nunca se comparte una entre dos RUCs (ver README de este paquete / memoria
    # de la migración: SFS es de un solo RUC por proceso).
    sfs_base_url: str
    # Carpeta raíz de ESA empresa: de acá cuelgan sunat_archivos/sfs/{DATA,RPTA,...}
    # y bd/BDFacturador.db, con la misma estructura que se armó a mano para la
    # primera instalación.
    ruta_base: str
    # Usuario/clave SOL secundario — en texto plano, a propósito (ver
    # app/ticket_resumen.py). Solo hace falta para resolver el ticket de un
    # resumen diario cuando SUNAT tarda en responder; el resto del servicio no
    # usa ni necesita estos campos. Vacíos si la empresa no los dio de alta
    # (ningún resumen suyo podrá resolverse por ticket, pero todo lo demás sigue
    # funcionando igual).
    sol_usuario: str = ""
    sol_clave: str = ""
    # Credenciales propias de la API REST de SUNAT (Consulta Integrada), opcionales:
    # si faltan se usan las globales de credenciales_consulta(). No son la clave SOL.
    sol_client_id: str = ""
    sol_client_secret: str = ""
    # Guías de remisión (app/guias.py): se firman acá con el .p12 de la empresa, no en SFS.
    # certificado_ruta por defecto es el que SFS ya tiene en CERT/. La clave en texto plano,
    # igual que sol_clave (SFS guarda la suya encriptada y no se puede reusar).
    certificado_ruta: str = ""
    certificado_clave: str = ""

    @property
    def certificado_p12(self) -> str:
        return self.certificado_ruta or os.path.join(self.ruta_base, "sunat_archivos", "sfs", "CERT", "certificado.p12")

    @property
    def vali_dir(self) -> str:
        """Carpeta donde vive constantes.properties — de ahí sale a qué ambiente
        de SUNAT envía SFS (RUTA_SERV_CDP), que es el mismo donde hay que
        consultar el ticket de un resumen (ver app/ticket_resumen.py)."""
        return os.path.join(self.ruta_base, "sunat_archivos", "sfs", "VALI")

    @property
    def data_dir(self) -> str:
        return os.path.join(self.ruta_base, "sunat_archivos", "sfs", "DATA")

    @property
    def firma_dir(self) -> str:
        """Donde SFS deja el XML ya firmado de cada documento — de ahí sale el
        hash para el QR (ver app/qr.py)."""
        return os.path.join(self.ruta_base, "sunat_archivos", "sfs", "FIRMA")

    @property
    def rpta_dir(self) -> str:
        return os.path.join(self.ruta_base, "sunat_archivos", "sfs", "RPTA")

    @property
    def procesados_dir(self) -> str:
        return os.path.join(self.rpta_dir, "procesados")

    @property
    def frio_dir(self) -> str:
        """Donde deploy/mantenimiento_diario.py empaqueta el CDR pasados unos días,
        antes de borrarlo en serio."""
        return os.path.join(self.ruta_base, "archivo_frio")

    @property
    def bd_path(self) -> str:
        return os.path.join(self.ruta_base, "bd", "BDFacturador.db")


def _cargar() -> dict:
    if not os.path.exists(_RUTA_EMPRESAS):
        return {}
    with _lock:
        with open(_RUTA_EMPRESAS, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    empresas = {}
    for ruc, cfg in (data.get("empresas") or {}).items():
        empresas[str(ruc)] = Empresa(
            ruc=str(ruc),
            nombre=cfg.get("nombre", ""),
            sfs_base_url=f"http://localhost:{cfg['puerto_sfs']}",
            ruta_base=cfg["ruta_base"],
            sol_usuario=cfg.get("sol_usuario", ""),
            sol_clave=cfg.get("sol_clave", ""),
            sol_client_id=cfg.get("sol_client_id", ""),
            sol_client_secret=cfg.get("sol_client_secret", ""),
            certificado_ruta=cfg.get("certificado_ruta", ""),
            certificado_clave=str(cfg.get("certificado_clave", "")),
        )
    return empresas


@dataclass(frozen=True)
class CredencialesConsulta:
    """Credenciales de la API REST de Consulta Integrada. ruc es el de QUIEN consulta
    (va en la URL); el emisor del comprobante consultado puede ser otro RUC."""
    ruc: str
    client_id: str
    client_secret: str


def credenciales_consulta(empresa: Empresa) -> CredencialesConsulta | None:
    """Las propias de la empresa si las tiene; si no, las globales del bloque
    'consulta_integrada' de empresas.yaml (una sola credencial sirve para consultar
    comprobantes de cualquier emisor). None si no hay ninguna."""
    candidatas = credenciales_consulta_candidatas(empresa)
    return candidatas[0] if candidatas else None


def credenciales_consulta_candidatas(empresa: Empresa) -> list[CredencialesConsulta]:
    """Todas las credenciales con las que se puede consultar, en orden de preferencia:
    primero las propias de la empresa y después las globales. Si SUNAT rechaza las
    propias (se vio con Pachacútec: HTTP 400 en cada consulta, dic 2026) el caller
    prueba con las globales en vez de quedarse sin poder verificar nada."""
    candidatas = []
    if empresa.sol_client_id and empresa.sol_client_secret:
        candidatas.append(CredencialesConsulta(empresa.ruc, empresa.sol_client_id, empresa.sol_client_secret))
    glob = _credenciales_consulta_globales()
    if glob is not None and all(glob.client_id != c.client_id for c in candidatas):
        candidatas.append(glob)
    return candidatas


def _credenciales_consulta_globales() -> CredencialesConsulta | None:
    with _lock:
        if not os.path.exists(_RUTA_EMPRESAS):
            return None
        with open(_RUTA_EMPRESAS, "r", encoding="utf-8") as fh:
            glob = (yaml.safe_load(fh) or {}).get("consulta_integrada") or {}
    ruc, cid, sec = (str(glob.get(k) or "") for k in ("ruc", "client_id", "client_secret"))
    return CredencialesConsulta(ruc, cid, sec) if ruc and cid and sec else None


def obtener_empresa(ruc: str) -> Empresa | None:
    """None si el RUC no está dado de alta — el caller responde 404, nunca adivina."""
    return _cargar().get(str(ruc))


def listar_empresas() -> list[Empresa]:
    return list(_cargar().values())

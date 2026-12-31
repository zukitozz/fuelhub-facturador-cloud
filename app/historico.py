"""
Histórico de DOCUMENTO: saca de la bandeja de SFS las facturas y notas aceptadas hace
tiempo, y las guarda en una base aparte (BDHistorico.db, al lado de BDFacturador.db).

Por qué: las boletas salen solas de DOCUMENTO al entrar a un resumen (app/resumenes.py),
pero facturas, notas y RC se quedaban para siempre. Cada GenerarComprobante/enviarXML hace
que SFS relea y devuelva la bandeja entera, así que su costo crece con el tamaño de la
tabla; con bandejas de miles de filas la lista que devuelve llega incompleta (caso
B003-248733 de Pachacútec, 2026-11-28). Un comprobante aceptado y con su respuesta
atendida casi no se vuelve a consultar, así que no tiene por qué seguir ahí.

Qué se mueve, y qué no:
  - Solo facturas y notas (01/07/08) aceptadas por SUNAT (03/04/11/12), con más de
    `dias` desde su envío (FEC_ENVI, o FEC_GENE si no hay).
  - Nunca un documento en error, rechazado, anulado ('05', que reenvio.py puede reenviar)
    ni pendiente, ni un RC (son pocos y los usa ticket_resumen/registro_resumenes), ni
    una fila cuya fecha no se pueda leer: ante la duda, se queda.
  - La copia y el borrado van en la misma transacción y con la condición de estado en
    ambos: si SFS cambió la fila entretanto, no se toca.

Siguen consultables: consultas.consultar_estado mira el histórico cuando la fila ya no
está en DOCUMENTO (GET /comprobantes, y reenvio.preparar, que así no reenvía a SUNAT un
comprobante archivado que el emisor vuelva a mandar). El XML firmado sigue en FIRMA/.
"""
import glob
import logging
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

ARCHIVO = "BDHistorico.db"
TIPOS = ("01", "07", "08")
ESTADOS_ACEPTADOS = ("03", "04", "11", "12")
DIAS_POR_DEFECTO = 30
INDICE = "IDX_DOCUMENTO_RUC_SITU_TIPO"
INDICE_ARCHIVO = "IDX_DOCUMENTO_NOM_ARCH"
_LOTE = 500  # filas por transacción: la base de SFS queda bloqueada solo un instante cada vez
_TIMEOUT_SEG = 30

# Formatos en que SFS guarda FEC_ENVI/FEC_GENE. Una fecha que no calce con ninguno deja
# la fila en DOCUMENTO (nunca se archiva a ciegas).
_FORMATOS = ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y",
             "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d")


def ruta(bd_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(bd_path)), ARCHIVO)


def asegurar_indice(bd_path: str) -> bool:
    """Índice (NUM_RUC, IND_SITU, TIP_DOCU) en DOCUMENTO: las búsquedas por estado (boletas
    pendientes de resumen, fallidos para el reintento, cerrados para el mantenimiento)
    dejan de recorrer todas las filas de la empresa. La consulta por número ya usa la
    llave primaria.
    Y otro en NOM_ARCH: en cada ActualizarPantalla SFS busca así cada archivo de DATA, y sin
    índice lee la tabla entera por archivo (Pachacútec, 31/12/2026: 9 mil filas por 5.500
    archivos en cada comprobante, hasta agotar la CPU). Idempotente."""
    if not os.path.exists(bd_path):
        return False
    with closing(sqlite3.connect(bd_path, timeout=_TIMEOUT_SEG)) as conexion:
        with conexion:
            conexion.execute(
                f"CREATE INDEX IF NOT EXISTS {INDICE} ON DOCUMENTO (NUM_RUC, IND_SITU, TIP_DOCU)")
            conexion.execute(f"CREATE INDEX IF NOT EXISTS {INDICE_ARCHIVO} ON DOCUMENTO (NOM_ARCH)")
    return True


def _fecha(valor) -> datetime | None:
    if valor is None:
        return None
    texto = str(valor).strip()
    if not texto:
        return None
    if texto.isdigit():  # epoch en ms (Java) o en s
        n = int(texto)
        try:
            return datetime.fromtimestamp(n / 1000 if n > 10**11 else n)
        except (OverflowError, OSError, ValueError):
            return None
    texto = texto.split(".")[0]  # "2026-11-28 10:00:00.0" -> sin fracción
    for formato in _FORMATOS:
        try:
            return datetime.strptime(texto, formato)
        except ValueError:
            continue
    return None


def _columnas(conexion, esquema: str) -> list[str]:
    return [f[1] for f in conexion.execute(f"PRAGMA {esquema}.table_info(DOCUMENTO)")]


def _preparar_tabla(conexion, columnas: list[str]) -> None:
    definicion = ", ".join(f'"{c}"' for c in columnas)
    conexion.execute(
        f"CREATE TABLE IF NOT EXISTS hist.DOCUMENTO ({definicion}, ARCHIVADO_EN TEXT, "
        "PRIMARY KEY (NUM_RUC, TIP_DOCU, NUM_DOCU))")
    existentes = set(_columnas(conexion, "hist"))
    for c in columnas:  # si una versión nueva de SFS agrega columnas
        if c not in existentes:
            conexion.execute(f'ALTER TABLE hist.DOCUMENTO ADD COLUMN "{c}"')


def archivar_aceptados(bd_path: str, ruc: str, dias: int = DIAS_POR_DEFECTO,
                       ahora: datetime | None = None, simular: bool = False,
                       listo=None) -> dict:
    """
    Mueve al histórico las facturas/notas aceptadas con más de `dias` días. Con
    simular=True solo cuenta. `listo(tipo, numero) -> bool`, si se pasa, deja en DOCUMENTO
    las que todavía no cumplen otra condición (el mantenimiento exige que sus archivos ya
    hayan pasado a frío: sin fila, nunca volvería a mirarlos).
    Devuelve {"archivados", "candidatos", "sin_fecha"}.
    """
    resultado = {"archivados": 0, "candidatos": 0, "sin_fecha": 0}
    if not os.path.exists(bd_path):
        return resultado
    limite = (ahora or datetime.now()) - timedelta(days=dias)
    marcas_tipo = ",".join("?" * len(TIPOS))
    marcas_estado = ",".join("?" * len(ESTADOS_ACEPTADOS))
    with closing(sqlite3.connect(bd_path, timeout=_TIMEOUT_SEG)) as conexion:
        filas = conexion.execute(
            f"SELECT TIP_DOCU, NUM_DOCU, FEC_ENVI, FEC_GENE FROM DOCUMENTO WHERE NUM_RUC=? "
            f"AND IND_SITU IN ({marcas_estado}) AND TIP_DOCU IN ({marcas_tipo})",
            (ruc, *ESTADOS_ACEPTADOS, *TIPOS),
        ).fetchall()
        candidatos = []
        for tipo, numero, fec_envi, fec_gene in filas:
            fecha = _fecha(fec_envi) or _fecha(fec_gene)
            if fecha is None:
                resultado["sin_fecha"] += 1
            elif fecha < limite and (listo is None or listo(tipo, numero)):
                candidatos.append((tipo, numero))
        resultado["candidatos"] = len(candidatos)
        if simular or not candidatos:
            return resultado

        conexion.execute("ATTACH DATABASE ? AS hist", (ruta(bd_path),))
        columnas = _columnas(conexion, "main")
        with conexion:
            _preparar_tabla(conexion, columnas)
        lista = ", ".join(f'"{c}"' for c in columnas)
        condicion = f"NUM_RUC=? AND TIP_DOCU=? AND NUM_DOCU=? AND IND_SITU IN ({marcas_estado})"
        marca = datetime.now().isoformat(timespec="seconds")
        for i in range(0, len(candidatos), _LOTE):
            with conexion:  # copia + borrado del lote, todo o nada
                for tipo, numero in candidatos[i:i + _LOTE]:
                    clave = (ruc, tipo, numero, *ESTADOS_ACEPTADOS)
                    copiada = conexion.execute(
                        f"INSERT OR REPLACE INTO hist.DOCUMENTO ({lista}, ARCHIVADO_EN) "
                        f"SELECT {lista}, ? FROM main.DOCUMENTO WHERE {condicion}",
                        (marca, *clave),
                    ).rowcount
                    if copiada > 0:
                        conexion.execute(f"DELETE FROM main.DOCUMENTO WHERE {condicion}", clave)
                        resultado["archivados"] += 1
    return resultado


def consultar(bd_path: str, ruc: str, tipo: str, numero: str) -> dict | None:
    """Estado de un documento archivado, con la misma forma que consultas.consultar_estado
    más "archivado": True. None si no está (o no hay histórico)."""
    ruta_hist = ruta(bd_path)
    if not os.path.exists(ruta_hist):
        return None
    try:
        with closing(sqlite3.connect(ruta_hist, timeout=_TIMEOUT_SEG)) as conexion:
            fila = conexion.execute(
                "SELECT IND_SITU, DES_OBSE, FEC_GENE, FEC_ENVI FROM DOCUMENTO "
                "WHERE NUM_RUC=? AND TIP_DOCU=? AND NUM_DOCU=?",
                (ruc, tipo, numero),
            ).fetchone()
    except sqlite3.Error:
        return None
    if fila is None:
        return None
    ind_situ, des_obse, fec_gene, fec_envi = fila
    return {
        "ind_situ": ind_situ or "",
        "des_obse": des_obse or "",
        "fec_gene": fec_gene or None,
        "fec_envi": fec_envi or None,
        "archivado": True,
    }


def descartar_reenvio(data_dir: str, ruc: str, tipo: str, numero: str) -> int:
    """Borra de DATA los archivos que se acaban de escribir para un comprobante que ya
    está aceptado en el histórico: si se quedaran, SFS los registraría como nuevos en la
    próxima ActualizarPantalla. Devuelve cuántos borró."""
    borrados = 0
    for archivo in glob.glob(os.path.join(data_dir, f"{ruc}-{tipo}-{numero}.*")):
        try:
            os.remove(archivo)
            borrados += 1
        except OSError:
            logger.warning("No se pudo borrar %s", archivo)
    return borrados

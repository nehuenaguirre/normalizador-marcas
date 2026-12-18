import html
import re
import unicodedata
from typing import Optional

MARCAS_BASURA = {
    "", "-", "--", ".", "N/A", "NA", "N A", "S/M", "SM", "S M",
    "SIN MARCA", "SIN MARCAS", "SIN DEFINIR", "NO APLICA", "NO ESPECIFICA",
    "NO INFORMADA", "GENERICO", "GENERICA", "VARIOS", "VARIAS",
    "OTRO", "OTROS", "OTRAS", "MARCA PROPIA", "PROPIA", "IMPORTADO",
    "DESCONOCIDA", "DESCONOCIDO", "NULL", "NONE", "UNDEFINED", "TIENDA",
    "GENERAL", "SD", "PRODUCCIONES",
    "NUESTRA CARNICERIA", "NUESTRA FIAMBRERIA", "NUESTRA PANADERIA",
    "CARNICERIA PROPIA", "PESCADERIA PROPIA", "VERDULERIA PROPIA",
    "ELABORACION PROPIA", "GRANJA PROPIA", "QUE RICO",
    "CARNE VACUNA", "POLLO", "CERDO", "ACHURAS",
}

REGEX_SUFIJO_SOCIETARIO = re.compile(
    r"(?:,?\s+(?:S\.?A\.?I\.?C\.?|S\.?A\.?U\.?|S\.?A\.?S\.?|S\.?C\.?A\.?|S\.?C\.?|S\.?A\.?|S\.?R\.?L\.?|LTDA\.?|INC\.?|CORP\.?|LLC\.?))+$",
    flags=re.IGNORECASE,
)


def quitar_tildes(texto: str) -> str:
    normalizado = unicodedata.normalize("NFKD", texto)
    return "".join(c for c in normalizado if not unicodedata.combining(c))


def clave_canonica_busqueda(marca: Optional[str]) -> str:
    if not marca:
        return ""
    limpia = unicodedata.normalize("NFC", html.unescape(str(marca))).strip()
    limpia = limpia.replace("®", "").replace("™", "").replace("©", "")
    # Los apóstrofos son ortográficos: L'ORÉAL y LOREAL deben compartir clave.
    limpia = re.sub(r"['’‘`´]", "", limpia)
    limpia = quitar_tildes(limpia).upper()
    # Guiones y separadores equivalen a espacios para búsqueda (COCA-COLA = COCA COLA).
    limpia = re.sub(r'[-‐‑‒–—_/.,\"()]+', " ", limpia)
    limpia = re.sub(r"\s+", " ", limpia).strip()
    return limpia


def es_marca_basura(marca: Optional[str]) -> bool:
    if marca is None:
        return True
    clave = clave_canonica_busqueda(marca)
    if not clave or clave in MARCAS_BASURA:
        return True
    # Permitir marcas numéricas reales (ej. "66"), bloquear letras sueltas (ej. "X")
    if len(clave) == 1 and not clave.isdigit():
        return True
    # Los códigos numéricos largos suelen ser identificadores, no marcas.
    # Se preservan marcas numéricas cortas como 66 o 4711.
    if clave.isdigit() and len(clave) >= 5:
        return True
    if clave.startswith("HTTP") or "WWW." in clave:
        return True
    return False



# PATCH_AUDITORIA_IDENTIDAD_V1
def es_sentinel_sin_marca(marca: Optional[str]) -> bool:
    """Reconoce las grafías equivalentes del valor centinela SIN MARCA."""
    return clave_canonica_busqueda(marca) in {"SIN MARCA", "SIN MARCAS"}


def limpieza_estructural_basica(marca: str) -> str:
    texto = unicodedata.normalize("NFC", html.unescape(str(marca))).strip()
    texto = texto.replace("®", "").replace("™", "").replace("©", "")
    texto = re.sub(r"\s+", " ", texto).strip()
    texto = REGEX_SUFIJO_SOCIETARIO.sub("", texto).strip()
    return texto.strip(" -_,.")


def formato_titulo_inteligente(marca: str) -> str:
    # Devuelve la marca limpia en MAYÚSCULAS conservando tildes y guiones
    limpia = limpieza_estructural_basica(marca)
    return limpia.upper() if limpia else ""

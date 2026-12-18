import io
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

PLACEHOLDERS_KEY = {
    "AIzaSyKey1",
    "AIzaSyKey2",
    "AIzaSyKey3",
    "TU_API_KEY",
    "TU_KEY",
}


def limpiar_url_env(raw: str) -> str:
    val = (raw or "").strip().strip('"').strip("'").rstrip("/")
    # Acepta URLs copiadas desde Markdown, incluso si tienen una barra final.
    m = re.match(r"^\[([^\]]+)\]\(([^)]+)\)$", val)
    if m:
        val = m.group(2).strip().rstrip("/")
    return val


def _leer_texto_env(ruta: Path) -> str:
    crudo = ruta.read_bytes()
    if crudo.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in crudo[:200]:
        return crudo.decode("utf-16", errors="ignore")
    return crudo.decode("utf-8-sig", errors="replace")


def _buscar_y_cargar_env() -> Optional[Path]:
    candidatos = [
        BASE_DIR / ".env",
        BASE_DIR / ".env.txt",
        BASE_DIR.parent / ".env",
    ]
    for ruta in candidatos:
        if ruta.is_file():
            contenido = _leer_texto_env(ruta)
            load_dotenv(stream=io.StringIO(contenido), override=True)
            return ruta
    return None


def _es_key_valida(val: str) -> bool:
    if not val or len(val) < 15:
        return False
    if val in PLACEHOLDERS_KEY or val.startswith("AIzaSyKey"):
        return False
    return True


def _cargar_keys_gemini() -> List[str]:
    keys: List[str] = []
    combinadas = os.getenv("GEMINI_API_KEYS", "")
    for item in re.split(r"[,;\s]+", combinadas):
        limpia = item.strip().strip('"').strip("'")
        if _es_key_valida(limpia) and limpia not in keys:
            keys.append(limpia)

    for var_name in (
        "GEMINI_API_KEY",
        "GEMINI_API_KEY_1",
        "GEMINI_API_KEY_2",
        "GEMINI_API_KEY_3",
    ):
        val = os.getenv(var_name, "").strip().strip('"').strip("'")
        if _es_key_valida(val) and val not in keys:
            keys.append(val)

    return keys


@dataclass
class Config:
    supabase_1999_url: str = ""
    supabase_1999_key: str = ""
    sync_1997_activo: bool = False
    supabase_1997_url: str = ""
    supabase_1997_key: str = ""
    gemini_api_keys: List[str] = field(default_factory=list)
    gemini_models: List[str] = field(default_factory=list)
    batch_size_marcas: int = 35
    umbral_confianza: float = 0.82
    limite_productos: int = 3000
    supabase_timeout: int = 30
    supabase_connect_timeout: int = 5
    supabase_reintentos: int = 3
    supabase_lote_update: int = 250
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    sqlite_path: Path = DATA_DIR / "normalizador_marcas.db"
    env_path_cargado: str = ""

    @classmethod
    def desde_env(cls) -> "Config":
        ruta_env = _buscar_y_cargar_env()
        modelos_raw = os.getenv(
            "GEMINI_MODELS",
            "gemini-3.1-flash-lite,gemini-3.5-flash-lite,gemini-2.5-flash",
        )
        modelos = [m.strip() for m in modelos_raw.split(",") if m.strip()]

        return cls(
            supabase_1999_url=limpiar_url_env(os.getenv("SUPABASE_1999_URL", "")),
            supabase_1999_key=os.getenv("SUPABASE_1999_KEY", "").strip().strip('"').strip("'"),
            sync_1997_activo=os.getenv("SYNC_1997_ACTIVO", "false").strip().lower() in ("1", "true", "si", "yes"),
            supabase_1997_url=limpiar_url_env(os.getenv("SUPABASE_1997_URL", "")),
            supabase_1997_key=os.getenv("SUPABASE_1997_KEY", "").strip().strip('"').strip("'"),
            gemini_api_keys=_cargar_keys_gemini(),
            gemini_models=modelos,
            batch_size_marcas=max(5, int(os.getenv("BATCH_SIZE_MARCAS", "35"))),
            umbral_confianza=float(os.getenv("UMBRAL_CONFIANZA", "0.82")),
            limite_productos=max(50, int(os.getenv("LIMITE_PRODUCTOS_POR_CORRIDA", "3000"))),
            supabase_timeout=max(5, int(os.getenv("SUPABASE_TIMEOUT_SEG", "30"))),
            supabase_connect_timeout=max(2, int(os.getenv("SUPABASE_CONNECT_TIMEOUT_SEG", "5"))),
            supabase_reintentos=max(1, int(os.getenv("SUPABASE_REINTENTOS", "3"))),
            supabase_lote_update=max(1, int(os.getenv("SUPABASE_LOTE_UPDATE", "250"))),
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
            env_path_cargado=str(ruta_env) if ruta_env else "",
        )

    def validar_1999(self) -> None:
        if not self.supabase_1999_url or not self.supabase_1999_key:
            detalle_env = (
                f"Archivo leído: {self.env_path_cargado}"
                if self.env_path_cargado
                else f"No se encontró .env en {BASE_DIR}"
            )
            raise ValueError(
                f"Faltan SUPABASE_1999_URL o SUPABASE_1999_KEY ({detalle_env})."
            )
        if (
            "TU_PROYECTO" in self.supabase_1999_url.upper()
            or "TU_ID_PROYECTO" in self.supabase_1999_url.upper()
            or "TU-PROYECTO-1999" in self.supabase_1999_url.upper()
            or "TU_SUPABASE_KEY" in self.supabase_1999_key.upper()
            or "TU_SERVICE_ROLE" in self.supabase_1999_key.upper()
        ):
            raise ValueError(
                "Todavía tenés los valores de ejemplo en .env. Abrí .env y pegá la URL y Key reales de Supabase 1999."
            )
        if not self.supabase_1999_url.startswith(("http://", "https://")):
            raise ValueError(
                f"SUPABASE_1999_URL inválida en .env: '{self.supabase_1999_url}'. Debe empezar con https://"
            )
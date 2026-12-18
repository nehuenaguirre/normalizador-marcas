import argparse
import sys

from core.config import Config
from core.gemini_pool import GeminiPool
from core.supabase_repo import SupabaseRepo


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Prueba de conexión de solo lectura para Supabase y Gemini."
    )
    parser.add_argument(
        "--solo-supabase",
        action="store_true",
        help="Prueba Supabase y no realiza llamadas a Gemini.",
    )
    args = parser.parse_args()

    config = Config.desde_env()

    try:
        config.validar_1999()
    except Exception as exc:
        print(f"[ERROR] Configuración de Supabase: {exc}")
        return 1

    repo = SupabaseRepo(
        url_1999=config.supabase_1999_url,
        key_1999=config.supabase_1999_key,
        url_1997=config.supabase_1997_url,
        key_1997=config.supabase_1997_key,
        sync_1997=config.sync_1997_activo,
        timeout=config.supabase_timeout,
        connect_timeout=config.supabase_connect_timeout,
        reintentos=config.supabase_reintentos,
        lote_update=config.supabase_lote_update,
    )

    try:
        estado = repo.probar_conexion_1999()
        print(
            "[OK] Supabase 1999 conectado. "
            f"Registros en mapeo_marcas: {estado['mapeo_marcas_total']}"
        )
    except Exception as exc:
        print(f"[ERROR] No se pudo consultar Supabase: {type(exc).__name__}: {exc}")
        return 1

    if args.solo_supabase:
        print("[OK] Prueba de Supabase terminada. No se modificaron datos.")
        return 0

    if not config.gemini_api_keys:
        print(
            "[ERROR] Supabase responde, pero no hay claves Gemini configuradas. "
            "Completá GEMINI_API_KEYS en tu .env."
        )
        return 1

    try:
        pool = GeminiPool(config.gemini_api_keys, config.gemini_models)
        resultados = pool.probar_todas_las_keys()
    except Exception as exc:
        print(f"[ERROR] No se pudo inicializar Gemini: {type(exc).__name__}: {exc}")
        return 1

    fallidas = 0
    for resultado in resultados:
        estado_key = "OK" if resultado["ok"] else "ERROR"
        print(
            f"[{estado_key}] Gemini key #{resultado['key_num']} "
            f"({resultado['key_preview']}) | modelo: {resultado['modelo']} "
            f"| {resultado['detalle']}"
        )
        if not resultado["ok"]:
            fallidas += 1

    if fallidas:
        print(f"[ERROR] {fallidas} clave(s) Gemini no superaron la prueba.")
        return 1

    print("[OK] Supabase y Gemini respondieron. No se modificaron datos.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

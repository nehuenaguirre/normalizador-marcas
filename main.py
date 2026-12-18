import argparse
import json
from core.config import Config
from core.gemini_pool import GeminiPool
from core.supabase_repo import SupabaseRepo
from normalizador.pipeline import PipelineMarcas


def probar_conexion(config: Config) -> None:
    print("=== VERIFICANDO CONEXIONES LOCALES ===")
    config.validar_1999()

    repo = SupabaseRepo(
        url_1999=config.supabase_1999_url,
        key_1999=config.supabase_1999_key,
        url_1997=config.supabase_1997_url,
        key_1997=config.supabase_1997_key,
        sync_1997=config.sync_1997_activo,
    )
    estado_sb = repo.probar_conexion_1999()
    print(f"[OK] Supabase 1999 conectado | Reglas actuales en mapeo_marcas: {estado_sb['mapeo_marcas_total']}")

    pool = GeminiPool(config.gemini_api_keys, config.gemini_models)
    print(f"[INFO] Probando {len(config.gemini_api_keys)} API keys de Gemini...")
    resultados_keys = pool.probar_todas_las_keys()
    for r in resultados_keys:
        marca = "OK" if r["ok"] else "ERROR"
        print(f"  - Key #{r['key_num']} ({r['key_preview']}): [{marca}] {r['modelo']} -> {r['detalle']}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Normalizador modular de marcas (Supabase 1999 + 3 API keys Gemini)"
    )
    parser.add_argument(
        "--ui",
        action="store_true",
        help="Abre la pantalla visualizadora en tiempo real",
    )
    parser.add_argument(
        "--cli",
        action="store_true",
        help="Fuerza ejecución en consola sin interfaz gráfica",
    )
    modo_escritura = parser.add_mutually_exclusive_group()
    modo_escritura.add_argument(
        "--dry-run",
        action="store_true",
        help="Ejecuta simulación sin escribir en Supabase",
    )
    modo_escritura.add_argument(
        "--apply",
        action="store_true",
        help="Bloqueado por seguridad: falta actualización por PK única, auditoría por producto y rollback",
    )
    parser.add_argument(
        "--solo-diccionario",
        action="store_true",
        help="Usa solo reglas locales + mapeo_marcas sin gastar tokens de Gemini",
    )
    parser.add_argument(
        "--tabla",
        choices=["catalogo_completo", "productos_validos", "ambas"],
        default="ambas",
        help="Tabla(s) de Supabase 1999 a procesar",
    )
    parser.add_argument(
        "--limite",
        type=int,
        default=None,
        help="Tamaño de bloque del barrido completo; en modo --muestra es el máximo por tabla",
    )
    parser.add_argument(
        "--muestra",
        action="store_true",
        help="Ejecuta una muestra limitada por tabla en vez de recorrer toda la base",
    )
    parser.add_argument(
        "--reiniciar-barrido",
        action="store_true",
        help="Reinicia el checkpoint del barrido completo antes de empezar",
    )
    parser.add_argument(
        "--barrido-completo",
        action="store_true",
        help="Analiza toda la base por cursor seguro (DRY-RUN si no se solicita APPLY)",
    )
    parser.add_argument(
        "--continuo",
        action="store_true",
        help="Repite el barrido completo y actualiza el contexto global cada 10 minutos",
    )
    parser.add_argument(
        "--pausa-bloques",
        type=float,
        default=1.5,
        help="Pausa en segundos entre bloques del barrido completo (predeterminado: 1.5)",
    )
    parser.add_argument(
        "--probar-conexion",
        action="store_true",
        help="Verifica acceso a Supabase 1999 y las API keys de Gemini configuradas",
    )

    args = parser.parse_args()
    if args.limite is not None and args.limite <= 0:
        parser.error("--limite debe ser un entero mayor que cero.")
    if args.reiniciar_barrido and args.muestra:
        parser.error("--reiniciar-barrido solo se utiliza con el barrido completo.")
    config = Config.desde_env()

    sin_flags_cli = not any([
        args.dry_run, args.apply, args.probar_conexion, args.cli,
        args.barrido_completo, args.continuo, args.muestra, args.reiniciar_barrido,
        args.solo_diccionario, args.limite is not None,
        args.tabla != "ambas", args.pausa_bloques != 1.5,
    ])
    if args.ui or sin_flags_cli:
        from ui.visor import iniciar_visor

        iniciar_visor(config)
        return

    if args.probar_conexion:
        probar_conexion(config)
        return

    limite = args.limite if args.limite is not None else config.limite_productos
    pipeline = PipelineMarcas(config)
    usar_barrido_completo = (
        args.barrido_completo or args.continuo or args.reiniciar_barrido or not args.muestra
    )
    if usar_barrido_completo:
        if args.reiniciar_barrido:
            tablas_estado = (
                ["catalogo_completo", "productos_validos"]
                if args.tabla == "ambas" else [args.tabla]
            )
            estado = pipeline.reiniciar_estado_barrido(tablas_estado)
            print(
                f"[OK] Checkpoint reiniciado para {', '.join(tablas_estado)}. "
                "El barrido comenzará desde el inicio."
            )
        resumen = pipeline.ejecutar_barrido_completo(
            apply=bool(args.apply),
            solo_diccionario=bool(args.solo_diccionario),
            tabla_objetivo=args.tabla,
            tamano_bloque=limite,
            continuo=bool(args.continuo),
            pausa_seg=max(0.0, float(args.pausa_bloques)),
        )
    else:
        resumen = pipeline.ejecutar(
            apply=bool(args.apply),
            solo_diccionario=bool(args.solo_diccionario),
            tabla_objetivo=args.tabla,
            limite=limite,
        )

    print("\n=== RESUMEN DE CORRIDA ===")
    print(json.dumps(resumen, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

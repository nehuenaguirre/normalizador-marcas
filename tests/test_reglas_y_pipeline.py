import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from contextlib import closing

from core.config import Config, limpiar_url_env
import main as app_main
from core.gemini_pool import GeminiPool
from core.storage_local import StorageLocal
from core.supabase_repo import SupabaseRepo
from normalizador.diccionario import DiccionarioMarcas
from normalizador.ia_marcas import NormalizadorIAMarcas
from normalizador.pipeline import PipelineMarcas
from normalizador.reglas import (
    clave_canonica_busqueda,
    es_marca_basura,
    es_sentinel_sin_marca,
    formato_titulo_inteligente,
    limpieza_estructural_basica,
)


class FakePool:
    disponible = True

    def __init__(self, respuesta):
        self.respuesta = respuesta

    def generar_json(self, prompt):
        return self.respuesta


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code
        self.headers = {}
        self.ok = 200 <= status_code < 400
        self.reason = "OK"
        self.text = ""

    def json(self):
        return self.payload


class TestCli(unittest.TestCase):
    def test_dry_run_en_consola_usa_barrido_completo_por_defecto(self):
        config = Config(limite_productos=700)
        llamadas = {}

        class PipelineStub:
            def __init__(self, received_config):
                self.config = received_config

            def ejecutar_barrido_completo(self, **kwargs):
                llamadas["modo"] = "completo"
                llamadas["kwargs"] = kwargs
                return {"modo": "DRY-RUN"}

            def ejecutar(self, **kwargs):
                llamadas["modo"] = "muestra"
                llamadas["kwargs"] = kwargs
                return {"modo": "MUESTRA"}

        with patch("sys.argv", ["main.py", "--dry-run"]), \
             patch.object(app_main.Config, "desde_env", return_value=config), \
             patch.object(app_main, "PipelineMarcas", PipelineStub), \
             patch("builtins.print"):
            app_main.main()

        self.assertEqual(llamadas["modo"], "completo")
        self.assertEqual(llamadas["kwargs"]["tamano_bloque"], 700)
        self.assertFalse(llamadas["kwargs"]["apply"])

    def test_muestra_debe_ser_explicita_y_respeta_limite(self):
        config = Config(limite_productos=700)
        llamadas = {}

        class PipelineStub:
            def __init__(self, received_config):
                self.config = received_config

            def ejecutar(self, **kwargs):
                llamadas.update(kwargs)
                return {"modo": "MUESTRA"}

            def ejecutar_barrido_completo(self, **kwargs):
                self.fail("No debe iniciar un barrido completo cuando se pidió --muestra")

        with patch("sys.argv", ["main.py", "--dry-run", "--muestra", "--limite", "50"]), \
             patch.object(app_main.Config, "desde_env", return_value=config), \
             patch.object(app_main, "PipelineMarcas", PipelineStub), \
             patch("builtins.print"):
            app_main.main()

        self.assertEqual(llamadas["limite"], 50)

    def test_reiniciar_barrido_cli_usa_tablas_seleccionadas(self):
        llamadas = {}

        class PipelineStub:
            def __init__(self, received_config):
                pass

            def reiniciar_estado_barrido(self, tablas):
                llamadas["tablas_reiniciadas"] = tablas
                return {"tabla_idx": 0}

            def ejecutar_barrido_completo(self, **kwargs):
                llamadas["barrido"] = kwargs
                return {"modo": "DRY-RUN"}

        with patch(
            "sys.argv",
            ["main.py", "--reiniciar-barrido", "--tabla", "productos_validos"],
        ), patch.object(
            app_main.Config, "desde_env", return_value=Config()
        ), patch.object(
            app_main, "PipelineMarcas", PipelineStub
        ), patch("builtins.print"):
            app_main.main()

        self.assertEqual(llamadas["tablas_reiniciadas"], ["productos_validos"])
        self.assertIn("barrido", llamadas)

    def test_limite_no_positivo_se_rechaza(self):
        with patch("sys.argv", ["main.py", "--dry-run", "--limite", "0"]), \
             patch.object(app_main.Config, "desde_env") as cargar_config:
            with self.assertRaises(SystemExit):
                app_main.main()
            cargar_config.assert_not_called()


class TestReglasMarcas(unittest.TestCase):
    def test_gemini_pool_no_recurre_a_modelo_retirado_si_no_hay_modelos(self):
        pool = GeminiPool(api_keys=[], modelos=[])
        self.assertEqual(
            pool.modelos,
            ["gemini-3.8-flash", "gemini-3.5-flash", "gemini-3.5-flash-lite"],
        )
        self.assertNotIn("gemini-2.5-flash", pool.modelos)

    # PATCH_AUDITORIA_IDENTIDAD_V1
    def test_config_rechaza_credenciales_de_ejemplo(self):
        config = Config(
            supabase_1999_url="https://TU_PROYECTO.supabase.co",
            supabase_1999_key="TU_SUPABASE_KEY",
        )
        with self.assertRaisesRegex(ValueError, "valores de ejemplo"):
            config.validar_1999()

    def test_limpieza_url_markdown_con_barra_final(self):
        sucia = "[https://abcde1999.supabase.co](https://abcde1999.supabase.co)/"
        self.assertEqual(limpiar_url_env(sucia), "https://abcde1999.supabase.co")

    def test_deteccion_basura_y_marcas_numericas(self):
        for invalida in ("", "   ", None, "SIN MARCA", "s/m", "Genérico", "N/A", "12345", "varios"):
            self.assertTrue(es_marca_basura(invalida), f"Debió marcarse como basura: {invalida}")
        for valida in ("Coca-Cola", "YPF", "3M", "66", "4711", "La Serenísima"):
            self.assertFalse(es_marca_basura(valida), f"No debió marcarse como basura: {valida}")

    # PATCH_AUDITORIA_IDENTIDAD_V1
    def test_sentinel_sin_marca_unifica_grafias(self):
        for valor in ("SIN MARCA", "SIN_MARCA", "SIN-MARCA", "sin marcas"):
            self.assertTrue(es_sentinel_sin_marca(valor))

    def test_limpieza_societaria_simbolos_y_unicode(self):
        self.assertEqual(limpieza_estructural_basica("ARCOR S.A.I.C.®"), "ARCOR")
        self.assertEqual(limpieza_estructural_basica("Mastellone Hnos S.A."), "Mastellone Hnos")
        self.assertEqual(limpieza_estructural_basica("Cafe\u0301"), "Café")

    def test_formato_marca_mayusculas_y_acronimos(self):
        self.assertEqual(formato_titulo_inteligente("YPF"), "YPF")
        self.assertEqual(formato_titulo_inteligente("DULCE DE LECHE"), "DULCE DE LECHE")
        self.assertEqual(formato_titulo_inteligente("COCA-COLA"), "COCA-COLA")

    def test_clave_canonica_apostrofo_tildes_y_guiones(self):
        self.assertEqual(clave_canonica_busqueda("L'Oréal®"), "LOREAL")
        self.assertEqual(clave_canonica_busqueda("LOREAL"), "LOREAL")
        self.assertEqual(clave_canonica_busqueda("COCA-COLA"), clave_canonica_busqueda("Coca Cola"))

    def test_diccionario_matching_sin_tildes_ni_guiones(self):
        dic = DiccionarioMarcas(
            [{"raw_marca": "La Serenísima", "norm_marca": "La Serenísima", "accion": "MANTENER"}]
        )
        hit1 = dic.buscar_en_diccionario("LA SERENISIMA")
        hit2 = dic.buscar_en_diccionario("la serenísima ")
        self.assertIsNotNone(hit1)
        self.assertEqual(hit1["norm_marca"], "LA SERENÍSIMA")
        self.assertEqual(hit2["norm_marca"], "LA SERENÍSIMA")

        con_espacios = DiccionarioMarcas(
            [{"raw_marca": " COCA-COLA ", "norm_marca": "COCA-COLA", "accion": "NORMALIZAR"}]
        )
        self.assertEqual(con_espacios.buscar_en_diccionario(" COCA-COLA ")["norm_marca"], "COCA-COLA")

    def test_colision_canonica_no_se_resuelve_silenciosamente(self):
        dic = DiccionarioMarcas(
            [
                {"raw_marca": "L'Oreal", "norm_marca": "MARCA A", "accion": "NORMALIZAR"},
                {"raw_marca": "LOREAL", "norm_marca": "MARCA B", "accion": "NORMALIZAR"},
            ]
        )
        self.assertIsNone(dic.buscar_en_diccionario("L’OREAL"))
        self.assertIsNone(dic.buscar_en_diccionario(" L'Oreal "))
        self.assertEqual(dic.buscar_en_diccionario("L'Oreal")["norm_marca"], "MARCA A")

    def test_inferencia_requiere_consenso_de_cuatro_ejemplos(self):
        dic = DiccionarioMarcas()
        self.assertIsNone(
            dic.inferir_desde_ejemplos(
                ["Gaseosa Coca-Cola Sabor Original 2.25 L", "Coca-Cola Zero 500 ml"]
            )
        )
        self.assertIsNone(
            dic.inferir_desde_ejemplos(
                [
                    "Gaseosa Coca-Cola Sabor Original 2.25 L",
                    "Coca-Cola Zero 500 ml",
                    "Pack Coca-Cola 1.5 L",
                    "Agua mineral 500 ml",
                ]
            )
        )
        inferida = dic.inferir_desde_ejemplos(
            [
                "Gaseosa Coca-Cola Sabor Original 2.25 L",
                "Coca-Cola Zero 500 ml",
                "Pack Coca-Cola 1.5 L",
                "Coca-Cola sin azúcar 1.5 L",
                "Agua mineral 500 ml",
            ]
        )
        self.assertEqual(inferida, "COCA-COLA")

    def test_regla_heredada_sin_marca_no_borra_una_marca_real(self):
        pipeline = PipelineMarcas.__new__(PipelineMarcas)
        pipeline.cancel_event = threading.Event()
        pipeline.on_evento = None

        class StorageStub:
            def registrar_corrida(self, *args, **kwargs):
                pass

            def exportar_reportes(self, decisiones, **kwargs):
                return {"csv": Path("reporte.csv"), "json": Path("reporte.json")}

        pipeline.storage = StorageStub()
        diccionario = DiccionarioMarcas([
            {"raw_marca": "ALIVER", "norm_marca": "SIN MARCA", "accion": "SIN_MARCA"}
        ])
        resultado = pipeline._resolver_productos(
            productos=[{"marca": "ALIVER", "nombre": "Crema Aliver"}],
            diccionario=diccionario,
            tablas_update=[],
            apply=False,
            solo_diccionario=False,
            kpis={"escaneados": 0, "distintas": 0, "diccionario": 0, "ia": 0, "revisar": 0, "actualizadas_1999": 0},
            corrida_id="test-heredada",
        )
        self.assertEqual(resultado["decisiones"][0]["accion"], "REVISAR")
        self.assertEqual(resultado["decisiones"][0]["norm_marca"], "ALIVER")

    def test_destino_sin_marca_saneado_no_se_convierte_en_regla_propuesta(self):
        pipeline = PipelineMarcas.__new__(PipelineMarcas)
        pipeline.cancel_event = threading.Event()
        pipeline.on_evento = None
        pipeline.pool = FakePool([])

        class StorageStub:
            def registrar_corrida(self, *args, **kwargs):
                pass

            def exportar_reportes(self, decisiones, **kwargs):
                return {"csv": Path("reporte.csv"), "json": Path("reporte.json")}

        pipeline.storage = StorageStub()
        pipeline._global_ia_decisions = {
            "ALIVER": {
                "raw_marca": "ALIVER",
                "norm_marca": "SIN MARCA",
                "accion": "NORMALIZAR",
                "origen": "GEMINI_IA",
                "confianza": 0.99,
                "motivo": "respuesta mal formada de prueba",
            }
        }
        diccionario = DiccionarioMarcas([
            {"raw_marca": "ALIVER", "norm_marca": "SIN MARCA", "accion": "NORMALIZAR"}
        ])
        resultado = pipeline._resolver_productos(
            productos=[{"marca": "ALIVER", "nombre": "Crema facial Aliver"}],
            diccionario=diccionario,
            tablas_update=[],
            apply=False,
            solo_diccionario=False,
            kpis={
                "escaneados": 0, "distintas": 0, "diccionario": 0, "ia": 0,
                "revisar": 0, "actualizadas_1999": 0,
            },
            corrida_id="test-destino-sin-marca",
        )

        self.assertEqual(resultado["decisiones"][0]["accion"], "REVISAR")
        self.assertEqual(resultado["decisiones"][0]["norm_marca"], "ALIVER")
        self.assertEqual(resultado["reglas_preparadas_mapeo_marcas"], [])

    def test_regla_normalizar_con_destino_sin_marca_no_borra_marca_real(self):
        pipeline = PipelineMarcas.__new__(PipelineMarcas)
        pipeline.cancel_event = threading.Event()
        pipeline.on_evento = None

        class StorageStub:
            def registrar_corrida(self, *args, **kwargs):
                pass

            def exportar_reportes(self, decisiones, **kwargs):
                return {"csv": Path("reporte.csv"), "json": Path("reporte.json")}

        pipeline.storage = StorageStub()
        diccionario = DiccionarioMarcas([
            {"raw_marca": "ALIVER", "norm_marca": "SIN_MARCA", "accion": "NORMALIZAR"}
        ])
        resultado = pipeline._resolver_productos(
            productos=[{"marca": "ALIVER", "nombre": "Crema Aliver"}],
            diccionario=diccionario, tablas_update=[], apply=False, solo_diccionario=False,
            kpis={"escaneados": 0, "distintas": 0, "diccionario": 0, "ia": 0, "revisar": 0, "actualizadas_1999": 0},
            corrida_id="test-sentinel-peligroso",
        )
        decision = resultado["decisiones"][0]
        self.assertEqual(decision["accion"], "REVISAR")
        self.assertEqual(decision["norm_marca"], "ALIVER")
        self.assertEqual(decision["tipo_confianza"], "FALLBACK_LOCAL")

    def test_muestra_revalida_regla_heredada_con_gemini(self):
        class PoolCapturador(FakePool):
            def generar_json(self, prompt):
                self.prompt = prompt
                return self.respuesta

        pool = PoolCapturador([
            {
                "raw_marca": "ALIVER",
                "norm_marca": "ALIVER",
                "accion": "NORMALIZAR",
                "confianza": 0.97,
                "motivo": "Los títulos y categorías corresponden a la marca Aliver",
            }
        ])
        pipeline = PipelineMarcas.__new__(PipelineMarcas)
        pipeline.cancel_event = threading.Event()
        pipeline.on_evento = None
        pipeline.config = Config(batch_size_marcas=35)
        pipeline.pool = pool
        pipeline.ia = NormalizadorIAMarcas(pool)

        class StorageStub:
            def registrar_corrida(self, *args, **kwargs):
                pass

            def exportar_reportes(self, decisiones, **kwargs):
                return {"csv": Path("reporte.csv"), "json": Path("reporte.json")}

        pipeline.storage = StorageStub()
        diccionario = DiccionarioMarcas([
            {"raw_marca": "ALIVER", "norm_marca": "SIN MARCA", "accion": "SIN_MARCA"}
        ])
        resultado = pipeline._resolver_productos(
            productos=[
                {
                    "marca": "ALIVER",
                    "ean": "779100",
                    "nombre": "Crema facial hidratante Aliver 50 ml",
                    "cat1": "Belleza",
                    "_tabla_origen": "catalogo_completo",
                },
                {
                    "marca": "ALIVER",
                    "ean": "779101",
                    "nombre": "Serum facial Aliver vitamina C",
                    "cat1": "Belleza",
                    "_tabla_origen": "catalogo_completo",
                },
            ],
            diccionario=diccionario,
            tablas_update=[],
            apply=False,
            solo_diccionario=False,
            kpis={
                "escaneados": 0,
                "distintas": 0,
                "diccionario": 0,
                "ia": 0,
                "revisar": 0,
                "actualizadas_1999": 0,
            },
            corrida_id="test-muestra-revalidacion",
        )

        decision = resultado["decisiones"][0]
        self.assertEqual(decision["accion"], "NORMALIZAR")
        self.assertEqual(decision["norm_marca"], "ALIVER")
        self.assertEqual(decision["origen"], "GEMINI_IA")
        self.assertIn('"mapeo_previo"', pool.prompt)
        self.assertIn("regla heredada SIN_MARCA", pool.prompt)
        propuesta = resultado["reglas_preparadas_mapeo_marcas"][0]
        self.assertEqual(
            (propuesta["raw_marca"], propuesta["norm_marca"], propuesta["accion"]),
            ("ALIVER", "ALIVER", "NORMALIZAR"),
        )
        self.assertEqual(propuesta["origen"], "GEMINI_IA")
        self.assertEqual(propuesta["confianza"], 0.97)
        self.assertEqual(propuesta["productos_unicos"], 2)
        self.assertIn("regla heredada SIN_MARCA", propuesta["motivos_revalidacion"][0])
        self.assertEqual(propuesta["mapeo_previo"]["accion"], "SIN_MARCA")

    def test_error_gemini_en_muestra_suspende_lotes_restantes(self):
        class PoolConError(FakePool):
            def __init__(self):
                super().__init__([])
                self.llamadas = 0

            def generar_json(self, prompt):
                self.llamadas += 1
                raise RuntimeError("503 service unavailable")

        pool = PoolConError()
        pipeline = PipelineMarcas.__new__(PipelineMarcas)
        pipeline.cancel_event = threading.Event()
        pipeline.on_evento = None
        pipeline.config = Config(batch_size_marcas=1)
        pipeline.pool = pool
        pipeline.ia = NormalizadorIAMarcas(pool)

        class StorageStub:
            def registrar_corrida(self, *args, **kwargs):
                pass

            def exportar_reportes(self, decisiones, **kwargs):
                return {"csv": Path("reporte.csv"), "json": Path("reporte.json")}

        pipeline.storage = StorageStub()
        diccionario = DiccionarioMarcas([
            {"raw_marca": "ALIVER", "norm_marca": "SIN MARCA", "accion": "SIN_MARCA"},
            {"raw_marca": "Dove Baby", "norm_marca": "DOVE", "accion": "VALIDA"},
        ])
        productos = [
            {"marca": "ALIVER", "ean": "101", "nombre": "Crema facial Aliver", "cat1": "Belleza"},
            {"marca": "Dove Baby", "ean": "102", "nombre": "Jabón Dove Baby", "cat1": "Higiene"},
        ]
        resultado = pipeline._resolver_productos(
            productos=productos,
            diccionario=diccionario,
            tablas_update=[],
            apply=False,
            solo_diccionario=False,
            kpis={
                "escaneados": 0, "distintas": 0, "diccionario": 0, "ia": 0,
                "revisar": 0, "actualizadas_1999": 0,
            },
            corrida_id="test-muestra-gemini-falla",
        )

        self.assertEqual(pool.llamadas, 1)
        self.assertEqual(
            {d["accion"] for d in resultado["decisiones"]},
            {"REVISAR"},
        )
        self.assertEqual(
            {d["norm_marca"] for d in resultado["decisiones"]},
            {"ALIVER", "DOVE BABY"},
        )

    def test_ia_no_convierte_marca_real_a_sin_marca(self):
        candidato = {"raw_marca": "ALIVER", "productos_afectados": 1, "ejemplos": ["Crema Aliver"]}
        pool = FakePool(
            [{"raw_marca": "ALIVER", "norm_marca": "SIN MARCA", "accion": "SIN_MARCA", "confianza": 0.99, "motivo": "No coincide con el SKU"}]
        )
        decision = NormalizadorIAMarcas(pool).normalizar_lote([candidato])[0]
        self.assertEqual(decision["accion"], "REVISAR")
        self.assertIn("Protección", decision["motivo"])

    def test_ia_cambio_de_marca_distinta_queda_en_revision(self):
        candidato = {"raw_marca": "MAC", "productos_afectados": 20, "ejemplos": ["Funda Incase para Mac"]}
        pool = FakePool(
            [{"raw_marca": "MAC", "norm_marca": "INCASE", "accion": "NORMALIZAR", "confianza": 0.999, "motivo": "Marca del título"}]
        )
        decision = NormalizadorIAMarcas(pool).normalizar_lote([candidato])[0]
        self.assertEqual(decision["accion"], "REVISAR")

    def test_ia_confianza_invalida_no_aborta_lote(self):
        candidato = {"raw_marca": "MARCA X", "productos_afectados": 1, "ejemplos": []}
        pool = FakePool(
            [{"raw_marca": "MARCA X", "norm_marca": "MARCA X", "accion": "NORMALIZAR", "confianza": "nan", "motivo": ""}]
        )
        decision = NormalizadorIAMarcas(pool).normalizar_lote([candidato])[0]
        self.assertEqual(decision["accion"], "REVISAR")
        self.assertEqual(decision["confianza"], 0.0)

    def test_cursor_productos_validos_usa_pk_compuesta_y_admite_ean_null(self):
        import json
        pipeline = PipelineMarcas.__new__(PipelineMarcas)
        pipeline.cancel_event = threading.Event()
        filas_remotas = [
            {"store_url": "https://tienda.test", "product_id": f"{i:04d}",
             "ean": None if i % 2 else "779000", "nombre": f"Producto {i}", "marca": "A"}
            for i in range(501)
        ]
        class RepoFake:
            url_1999 = "https://example.supabase.co"
            key_1999 = "key"
            @staticmethod
            def _headers(key): return {"apikey": key}
            def _request_con_reintento(self, metodo, url, headers, params=None):
                params = params or {}
                rows = sorted(filas_remotas, key=lambda r: (r["store_url"], r["product_id"]))
                if params.get("or"):
                    cursor_id = params["or"].rsplit("product_id.gt.", 1)[1].rstrip(')"')
                    rows = [r for r in rows if r["product_id"] > cursor_id]
                inicio, fin = map(int, headers["Range"].split("-"))
                return FakeResponse(rows[inicio:fin + 1])
        pipeline.repo = RepoFake()
        lote1 = pipeline._leer_rango_tabla_1999("productos_validos", "", 500)
        self.assertEqual(len(lote1), 500)
        self.assertTrue(any(r["ean"] is None for r in lote1))
        cursor = json.dumps([lote1[-1]["store_url"], lote1[-1]["product_id"]])
        lote2 = pipeline._leer_rango_tabla_1999("productos_validos", cursor, 500)
        self.assertEqual(len(lote2), 1)
        self.assertEqual(lote2[0]["product_id"], "0500")

    def test_barrido_completo_falla_cerrado_con_ean_null(self):
        pipeline = PipelineMarcas.__new__(PipelineMarcas)

        class RepoFake:
            url_1999 = "https://example.supabase.co"
            key_1999 = "key"

            @staticmethod
            def _headers(key):
                return {"apikey": key}

            def _request_con_reintento(self, metodo, url, headers, params=None):
                if params["ean"] == "is.null":
                    return FakeResponse([{"ean": None}])
                return FakeResponse([])

        pipeline.repo = RepoFake()
        with self.assertRaisesRegex(RuntimeError, "EAN NULL"):
            pipeline._validar_ean_para_barrido(["catalogo_completo"])

    def test_agrupar_preserva_valores_raw_exactos(self):
        pipeline = PipelineMarcas.__new__(PipelineMarcas)
        grupos = pipeline._agrupar_marcas_cruda(
            [
                {"marca": "COCA-COLA", "nombre": "Producto A"},
                {"marca": " COCA-COLA", "nombre": "Producto B"},
                {"marca": "COCA-COLA ", "nombre": "Producto C"},
                {"marca": None, "nombre": "Producto D"},
                {"marca": "", "nombre": "Producto E"},
            ]
        )
        self.assertEqual(len(grupos), 5)
        raw_db = {g["raw_db"] for g in grupos.values()}
        self.assertEqual(raw_db, {"COCA-COLA", " COCA-COLA", "COCA-COLA ", None, ""})

    def test_actualizar_supabase_procesa_null_ean_sin_bucle(self):
        repo = SupabaseRepo("https://example.supabase.co", "key")
        llamadas = []

        def fake_request(metodo, url, headers, params=None, json_body=None, reintentos=None):
            llamadas.append((metodo, params))
            if metodo == "GET" and params.get("ean") == "is.null":
                return FakeResponse([{"ean": None}])
            if metodo == "PATCH" and params.get("ean") == "is.null":
                return FakeResponse([{"id": 1}, {"id": 2}])
            if metodo == "GET" and params.get("ean") == "eq.":
                return FakeResponse([])
            if metodo == "GET" and params.get("ean") == "gt.":
                return FakeResponse([])
            raise AssertionError(f"Llamada inesperada: {metodo} {params}")

        with patch.object(repo, "_request_con_reintento", side_effect=fake_request):
            total = repo.actualizar_marca_en_tabla_1999("catalogo_completo", None, "SIN MARCA")
        self.assertEqual(total, 2)
        self.assertEqual(sum(1 for metodo, _ in llamadas if metodo == "PATCH"), 1)

    def test_actualizar_supabase_procesa_ean_vacio(self):
        repo = SupabaseRepo("https://example.supabase.co", "key")
        pasos = {"not_null_get": 0}

        def fake_request(metodo, url, headers, params=None, json_body=None, reintentos=None):
            if metodo == "GET" and params.get("ean") == "is.null":
                return FakeResponse([])
            if metodo == "GET" and params.get("ean") == "eq.":
                return FakeResponse([{"ean": ""}])
            if metodo == "GET" and params.get("ean") == "gt.":
                return FakeResponse([])
            if metodo == "PATCH" and params.get("ean") == "eq.":
                return FakeResponse([{"id": 7}])
            raise AssertionError(f"Llamada inesperada: {metodo} {params}")

        with patch.object(repo, "_request_con_reintento", side_effect=fake_request):
            total = repo.actualizar_marca_en_tabla_1999("catalogo_completo", "MARCA RAW", "MARCA NUEVA")
        self.assertEqual(total, 1)

    def test_actualizar_marca_norm_usa_cursor_y_no_repite_pagina(self):
        repo = SupabaseRepo("https://example.supabase.co", "key", lote_update=2)
        cursores = []
        parches = []

        def fake_request(metodo, url, headers, params=None, json_body=None, reintentos=None):
            if metodo == "GET" and params.get("ean") in ("is.null", "eq."):
                return FakeResponse([])
            if metodo == "GET" and str(params.get("ean", "")).startswith("gt."):
                cursor = params["ean"][3:]
                cursores.append(cursor)
                paginas = {
                    "": [{"ean": "100"}, {"ean": "200"}],
                    "200": [{"ean": "300"}],
                    "300": [],
                }
                return FakeResponse(paginas[cursor])
            if metodo == "PATCH":
                parches.append((params["ean"], json_body))
                return FakeResponse([{"ean": "100"}, {"ean": "200"}] if len(parches) == 1 else [{"ean": "300"}])
            raise AssertionError(f"Llamada inesperada: {metodo} {params}")

        with patch.object(repo, "_request_con_reintento", side_effect=fake_request):
            total = repo._actualizar_por_lotes_ean(
                "https://example.supabase.co", "key", "productos", "MARCA RAW",
                "marca_norm", "MARCA NUEVA", lote_size=2,
            )

        self.assertEqual(total, 3)
        self.assertEqual(cursores, ["", "200", "300"])
        self.assertEqual(len(parches), 2)
        self.assertEqual(parches[0][0], 'in.(100,200)')

    def test_filtros_postgrest_preservan_espacios_y_comillas(self):
        repo = SupabaseRepo("https://example.supabase.co", "key")
        self.assertEqual(repo._filtro_eq(" COCA-COLA "), 'eq." COCA-COLA "')
        self.assertEqual(repo._filtro_in(["7790000000001", " A 2 "]), 'in.(7790000000001," A 2 ")')

    def test_actualizar_supabase_aborta_si_no_confirma_patch(self):
        repo = SupabaseRepo("https://example.supabase.co", "key")

        def fake_request(metodo, url, headers, params=None, json_body=None, reintentos=None):
            if metodo == "GET" and params.get("ean") == "is.null":
                return FakeResponse([])
            if metodo == "GET" and params.get("ean") == "eq.":
                return FakeResponse([])
            if metodo == "GET" and params.get("ean") == "gt.":
                return FakeResponse([{"ean": "7790000000001"}])
            if metodo == "PATCH":
                return FakeResponse([])
            raise AssertionError(f"Llamada inesperada: {metodo} {params}")

        with patch.object(repo, "_request_con_reintento", side_effect=fake_request):
            with self.assertRaisesRegex(RuntimeError, "no confirmó cambios"):
                repo.actualizar_marca_en_tabla_1999("catalogo_completo", "MARCA RAW", "MARCA NUEVA")

    def test_retry_solo_reintenta_http_transitorio(self):
        repo = SupabaseRepo("https://example.supabase.co", "key", reintentos=3)
        respuesta_503 = FakeResponse([], status_code=503)
        respuesta_503.reason = "Unavailable"
        respuesta_ok = FakeResponse([{"ok": True}])
        repo.session.request = unittest.mock.Mock(side_effect=[respuesta_503, respuesta_ok])
        with patch("core.supabase_repo.time.sleep"):
            resp = repo._request_con_reintento("GET", "https://example.supabase.co/test", {})
        self.assertEqual(resp.json(), [{"ok": True}])
        self.assertEqual(repo.metricas["reintentos"], 1)

        repo2 = SupabaseRepo("https://example.supabase.co", "key", reintentos=3)
        respuesta_400 = FakeResponse([], status_code=400)
        respuesta_400.reason = "Bad Request"
        repo2.session.request = unittest.mock.Mock(return_value=respuesta_400)
        with self.assertRaises(Exception):
            repo2._request_con_reintento("GET", "https://example.supabase.co/test", {})
        self.assertEqual(repo2.session.request.call_count, 1)

    def test_auditoria_registra_aplicacion_por_decision(self):
        with TemporaryDirectory() as temp:
            storage = StorageLocal(Path(temp) / "audit.sqlite")
            storage.registrar_corrida(
                "test-run",
                [
                    {"raw_marca": "A", "norm_marca": "A", "accion": "NORMALIZAR", "origen": "TEST", "tipo_confianza": "COINCIDENCIA_REGLA", "aplicado_nube": True},
                    {"raw_marca": "B", "norm_marca": "C", "accion": "REVISAR", "origen": "TEST", "aplicado_nube": False},
                ],
                aplicado_nube=True,
            )
            import sqlite3
            with closing(sqlite3.connect(Path(temp) / "audit.sqlite")) as conn:
                valores = conn.execute(
                    "SELECT raw_marca, aplicado_nube, tipo_confianza FROM auditoria_marcas ORDER BY raw_marca"
                ).fetchall()
            self.assertEqual(valores, [("A", 1, "COINCIDENCIA_REGLA"), ("B", 0, "NO_CALIBRADA")])


    def test_auditoria_por_producto_expande_decision_de_grupo(self):
        pipeline = PipelineMarcas.__new__(PipelineMarcas)
        productos = [
            {"ean": "7791", "marca": "GADNIC", "nombre": "Bloques Gadnic Magnéticos", "cat1": "Juguetes", "cat2": "Bloques", "_tabla_origen": "catalogo_completo"},
            {"ean": "7792", "marca": "GADNIC", "nombre": "Nebulizador Omron Compresor", "cat1": "Salud", "cat2": "Nebulizadores", "_tabla_origen": "productos_validos"},
        ]
        decisiones = [{"raw_db": "GADNIC", "raw_marca": "GADNIC", "norm_marca": "GADNIC", "accion": "VALIDA", "origen": "DICCIONARIO_1999", "confianza": 1.0, "tipo_confianza": "COINCIDENCIA_REGLA", "productos_afectados": 2, "motivo": "Regla"}]
        filas = pipeline._construir_auditoria_productos(productos, decisiones)
        self.assertEqual(len(filas), 2)
        self.assertEqual(filas[0]["titulo_menciona_destino"], "MENCIONA_DESTINO_EN_TITULO")
        self.assertEqual(filas[1]["titulo_menciona_destino"], "NO_MENCIONA_DESTINO_EN_TITULO")
        self.assertEqual(filas[1]["tabla_origen"], "productos_validos")


    def test_ia_no_acepta_recorte_semantico_con_un_solo_ean(self):
        candidato = {
            "raw_marca": "CARNES LA ESTANCIA",
            "productos_unicos": 1,
            "registros_analizados": 2,
            "productos_afectados": 2,
            "ejemplos": ["Milanesa De Peceto Rebozada x Kg"],
        }
        pool = FakePool([
            {
                "raw_marca": "CARNES LA ESTANCIA",
                "norm_marca": "LA ESTANCIA",
                "accion": "NORMALIZAR",
                "confianza": 0.95,
                "motivo": "Eliminación de palabra genérica",
            }
        ])
        decision = NormalizadorIAMarcas(pool).normalizar_lote([candidato])[0]
        self.assertEqual(decision["accion"], "REVISAR")
        self.assertIn("un solo EAN", decision["motivo"])
        self.assertEqual(decision["productos_unicos"], 1)
        self.assertEqual(decision["productos_afectados"], 2)
        self.assertEqual(decision["registros_analizados"], 2)

    def test_ia_permite_ajuste_de_formato_con_un_solo_ean(self):
        candidato = {"raw_marca": "Klipxtreme", "productos_unicos": 1, "ejemplos": ["Parlante Klipxtreme"]}
        pool = FakePool([
            {
                "raw_marca": "Klipxtreme",
                "norm_marca": "KLIP XTREME",
                "accion": "NORMALIZAR",
                "confianza": 0.95,
                "motivo": "Separación tipográfica",
            }
        ])
        decision = NormalizadorIAMarcas(pool).normalizar_lote([candidato])[0]
        self.assertEqual(decision["accion"], "NORMALIZAR")

    def test_agrupar_preserva_registros_y_cuenta_ean_unicos(self):
        pipeline = PipelineMarcas.__new__(PipelineMarcas)
        grupos = pipeline._agrupar_marcas_cruda([
            {"marca": "ZURU", "ean": "1930521", "nombre": "Producto", "_tabla_origen": "catalogo_completo"},
            {"marca": "ZURU", "ean": "1930521", "nombre": "Producto", "_tabla_origen": "productos_validos"},
            {"marca": "ZURU", "ean": "1930522", "nombre": "Producto 2", "_tabla_origen": "productos_validos"},
        ])
        grupo = next(iter(grupos.values()))
        self.assertEqual(grupo["productos_afectados"], 3)
        self.assertEqual(grupo["registros_analizados"], 3)
        self.assertEqual(grupo["productos_unicos"], 2)

    def test_auditoria_detecta_conflicto_de_marca_para_mismo_ean(self):
        pipeline = PipelineMarcas.__new__(PipelineMarcas)
        productos = [
            {"ean": "779123", "marca": "Xshot", "nombre": "Lanzador Xshot", "_tabla_origen": "catalogo_completo"},
            {"ean": "779123", "marca": "Zuru", "nombre": "Lanzador Zuru Xshot", "_tabla_origen": "productos_validos"},
        ]
        decisiones = [
            {"raw_db": "Xshot", "raw_marca": "Xshot", "norm_marca": "X-SHOT", "accion": "NORMALIZAR", "origen": "TEST"},
            {"raw_db": "Zuru", "raw_marca": "Zuru", "norm_marca": "ZURU", "accion": "VALIDA", "origen": "TEST"},
        ]
        filas = pipeline._construir_auditoria_productos(productos, decisiones)
        self.assertEqual(len(filas), 2)
        self.assertEqual({f["conflicto_marca_ean"] for f in filas}, {"SI"})
        self.assertIn("X-SHOT", filas[0]["detalle_conflicto_ean"])
        self.assertIn("ZURU", filas[0]["detalle_conflicto_ean"])
        resumen = pipeline._resumir_integridad_ean(filas)
        self.assertEqual(resumen["ean_con_conflicto_de_marca"], 1)

    def test_auditoria_detecta_ean_duplicado_en_misma_tabla(self):
        pipeline = PipelineMarcas.__new__(PipelineMarcas)
        productos = [
            {"ean": "779123", "marca": "ZURU", "nombre": "Producto A", "_tabla_origen": "productos_validos"},
            {"ean": "779123", "marca": "ZURU", "nombre": "Producto B", "_tabla_origen": "productos_validos"},
        ]
        decisiones = [
            {"raw_db": "ZURU", "raw_marca": "ZURU", "norm_marca": "ZURU", "accion": "VALIDA", "origen": "TEST"},
        ]
        filas = pipeline._construir_auditoria_productos(productos, decisiones)
        self.assertEqual({f["ean_duplicado_en_tabla"] for f in filas}, {"SI"})
        self.assertEqual({f["conflicto_marca_ean"] for f in filas}, {"NO"})
        resumen = pipeline._resumir_integridad_ean(filas)
        self.assertEqual(resumen["ean_duplicados_en_tabla"], 1)
        self.assertEqual(resumen["filas_excedentes_por_ean_duplicado"], 1)

    def test_sqlite_recrea_tabla_antes_de_registrar(self):
        import sqlite3
        with TemporaryDirectory() as temp:
            db_path = Path(temp) / "audit.sqlite"
            storage = StorageLocal(db_path)
            # Simula archivo reemplazado/tabla eliminada después del arranque.
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("DROP TABLE auditoria_marcas")
                conn.commit()
            storage.registrar_corrida(
                "test-repair",
                [{"raw_marca": "A", "norm_marca": "A", "accion": "VALIDA", "origen": "TEST"}],
                aplicado_nube=False,
            )
            with closing(sqlite3.connect(db_path)) as conn:
                cantidad = conn.execute("SELECT COUNT(*) FROM auditoria_marcas").fetchone()[0]
            self.assertEqual(cantidad, 1)
            self.assertTrue(storage.verificar()["tabla_ok"])

    def test_migracion_sqlite_preserva_historicos_sin_fingir_contadores(self):
        import sqlite3
        with TemporaryDirectory() as temp:
            db_path = Path(temp) / "legacy.sqlite"
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute(
                    """CREATE TABLE auditoria_marcas (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        corrida_id TEXT NOT NULL,
                        raw_marca TEXT NOT NULL,
                        norm_marca TEXT NOT NULL,
                        accion TEXT NOT NULL,
                        origen TEXT NOT NULL,
                        confianza REAL NOT NULL,
                        tipo_confianza TEXT NOT NULL DEFAULT 'NO_CALIBRADA',
                        motivo TEXT,
                        productos_afectados INTEGER DEFAULT 0,
                        aplicado_nube INTEGER DEFAULT 0,
                        created_at TEXT NOT NULL
                    )"""
                )
                conn.execute(
                    """INSERT INTO auditoria_marcas
                       (corrida_id,raw_marca,norm_marca,accion,origen,confianza,created_at,productos_afectados)
                       VALUES ('old-run','A','A','VALIDA','TEST',1.0,'2026-01-01',12)"""
                )
                conn.commit()
            storage = StorageLocal(db_path)
            with closing(sqlite3.connect(db_path)) as conn:
                old_values = conn.execute(
                    "SELECT productos_unicos, registros_analizados FROM auditoria_marcas WHERE corrida_id='old-run'"
                ).fetchone()
            self.assertEqual(old_values, (None, None))
            storage.registrar_corrida(
                "new-run",
                [{"raw_marca": "B", "norm_marca": "B", "accion": "VALIDA", "origen": "TEST", "productos_afectados": 2, "productos_unicos": 1, "registros_analizados": 2}],
                aplicado_nube=False,
            )
            with closing(sqlite3.connect(db_path)) as conn:
                new_values = conn.execute(
                    "SELECT productos_unicos, registros_analizados FROM auditoria_marcas WHERE corrida_id='new-run'"
                ).fetchone()
            self.assertEqual(new_values, (1, 2))

    def test_reportes_incluyen_corrida_id_y_conflictos(self):
        import csv
        import json
        with TemporaryDirectory() as temp:
            storage = StorageLocal(Path(temp) / "audit.sqlite")
            rutas = storage.exportar_reportes(
                [{"raw_marca": "A", "norm_marca": "A", "accion": "VALIDA", "origen": "TEST"}],
                auditoria_productos=[
                    {"tabla_origen": "catalogo_completo", "ean": "779123", "raw_marca": "A", "ean_duplicado_en_tabla": "SI", "cantidad_registros_ean": 2, "conflicto_marca_ean": "NO"}
                ],
                corrida_id="test-run-123",
                reglas_preparadas_mapeo_marcas=[
                    {
                        "raw_marca": "Marca vieja",
                        "norm_marca": "MARCA NUEVA",
                        "accion": "NORMALIZAR",
                        "origen": "GEMINI_IA",
                        "confianza": 0.94,
                        "motivo": "El catálogo confirma el nombre comercial",
                        "productos_afectados": 12,
                        "productos_unicos": 10,
                        "registros_analizados": 12,
                        "ejemplos": ["Shampoo Marca Nueva", "Acondicionador Marca Nueva"],
                        "mapeo_previo": {"norm_marca": "FABRICANTE", "accion": "VALIDA"},
                        "motivos_revalidacion": ["mapeo histórico cambia la identidad textual"],
                    },
                    {"raw_marca": "Etiqueta genérica", "norm_marca": "SIN MARCA", "accion": "SIN_MARCA"},
                    {"raw_marca": "Dudosa", "norm_marca": "DUDOSA", "accion": "REVISAR"},
                ],
            )
            datos_json = json.loads(Path(rutas["json"]).read_text(encoding="utf-8"))
            self.assertEqual(datos_json[0]["corrida_id"], "test-run-123")
            with open(rutas["csv"], encoding="utf-8-sig", newline="") as f:
                fila = next(csv.DictReader(f))
            self.assertEqual(fila["corrida_id"], "test-run-123")
            self.assertTrue(Path(rutas["conflictos_ean_csv"]).exists())
            with open(rutas["reglas_propuestas_csv"], encoding="utf-8-sig", newline="") as f:
                reglas = list(csv.DictReader(f))
            self.assertEqual(
                [(r["raw_marca"], r["norm_marca"], r["accion"]) for r in reglas],
                [
                    ("Etiqueta genérica", "SIN MARCA", "SIN_MARCA"),
                    ("Marca vieja", "MARCA NUEVA", "NORMALIZAR"),
                ],
            )
            with open(rutas["reglas_propuestas_json"], encoding="utf-8") as f:
                propuestas_json = json.load(f)
            marca_vieja = next(x for x in propuestas_json if x["raw_marca"] == "Marca vieja")
            self.assertEqual(marca_vieja["confianza"], 0.94)
            self.assertEqual(marca_vieja["mapeo_previo"]["norm_marca"], "FABRICANTE")
            self.assertIn("mapeo histórico", marca_vieja["motivos_revalidacion"][0])

            propuesta_csv = next(x for x in reglas if x["raw_marca"] == "Marca vieja")
            self.assertEqual(propuesta_csv["origen"], "GEMINI_IA")
            self.assertEqual(propuesta_csv["productos_unicos"], "10")
            self.assertIn("confirma el nombre comercial", propuesta_csv["motivo"])
            self.assertIn("Shampoo Marca Nueva", propuesta_csv["ejemplos"])
            self.assertIn("FABRICANTE", propuesta_csv["mapeo_previo"])


    def test_reglas_heredadas_sospechosas_se_envian_a_revalidacion(self):
        motivos_sin_marca = PipelineMarcas._motivos_revalidacion_regla(
            "ALIVER",
            {"norm_marca": "SIN MARCA", "accion": "SIN_MARCA"},
            False,
        )
        self.assertTrue(any("SIN_MARCA" in motivo for motivo in motivos_sin_marca))

        motivos_colision = PipelineMarcas._motivos_revalidacion_regla(
            "Gum",
            {"norm_marca": "GÜM", "accion": "VALIDA"},
            True,
        )
        self.assertTrue(any("colisión" in motivo for motivo in motivos_colision))

        motivos_ruido = PipelineMarcas._motivos_revalidacion_regla(
            "Galletitas Marca A, más productos del fabricante",
            {"norm_marca": "MARCA A", "accion": "VALIDA"},
            False,
        )
        self.assertTrue(any("texto de producto" in motivo for motivo in motivos_ruido))

        motivos_alias = PipelineMarcas._motivos_revalidacion_regla(
            "Dove Baby",
            {"norm_marca": "DOVE", "accion": "VALIDA"},
            False,
        )
        self.assertTrue(any("cambia la identidad textual" in motivo for motivo in motivos_alias))

    def test_gemini_recibe_el_mapeo_previo_como_contexto_no_como_verdad(self):
        class PoolCapturador(FakePool):
            def generar_json(self, prompt):
                self.prompt = prompt
                return self.respuesta

        pool = PoolCapturador([
            {
                "raw_marca": "ALIVER",
                "norm_marca": "ALIVER",
                "accion": "NORMALIZAR",
                "confianza": 0.96,
                "motivo": "El nombre comercial coincide con los productos del grupo",
            }
        ])
        candidato = {
            "raw_marca": "ALIVER",
            "productos_unicos": 12,
            "registros_analizados": 12,
            "ejemplos": ["Crema facial Aliver", "Serum Aliver"],
            "mapeo_previo": {"norm_marca": "SIN MARCA", "accion": "SIN_MARCA"},
            "motivos_revalidacion": ["regla heredada SIN_MARCA aplicada a una etiqueta no genérica"],
        }
        decision = NormalizadorIAMarcas(pool).normalizar_lote([candidato])[0]
        self.assertIn('"mapeo_previo"', pool.prompt)
        self.assertIn('"SIN_MARCA"', pool.prompt)
        self.assertIn("regla heredada SIN_MARCA", pool.prompt)
        self.assertEqual(decision["accion"], "NORMALIZAR")

    def test_decision_global_gemini_reemplaza_regla_heredada_y_se_prepara_para_upsert(self):
        pipeline = PipelineMarcas.__new__(PipelineMarcas)
        pipeline.cancel_event = threading.Event()
        pipeline.on_evento = None
        pipeline.config = Config(batch_size_marcas=35)
        pipeline.pool = FakePool([])
        pipeline._global_ia_decisions = {
            "ALIVER": {
                "raw_marca": "ALIVER",
                "norm_marca": "ALIVER",
                "accion": "NORMALIZAR",
                "origen": "GEMINI_IA",
                "confianza": 0.96,
                "motivo": "Validado con el contexto de productos",
            }
        }
        pipeline._global_generic_decisions = {}
        pipeline._global_conflictos_ean = {}
        pipeline._global_ean_counts_by_table = {}

        class StorageStub:
            def registrar_corrida(self, *args, **kwargs):
                pass

            def exportar_reportes(self, decisiones, **kwargs):
                return {"csv": Path("reporte.csv"), "json": Path("reporte.json")}

        pipeline.storage = StorageStub()
        diccionario = DiccionarioMarcas([
            {"raw_marca": "ALIVER", "norm_marca": "SIN MARCA", "accion": "SIN_MARCA"}
        ])
        resultado = pipeline._resolver_productos(
            productos=[{"marca": "ALIVER", "nombre": "Crema facial Aliver"}],
            diccionario=diccionario,
            tablas_update=[],
            apply=False,
            solo_diccionario=False,
            kpis={
                "escaneados": 0, "distintas": 0, "diccionario": 0, "ia": 0,
                "revisar": 0, "actualizadas_1999": 0,
            },
            corrida_id="test-gemini-reemplaza-regla",
        )
        decision = resultado["decisiones"][0]
        self.assertEqual(decision["accion"], "NORMALIZAR")
        self.assertEqual(decision["norm_marca"], "ALIVER")
        self.assertEqual(decision["origen"], "GEMINI_IA")
        propuesta = resultado["reglas_preparadas_mapeo_marcas"][0]
        self.assertEqual(
            (propuesta["raw_marca"], propuesta["norm_marca"], propuesta["accion"]),
            ("ALIVER", "ALIVER", "NORMALIZAR"),
        )
        self.assertEqual(propuesta["origen"], "GEMINI_IA")
        self.assertEqual(propuesta["confianza"], 0.96)
        self.assertIn("Validado con el contexto", propuesta["motivo"])

    def test_regla_sospechosa_sin_gemini_se_marca_revisar(self):
        pipeline = PipelineMarcas.__new__(PipelineMarcas)
        pipeline.cancel_event = threading.Event()
        pipeline.on_evento = None
        pipeline.pool = FakePool([])
        pipeline._global_revalidation_pending = {"Dove Baby"}
        pipeline._global_ia_decisions = {}

        class StorageStub:
            def registrar_corrida(self, *args, **kwargs):
                pass

            def exportar_reportes(self, decisiones, **kwargs):
                return {"csv": Path("reporte.csv"), "json": Path("reporte.json")}

        pipeline.storage = StorageStub()
        diccionario = DiccionarioMarcas([
            {"raw_marca": "Dove Baby", "norm_marca": "DOVE", "accion": "VALIDA"}
        ])
        resultado = pipeline._resolver_productos(
            productos=[{"marca": "Dove Baby", "nombre": "Jabón Dove Baby"}],
            diccionario=diccionario,
            tablas_update=[],
            apply=False,
            solo_diccionario=True,
            kpis={
                "escaneados": 0, "distintas": 0, "diccionario": 0, "ia": 0,
                "revisar": 0, "actualizadas_1999": 0,
            },
            corrida_id="test-sin-gemini",
        )
        decision = resultado["decisiones"][0]
        self.assertEqual(decision["accion"], "REVISAR")
        self.assertEqual(decision["norm_marca"], "DOVE BABY")
        self.assertIn("Gemini no está disponible", decision["motivo"])

    def test_cache_gemini_persiste_entre_instancias_y_respeta_vencimiento(self):
        import sqlite3
        with TemporaryDirectory() as temp:
            path = Path(temp) / "cache.sqlite"
            storage = StorageLocal(path)
            decision = {
                "raw_marca": "MARCA X",
                "norm_marca": "MARCA X",
                "accion": "NORMALIZAR",
                "origen": "GEMINI_IA",
                "confianza": 0.95,
            }
            storage.guardar_decision_ia("fingerprint-x", "MARCA X", decision)
            storage_reabierto = StorageLocal(path)
            self.assertEqual(
                storage_reabierto.obtener_decision_ia("fingerprint-x", raw_marca="MARCA X"),
                decision,
            )
            self.assertIsNone(
                storage_reabierto.obtener_decision_ia("fingerprint-x", raw_marca="OTRA")
            )
            with closing(sqlite3.connect(path)) as conn:
                conn.execute(
                    "UPDATE cache_decisiones_ia SET expires_at = '2000-01-01T00:00:00+00:00' WHERE cache_key = ?",
                    ("fingerprint-x",),
                )
                conn.commit()
            self.assertIsNone(
                storage_reabierto.obtener_decision_ia("fingerprint-x", raw_marca="MARCA X")
            )

    def test_checkpoint_es_atomico_y_se_vincula_a_proyecto_y_tablas(self):
        with TemporaryDirectory() as temp:
            pipeline = PipelineMarcas.__new__(PipelineMarcas)
            pipeline.config = Config(supabase_1999_url="https://project-a.supabase.co")
            pipeline.estado_barrido_path = Path(temp) / "estado_barrido.json"
            pipeline.on_evento = None
            estado = pipeline._nuevo_estado_barrido(["catalogo_completo"])
            estado["offset"] = 1500
            estado["ultimo_ean"] = "779123"
            pipeline.guardar_estado_barrido(estado)

            cargado = pipeline.cargar_estado_barrido()
            self.assertEqual(cargado["offset"], 1500)
            self.assertEqual(cargado["ultimo_ean"], "779123")
            self.assertEqual(cargado["version"], 2)
            self.assertEqual(cargado["tablas_barrido"], ["catalogo_completo"])
            reiniciado = pipeline.reiniciar_estado_barrido(["productos_validos"])
            self.assertEqual(reiniciado["tablas_barrido"], ["productos_validos"])
            self.assertEqual(reiniciado["tabla_idx"], 0)
            self.assertEqual(reiniciado["offset"], 0)
            self.assertFalse(pipeline.estado_barrido_path.with_name("estado_barrido.json.tmp").exists())

            identidad_una_tabla = pipeline._identidad_barrido(["catalogo_completo"])
            identidad_dos_tablas = pipeline._identidad_barrido(
                ["catalogo_completo", "productos_validos"]
            )
            self.assertNotEqual(identidad_una_tabla, identidad_dos_tablas)

            pipeline.estado_barrido_path.write_text("{json incompleto", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "checkpoint de barrido está dañado"):
                pipeline.cargar_estado_barrido()

    def test_cache_persistente_evita_repetir_consulta_gemini_con_evidencia_igual(self):
        class PoolPrimeraCorrida(FakePool):
            def __init__(self, respuesta):
                super().__init__(respuesta)
                self.llamadas = 0

            def generar_json(self, prompt):
                self.llamadas += 1
                self.prompt = prompt
                return self.respuesta

        class PoolNoDebeLlamar(FakePool):
            def generar_json(self, prompt):
                raise AssertionError("Se repitió una llamada Gemini aunque había caché persistida.")

        productos = [
            {"marca": "ALIVER", "ean": "100", "nombre": "Crema Aliver", "cat1": "Belleza"},
            {"marca": "Gum", "ean": "200", "nombre": "Chicle Gum", "cat1": "Almacén"},
            {"marca": "GUM", "ean": "300", "nombre": "Hilo dental GUM", "cat1": "Higiene"},
        ]
        reglas = [
            {"raw_marca": "ALIVER", "norm_marca": "SIN MARCA", "accion": "SIN_MARCA"},
            {"raw_marca": "Gum", "norm_marca": "GÜM", "accion": "VALIDA"},
            {"raw_marca": "GUM", "norm_marca": "GUM", "accion": "VALIDA"},
        ]
        respuesta = [
            {"raw_marca": "ALIVER", "norm_marca": "ALIVER", "accion": "NORMALIZAR", "confianza": 0.97, "motivo": "Marca visible"},
            {"raw_marca": "Gum", "norm_marca": "GÜM", "accion": "NORMALIZAR", "confianza": 0.96, "motivo": "Grafía"},
            {"raw_marca": "GUM", "norm_marca": "GUM", "accion": "NORMALIZAR", "confianza": 0.96, "motivo": "Grafía"},
        ]

        def crear_pipeline(pool, storage):
            pipeline = PipelineMarcas.__new__(PipelineMarcas)
            pipeline.cancel_event = threading.Event()
            pipeline.on_evento = None
            pipeline.config = Config(batch_size_marcas=35)
            pipeline.pool = pool
            pipeline.ia = NormalizadorIAMarcas(pool)
            pipeline.storage = storage
            pipeline._global_ia_cache = {}
            pipeline._leer_rango_tabla_1999 = lambda tabla, cursor, cantidad: (
                productos if not cursor else []
            )
            return pipeline

        with TemporaryDirectory() as temp:
            storage = StorageLocal(Path(temp) / "cache.sqlite")
            primera_pool = PoolPrimeraCorrida(respuesta)
            primera = crear_pipeline(primera_pool, storage)
            primera._preanalizar_contexto_global(
                ["catalogo_completo"], DiccionarioMarcas(reglas),
                solo_diccionario=False, corrida_id="cache-primera",
            )
            self.assertEqual(primera_pool.llamadas, 1)

            segunda = crear_pipeline(PoolNoDebeLlamar([]), StorageLocal(Path(temp) / "cache.sqlite"))
            segunda._preanalizar_contexto_global(
                ["catalogo_completo"], DiccionarioMarcas(reglas),
                solo_diccionario=False, corrida_id="cache-segunda",
            )
            self.assertEqual(
                set(segunda._global_ia_decisions), {"ALIVER", "Gum", "GUM"}
            )

            # Un cambio en un título invalida el caché de ese grupo de marca.
            productos[0]["nombre"] = "Crema Aliver nueva presentación"
            pool_cambio = PoolPrimeraCorrida(respuesta)
            tercera = crear_pipeline(
                pool_cambio, StorageLocal(Path(temp) / "cache.sqlite")
            )
            tercera._preanalizar_contexto_global(
                ["catalogo_completo"], DiccionarioMarcas(reglas),
                solo_diccionario=False, corrida_id="cache-tercera",
            )
            self.assertEqual(pool_cambio.llamadas, 1)

    def test_error_de_gemini_deja_marcas_en_revisar_y_no_aborta_barrido(self):
        class PoolConError(FakePool):
            def __init__(self):
                super().__init__([])
                self.llamadas = 0

            def generar_json(self, prompt):
                self.llamadas += 1
                raise RuntimeError("429 quota exceeded")

        productos = [
            {"marca": "ALIVER", "ean": "100", "nombre": "Crema Aliver", "cat1": "Belleza"},
            {"marca": "MARCA A", "ean": "101", "nombre": "Producto Marca A", "cat1": "Higiene"},
            {"marca": "MARCA B", "ean": "102", "nombre": "Producto Marca B", "cat1": "Higiene"},
            {"marca": "MARCA C", "ean": "103", "nombre": "Producto Marca C", "cat1": "Higiene"},
            {"marca": "MARCA D", "ean": "104", "nombre": "Producto Marca D", "cat1": "Higiene"},
            {"marca": "MARCA E", "ean": "105", "nombre": "Producto Marca E", "cat1": "Higiene"},
        ]
        pool = PoolConError()
        pipeline = PipelineMarcas.__new__(PipelineMarcas)
        pipeline.cancel_event = threading.Event()
        pipeline.on_evento = None
        pipeline.config = Config(batch_size_marcas=5)
        pipeline.pool = pool
        pipeline.ia = NormalizadorIAMarcas(pool)
        pipeline._global_ia_cache = {}
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        pipeline.storage = StorageLocal(Path(temp.name) / "cache.sqlite")
        pipeline._leer_rango_tabla_1999 = lambda tabla, cursor, cantidad: (
            productos if not cursor else []
        )

        diccionario = DiccionarioMarcas([
            {"raw_marca": "ALIVER", "norm_marca": "SIN MARCA", "accion": "SIN_MARCA"}
        ])
        pipeline._preanalizar_contexto_global(
            ["catalogo_completo"], diccionario,
            solo_diccionario=False, corrida_id="gemini-failure",
        )

        self.assertEqual(pipeline._global_ia_decisions["ALIVER"]["accion"], "REVISAR")
        self.assertEqual(pipeline._global_ia_decisions["ALIVER"]["origen"], "FALLBACK_LOCAL")
        self.assertEqual(
            set(pipeline._global_ia_decisions),
            {"ALIVER", "MARCA A", "MARCA B", "MARCA C", "MARCA D", "MARCA E"},
        )
        self.assertEqual(pool.llamadas, 1)
        self.assertEqual(
            pipeline._global_revalidation_pending,
            {"ALIVER", "MARCA A", "MARCA B", "MARCA C", "MARCA D", "MARCA E"},
        )

        resultado = pipeline._resolver_productos(
            productos=productos,
            diccionario=diccionario,
            tablas_update=[],
            apply=False,
            solo_diccionario=False,
            kpis={
                "escaneados": 0, "distintas": 0, "diccionario": 0, "ia": 0,
                "revisar": 0, "actualizadas_1999": 0,
            },
            corrida_id="gemini-failure-resolver",
        )
        self.assertEqual(resultado["decisiones"][0]["accion"], "REVISAR")
        self.assertEqual(resultado["decisiones"][0]["norm_marca"], "ALIVER")
        self.assertEqual(resultado["decisiones"][0]["origen"], "FALLBACK_LOCAL")

    def test_preanalisis_revalida_reglas_sin_marca_y_colisiones_canonicas(self):
        class PoolCapturador(FakePool):
            def generar_json(self, prompt):
                self.prompt = prompt
                return self.respuesta

        filas_ia = [
            {"raw_marca": "ALIVER", "norm_marca": "ALIVER", "accion": "NORMALIZAR", "confianza": 0.97, "motivo": "Coincide con productos Aliver"},
            {"raw_marca": "Gum", "norm_marca": "GÜM", "accion": "NORMALIZAR", "confianza": 0.96, "motivo": "Grafía comercial"},
            {"raw_marca": "GUM", "norm_marca": "GUM", "accion": "NORMALIZAR", "confianza": 0.96, "motivo": "Grafía comercial"},
        ]
        pool = PoolCapturador(filas_ia)
        pipeline = PipelineMarcas.__new__(PipelineMarcas)
        pipeline.cancel_event = threading.Event()
        pipeline.on_evento = None
        pipeline.config = Config(batch_size_marcas=35)
        pipeline.pool = pool
        pipeline.ia = NormalizadorIAMarcas(pool)
        pipeline._global_ia_cache = {}
        productos = [
            {"marca": "ALIVER", "ean": "100", "nombre": "Crema Aliver", "cat1": "Belleza"},
            {"marca": "Gum", "ean": "200", "nombre": "Chicle Gum", "cat1": "Almacén"},
            {"marca": "GUM", "ean": "300", "nombre": "Hilo dental GUM", "cat1": "Higiene"},
        ]

        def leer_lote(tabla, cursor, cantidad):
            return productos if not cursor else []

        pipeline._leer_rango_tabla_1999 = leer_lote
        diccionario = DiccionarioMarcas([
            {"raw_marca": "ALIVER", "norm_marca": "SIN MARCA", "accion": "SIN_MARCA"},
            {"raw_marca": "Gum", "norm_marca": "GÜM", "accion": "VALIDA"},
            {"raw_marca": "GUM", "norm_marca": "GUM", "accion": "VALIDA"},
        ])
        pipeline._preanalizar_contexto_global(
            ["catalogo_completo"], diccionario, solo_diccionario=False, corrida_id="test-global"
        )

        self.assertEqual(set(pipeline._global_ia_decisions), {"ALIVER", "Gum", "GUM"})
        self.assertIn("mapeo_previo", pool.prompt)
        self.assertIn("colisión entre reglas", pool.prompt)
        self.assertIn("regla heredada SIN_MARCA", pool.prompt)

if __name__ == "__main__":
    unittest.main()

# PARCHE_GLOBAL_MARCAS_V2

import json
import re
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from core.config import Config
from core.gemini_pool import GeminiPool
from core.storage_local import StorageLocal
from core.supabase_repo import SupabaseRepo
from normalizador.diccionario import DiccionarioMarcas
from normalizador.ia_marcas import NormalizadorIAMarcas
from normalizador.reglas import (
    clave_canonica_busqueda,
    es_marca_basura,
    formato_titulo_inteligente,
    es_sentinel_sin_marca,
)


class PipelineMarcas:
    # PATCH_AUDITORIA_IDENTIDAD_V1
    # Orquesta la lectura de 1999 por cursor (keyset), resolucion en MAYUSCULAS y guardado

    def __init__(
        self,
        config: Config,
        on_evento: Optional[Callable[[str, Dict[str, Any]], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ):
        self.config = config
        self.on_evento = on_evento
        self.cancel_event = cancel_event or threading.Event()
        self.repo = SupabaseRepo(
            url_1999=config.supabase_1999_url,
            key_1999=config.supabase_1999_key,
            url_1997=config.supabase_1997_url,
            key_1997=config.supabase_1997_key,
            sync_1997=config.sync_1997_activo,
            timeout=config.supabase_timeout,
            connect_timeout=config.supabase_connect_timeout,
            reintentos=config.supabase_reintentos,
            lote_update=config.supabase_lote_update,
            on_evento=self.on_evento,
            cancel_event=self.cancel_event,
        )
        self.pool = GeminiPool(
            config.gemini_api_keys, config.gemini_models, on_evento=self.on_evento
        )
        self.ia = NormalizadorIAMarcas(self.pool, umbral_confianza=config.umbral_confianza)
        self.storage = StorageLocal(config.sqlite_path)
        cache_vencida = self.storage.limpiar_cache_decisiones_ia()
        if cache_vencida:
            print(f"[CACHE GEMINI] Eliminadas {cache_vencida} decisiones vencidas.")
        self.estado_barrido_path = Path(config.sqlite_path).parent / "estado_barrido_completo.json"
        self._global_ia_decisions = {}
        self._global_revalidation_pending = set()
        self._global_generic_decisions = {}
        self._global_conflictos_ean = {}
        self._global_ean_counts_by_table = {}

    def _emitir(self, tipo: str, datos: Dict[str, Any]) -> None:
        if self.on_evento:
            self.on_evento(tipo, datos)

    def _log(self, msg: str, nivel: str = "INFO") -> None:
        print(msg)
        self._emitir("log", {"mensaje": msg, "nivel": nivel})

    def _identidad_barrido(self, tablas: List[str]) -> str:
        import hashlib
        url = str(getattr(self.config, "supabase_1999_url", "") or "").strip().rstrip("/")
        base = json.dumps(
            {"url": url, "tablas": list(tablas), "cursor_version": 2},
            ensure_ascii=False,
            sort_keys=True,
        )
        return hashlib.sha256(base.encode("utf-8")).hexdigest()

    def _nuevo_estado_barrido(
        self,
        tablas: Optional[List[str]] = None,
        conservar: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        previo = conservar or {}
        tablas = list(tablas or ["catalogo_completo", "productos_validos"])
        return {
            "version": 2,
            "identidad_barrido": self._identidad_barrido(tablas),
            "tablas_barrido": tablas,
            "tabla_idx": 0,
            "offset": 0,
            "ultimo_ean": "",
            "vueltas_completadas": int(previo.get("vueltas_completadas", 0) or 0),
            "total_productos_leidos": int(previo.get("total_productos_leidos", 0) or 0),
            "total_filas_actualizadas_1999": int(previo.get("total_filas_actualizadas_1999", 0) or 0),
            "total_reglas_nuevas": int(previo.get("total_reglas_nuevas", 0) or 0),
            "ultima_actualizacion": previo.get("ultima_actualizacion"),
        }

    def cargar_estado_barrido(self) -> Dict[str, Any]:
        if not self.estado_barrido_path.exists():
            return self._nuevo_estado_barrido()
        try:
            data = json.loads(self.estado_barrido_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise RuntimeError(
                f"El checkpoint de barrido está dañado: {self.estado_barrido_path}. "
                "No se reinició automáticamente para evitar perder el progreso; renombrá el archivo para iniciar desde cero."
            ) from exc
        if not isinstance(data, dict):
            raise RuntimeError(
                f"Formato de checkpoint inválido en {self.estado_barrido_path}; se requiere un objeto JSON."
            )
        try:
            data["tabla_idx"] = int(data.get("tabla_idx", 0))
            data["offset"] = int(data.get("offset", 0))
            if data["tabla_idx"] < 0 or data["offset"] < 0:
                raise ValueError("valores negativos")
            data.setdefault("ultimo_ean", "")
            if not isinstance(data["ultimo_ean"], str):
                raise ValueError("cursor no textual")
        except (TypeError, ValueError) as exc:
            raise RuntimeError(
                f"Los campos del checkpoint son inválidos en {self.estado_barrido_path}; no se avanzó el cursor."
            ) from exc
        return data

    def guardar_estado_barrido(self, estado: Dict[str, Any]) -> None:
        self.estado_barrido_path.parent.mkdir(parents=True, exist_ok=True)
        estado["ultima_actualizacion"] = datetime.now(timezone.utc).isoformat()
        temporal = self.estado_barrido_path.with_name(
            self.estado_barrido_path.name + ".tmp"
        )
        try:
            temporal.write_text(
                json.dumps(estado, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            temporal.replace(self.estado_barrido_path)
        finally:
            if temporal.exists():
                temporal.unlink(missing_ok=True)
        self._emitir("progreso_barrido", dict(estado))

    def reiniciar_estado_barrido(
        self, tablas: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        estado = self._nuevo_estado_barrido(tablas)
        self.guardar_estado_barrido(estado)
        return estado

    def _validar_ean_para_barrido(self, tablas: List[str]) -> None:
        """Valida la clave de cursor correcta: EAN en catálogo y PK compuesta en válidos."""
        for tabla in tablas:
            if tabla == "productos_validos":
                # EAN es nullable y no es clave única aquí. Se recorre por (store_url, product_id).
                continue
            if tabla != "catalogo_completo":
                raise ValueError(f"Tabla no soportada en barrido: {tabla}")
            endpoint = f"{self.repo.url_1999}/rest/v1/{tabla}"
            for filtro, etiqueta in (("is.null", "NULL"), ("eq.", "vacío")):
                resp = self.repo._request_con_reintento(
                    "GET", endpoint, headers=self.repo._headers(self.repo.key_1999),
                    params={"select": "ean", "ean": filtro, "limit": "1"},
                )
                if resp.json():
                    raise RuntimeError(
                        f"No se inicia el barrido completo de {tabla}: hay EAN {etiqueta}. "
                        "Corregí esos registros antes de usar el cursor EAN."
                    )

    def _consultar_grupo_ean_completo_1999(
        self, tabla: str, ean: str, pagina: int = 500
    ) -> List[Dict[str, Any]]:
        """Lee todas las filas de un EAN, incluso si exceden una página PostgREST."""
        endpoint = f"{self.repo.url_1999}/rest/v1/{tabla}"
        filas: List[Dict[str, Any]] = []
        inicio = 0
        while not self.cancel_event.is_set():
            headers = self.repo._headers(self.repo.key_1999)
            headers["Range-Unit"] = "items"
            headers["Range"] = f"{inicio}-{inicio + pagina - 1}"
            resp = self.repo._request_con_reintento(
                "GET",
                endpoint,
                headers=headers,
                params={
                    "select": "ean,nombre,marca,cat1,cat2,cat3",
                    "ean": f"eq.{ean}",
                    "order": "ean.asc,nombre.asc,marca.asc,cat1.asc,cat2.asc",
                },
            )
            lote = resp.json()
            if not lote:
                break
            filas.extend(lote)
            if len(lote) < pagina:
                break
            inicio += pagina
        return filas

    def _leer_rango_tabla_1999(
        self, tabla: str, ultimo_ean: str, cantidad: int
    ) -> List[Dict[str, Any]]:
        """Cursor seguro: EAN para catálogo y PK compuesta para productos_validos."""
        import json
        if tabla not in ("catalogo_completo", "productos_validos"):
            raise ValueError(f"Tabla no soportada en 1999: {tabla}")
        if cantidad <= 0:
            return []
        endpoint = f"{self.repo.url_1999}/rest/v1/{tabla}"
        filas: List[Dict[str, Any]] = []
        paso = min(500, cantidad)
        if tabla == "productos_validos":
            cursor_url = cursor_id = ""
            if ultimo_ean:
                try:
                    cursor_url, cursor_id = json.loads(ultimo_ean)
                except Exception as exc:
                    raise RuntimeError("Checkpoint de productos_validos inválido; reiniciá el barrido.") from exc
            while len(filas) < cantidad and not self.cancel_event.is_set():
                tam = min(paso, cantidad - len(filas))
                params = {
                    "select": "store_url,product_id,ean,nombre,marca,cat1,cat2,cat3",
                    "order": "store_url.asc,product_id.asc",
                }
                if cursor_url or cursor_id:
                    def lit(v):
                        s = str(v)
                        if re.search(r'[,():"\\\s]', s):
                            return '"' + s.replace('\\', '\\\\').replace('"', '\\"') + '"'
                        return s
                    u, p = lit(cursor_url), lit(cursor_id)
                    params["or"] = f"(store_url.gt.{u},and(store_url.eq.{u},product_id.gt.{p}))"
                headers = self.repo._headers(self.repo.key_1999)
                headers["Range-Unit"] = "items"
                headers["Range"] = f"0-{tam - 1}"
                resp = self.repo._request_con_reintento("GET", endpoint, headers=headers, params=params)
                lote = resp.json()
                if not lote: break
                filas.extend(lote)
                cursor_url = str(lote[-1].get("store_url") or "")
                cursor_id = str(lote[-1].get("product_id") or "")
                if len(lote) < tam: break
            return filas

        cursor_ean = ultimo_ean or ""
        while len(filas) < cantidad and not self.cancel_event.is_set():
            tam = min(paso, cantidad - len(filas))
            params = {"select": "ean,nombre,marca,cat1,cat2,cat3", "order": "ean.asc"}
            if cursor_ean: params["ean"] = f"gt.{cursor_ean}"
            headers = self.repo._headers(self.repo.key_1999)
            headers["Range-Unit"] = "items"
            headers["Range"] = f"0-{tam - 1}"
            resp = self.repo._request_con_reintento("GET", endpoint, headers=headers, params=params)
            lote = resp.json()
            if not lote: break
            nuevo = str(lote[-1].get("ean") or "").strip()
            if not nuevo or nuevo == cursor_ean:
                raise RuntimeError(f"Cursor EAN sin progreso en {tabla}: {nuevo!r}")
            # Completa el último grupo para no cortar duplicados de EAN en los mocks
            # o en una eventual evolución de la clave del catálogo.
            filas.extend(x for x in lote if str(x.get("ean") or "").strip() != nuevo)
            grupo = self._consultar_grupo_ean_completo_1999(tabla, nuevo, pagina=paso)
            if self.cancel_event.is_set(): break
            filas.extend(grupo)
            cursor_ean = nuevo
            if len(lote) < tam: break
        return filas

    def _agrupar_marcas_cruda(
        self, productos: List[Dict[str, Any]]
    ) -> Dict[tuple[str, str], Dict[str, Any]]:
        """Agrupa marcas y conserva más evidencia, sin depender de una categoría dominante."""
        grupos: Dict[tuple[str, str], Dict[str, Any]] = {}
        for prod in productos:
            raw = prod.get("marca")
            if raw is None:
                clave, visible = ("NULL", ""), "(NULL)"
            else:
                texto = str(raw)
                if texto.strip(): clave, visible = ("TEXT", texto), texto
                else: clave, visible = ("EMPTY", texto), "(VACIO)"
            grupo = grupos.setdefault(clave, {
                "raw_marca": visible, "raw_db": raw, "productos_afectados": 0,
                "_eans": set(), "_sin_ean": set(), "_muestras": {},
                "categorias": Counter(),
            })
            grupo["productos_afectados"] += 1
            nombre = str(prod.get("nombre") or "").strip()
            ean = str(prod.get("ean") or "").strip()
            if ean: grupo["_eans"].add(ean)
            else:
                grupo["_sin_ean"].add((str(prod.get("_tabla_origen") or ""), nombre,
                                       str(prod.get("cat1") or ""), str(prod.get("cat2") or "")))
            if nombre:
                import hashlib
                digest = hashlib.sha1(nombre.encode("utf-8", errors="replace")).hexdigest()
                muestras = grupo["_muestras"]
                if digest not in muestras and (len(muestras) < 20 or digest < max(muestras)):
                    muestras[digest] = nombre[:220]
                    if len(muestras) > 20: muestras.pop(max(muestras))
            c1, c2, c3 = (str(prod.get(k) or "").strip() for k in ("cat1", "cat2", "cat3"))
            etiqueta = " > ".join(x for x in (c1, c2, c3) if x)
            if etiqueta: grupo["categorias"][etiqueta] += 1
        for grupo in grupos.values():
            grupo["productos_unicos"] = len(grupo.pop("_eans")) + len(grupo.pop("_sin_ean"))
            grupo["registros_analizados"] = grupo["productos_afectados"]
            grupo["ejemplos"] = list(grupo.pop("_muestras").values())
            grupo["distribucion_categorias"] = [
                {"categoria": k, "filas": v} for k, v in grupo["categorias"].most_common(10)
            ]
            grupo["categoria"] = grupo["categorias"].most_common(1)[0][0] if grupo["categorias"] else ""
        return grupos

    @staticmethod

    def _texto_comparable_auditoria(valor: Any) -> str:
        """Normaliza texto para un indicador de presencia literal, no de identidad."""
        import unicodedata
        import re
        texto = unicodedata.normalize("NFKD", str(valor or ""))
        texto = "".join(ch for ch in texto if not unicodedata.combining(ch))
        return " ".join(re.sub(r"[^A-Za-z0-9]+", " ", texto).upper().split())

    def _construir_auditoria_productos(
        self, productos: List[Dict[str, Any]], decisiones: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Expande decisiones a filas e identifica EAN repetidos/inconsistentes."""
        por_raw = {d.get("raw_db"): d for d in decisiones}
        por_ean: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        por_tabla_ean: Counter = Counter()

        for prod in productos:
            ean = str(prod.get("ean") or "").strip()
            if not ean:
                continue
            raw = prod.get("marca")
            dec = por_raw.get(raw, {})
            accion = str(dec.get("accion", "REVISAR")).upper()
            # REVISAR no cambia el valor actual: a efectos de identidad conserva raw.
            if accion == "REVISAR":
                marca_efectiva = "(NULL)" if raw is None else ("(VACIO)" if not str(raw).strip() else str(raw))
            else:
                marca_efectiva = str(dec.get("norm_marca") or "")
            entrada = {
                "tabla": str(prod.get("_tabla_origen") or ""),
                "marca": marca_efectiva,
                "clave": clave_canonica_busqueda(marca_efectiva),
                "accion": accion,
            }
            por_ean[ean].append(entrada)
            por_tabla_ean[(entrada["tabla"], ean)] += 1

        conflicto_por_ean: Dict[str, str] = {}
        for ean, ocurrencias in por_ean.items():
            claves = {o["clave"] for o in ocurrencias if o["clave"]}
            if len(claves) > 1:
                detalle = sorted({f"{o['tabla']}: {o['marca']}" for o in ocurrencias})
                conflicto_por_ean[ean] = " | ".join(detalle)

        filas: List[Dict[str, Any]] = []
        for prod in productos:
            raw = prod.get("marca")
            dec = por_raw.get(raw)
            if not dec:
                continue
            titulo = str(prod.get("nombre") or "")
            destino = str(dec.get("norm_marca") or "")
            titulo_norm = self._texto_comparable_auditoria(titulo)
            destino_norm = self._texto_comparable_auditoria(destino)
            if dec.get("accion") == "SIN_MARCA" or destino_norm in ("", "SIN MARCA"):
                presencia = "NO_APLICA_SIN_MARCA"
            elif destino_norm and f" {destino_norm} " in f" {titulo_norm} ":
                presencia = "MENCIONA_DESTINO_EN_TITULO"
            else:
                presencia = "NO_MENCIONA_DESTINO_EN_TITULO"

            ean = str(prod.get("ean") or "").strip()
            tabla = str(prod.get("_tabla_origen") or "")
            cantidad_ean = max(len(por_ean.get(ean, [])), getattr(self, "_global_ean_counts_by_table", {}).get(tabla, {}).get(ean, 0)) if ean else 0
            conflicto_global = getattr(self, "_global_conflictos_ean", {}).get(ean, "") if ean else ""
            filas.append({
                "tabla_origen": tabla,
                "ean": ean,
                "raw_marca": "(NULL)" if raw is None else ("(VACIO)" if not str(raw).strip() else str(raw)),
                "nombre_producto": titulo,
                "cat1": prod.get("cat1", ""),
                "cat2": prod.get("cat2", ""),
                "norm_marca": destino,
                "accion": dec.get("accion", ""),
                "origen": dec.get("origen", ""),
                "confianza": dec.get("confianza", ""),
                "tipo_confianza": dec.get("tipo_confianza", ""),
                "productos_afectados_grupo": dec.get("productos_afectados", 0),
                "productos_unicos_grupo": dec.get("productos_unicos", dec.get("productos_afectados", 0)),
                "registros_analizados_grupo": dec.get("registros_analizados", dec.get("productos_afectados", 0)),
                "titulo_menciona_destino": presencia,
                "motivo_grupo": dec.get("motivo", ""),
                "ean_duplicado_en_tabla": "SI" if ean and max(por_tabla_ean[(tabla, ean)], getattr(self, "_global_ean_counts_by_table", {}).get(tabla, {}).get(ean, 0)) > 1 else "NO",
                "cantidad_registros_ean": cantidad_ean,
                "conflicto_marca_ean": "SI" if (ean in conflicto_por_ean or bool(conflicto_global)) else "NO",
                "detalle_conflicto_ean": conflicto_global or conflicto_por_ean.get(ean, ""),
                "aplicado_nube": dec.get("aplicado_nube", False),
            })
        return filas

    @staticmethod
    def _resumir_integridad_ean(auditoria_productos: List[Dict[str, Any]]) -> Dict[str, int]:
        eanes = {str(f.get("ean") or "").strip() for f in auditoria_productos if str(f.get("ean") or "").strip()}
        duplicados = {
            (str(f.get("tabla_origen") or ""), str(f.get("ean") or ""))
            for f in auditoria_productos if f.get("ean_duplicado_en_tabla") == "SI"
        }
        conflictos = {
            str(f.get("ean") or "") for f in auditoria_productos
            if f.get("conflicto_marca_ean") == "SI" and str(f.get("ean") or "").strip()
        }
        # El exceso se calcula una sola vez por par tabla/EAN.
        conteos: Counter = Counter(
            (str(f.get("tabla_origen") or ""), str(f.get("ean") or ""))
            for f in auditoria_productos if str(f.get("ean") or "").strip()
        )
        filas_extra = sum(n - 1 for n in conteos.values() if n > 1)
        return {
            "filas_auditadas": len(auditoria_productos),
            "ean_unicos": len(eanes),
            "ean_duplicados_en_tabla": len(duplicados),
            "filas_excedentes_por_ean_duplicado": filas_extra,
            "ean_con_conflicto_de_marca": len(conflictos),
        }

    def _resolver_productos(
        self,
        productos: List[Dict[str, Any]],
        diccionario: DiccionarioMarcas,
        tablas_update: List[str],
        apply: bool,
        solo_diccionario: bool,
        kpis: Dict[str, int],
        corrida_id: str,
        pct_inicio: float = 20.0,
        pct_fin: float = 95.0,
    ) -> Dict[str, Any]:
        # PATCH_SEGURIDAD_NORMALIZACION_V1
        # BLOQUEO INTENCIONAL DE ESCRITURAS REALES.
        # El actualizador vigente opera por raw_marca agrupada
        # y EAN, no por una PK única de producto garantizada.
        # Una decisión calculada sobre un lote podría alcanzar
        # productos que no fueron inspeccionados individualmente.
        # No quitar este bloqueo hasta implementar actualización
        # por PK, marca original inmutable y auditoría por producto.
        if apply:
            raise RuntimeError(
                "APPLY bloqueado por seguridad: falta actualización individual por PK única de producto. Ejecutá DRY-RUN. No se realizó ninguna escritura en Supabase."
            )

        grupos = self._agrupar_marcas_cruda(productos)
        kpis["escaneados"] += len(productos)
        kpis["distintas"] += len(grupos)
        self._emitir("kpis", dict(kpis))

        decisiones: List[Dict[str, Any]] = []
        pendientes_ia: List[Dict[str, Any]] = []
        nuevas_reglas_mapeo: List[Dict[str, Any]] = []
        errores_actualizacion_supabase: List[Dict[str, str]] = []

        def _registrar_decision(dec: Dict[str, Any]) -> None:
            # PATCH_AUDITORIA_IDENTIDAD_V1
            raw_original = dec.get("raw_db", dec.get("raw_marca"))
            raw_generico = raw_original is None or not str(raw_original).strip() or es_marca_basura(str(raw_original))
            if es_sentinel_sin_marca(dec.get("norm_marca")) and not raw_generico:
                dec["accion"] = "REVISAR"
                dec["norm_marca"] = str(dec.get("raw_marca") or "").strip().upper()
                dec["motivo"] = (
                    "Protección: se bloqueó convertir una etiqueta aparentemente comercial a SIN MARCA. "
                    + str(dec.get("motivo", ""))
                ).strip()
            else:
                if es_sentinel_sin_marca(dec.get("norm_marca")):
                    dec["norm_marca"] = "SIN MARCA"
                    if raw_generico:
                        dec["accion"] = "SIN_MARCA"
                else:
                    dec["norm_marca"] = str(dec["norm_marca"]).strip().upper()

            # La confianza cambia de significado según el origen.
            tipos = {
                "DICCIONARIO_1999": "COINCIDENCIA_REGLA",
                "INFERENCIA_NOMBRE": "CONSENSO_EJEMPLOS",
                "REGLA_BASURA_LOCAL": "REGLA_LOCAL",
                "REGLA_LOCAL": "HEURISTICA_LOCAL",
                "REGLA_AMBIGUA_LOCAL": "HEURISTICA_LOCAL",
                "GEMINI_IA": "AUTOEVALUACION_IA",
                "FALLBACK_LOCAL": "FALLBACK_LOCAL",
            }
            dec["tipo_confianza"] = tipos.get(str(dec.get("origen", "")), "NO_CALIBRADA")
            decisiones.append(dec)
            if dec["origen"] in ("DICCIONARIO_1999", "INFERENCIA_NOMBRE", "REGLA_LOCAL", "REGLA_BASURA_LOCAL"):
                kpis["diccionario"] += 1
            elif dec["origen"] in ("GEMINI_IA", "FALLBACK_LOCAL"):
                kpis["ia"] += 1
            if dec["accion"] in ("REVISAR", "SIN_MARCA"):
                kpis["revisar"] += 1
            self._emitir("decision", dec)
            self._emitir("kpis", dict(kpis))

        for _clave_grupo, info in sorted(
            grupos.items(), key=lambda x: x[1]["productos_unicos"], reverse=True
        ):
            raw_clave = str(info["raw_marca"])
            if self.cancel_event.is_set():
                break

            raw_db = info.get("raw_db")
            es_valor_vacio = raw_db is None or not str(raw_db).strip()
            es_basura = es_valor_vacio or es_marca_basura(str(info["raw_marca"]))

            if not es_basura:
                hit = diccionario.buscar_en_diccionario(raw_clave)
                if hit:
                    meta_global = getattr(self, "_global_ia_decisions", {}).get(raw_clave)
                    if (
                        raw_clave in getattr(self, "_global_revalidation_pending", set())
                        and not meta_global
                    ):
                        _registrar_decision(
                            {
                                "raw_marca": raw_clave,
                                "raw_db": info["raw_db"],
                                "norm_marca": raw_clave.strip().upper(),
                                "accion": "REVISAR",
                                "origen": "FALLBACK_LOCAL",
                                "confianza": 0.0,
                                "motivo": (
                                    "Regla histórica sospechosa sin revalidar: Gemini no está disponible "
                                    "o falló en esta corrida. Se conserva la marca original."
                                ),
                                "productos_afectados": info["productos_afectados"],
                                "productos_unicos": info["productos_unicos"],
                                "registros_analizados": info["registros_analizados"],
                                "ejemplos": info["ejemplos"],
                            }
                        )
                        continue

                    # El modo muestra también da a Gemini la oportunidad de corregir
                    # reglas sospechosas con el contexto limitado que se leyó.
                    if not meta_global:
                        motivos = self._motivos_revalidacion_regla(
                            raw_clave,
                            hit,
                            bool(
                                clave_canonica_busqueda(raw_clave)
                                and clave_canonica_busqueda(raw_clave) in diccionario.conflictos_clave
                            ),
                        )
                        if motivos:
                            pool = getattr(self, "pool", None)
                            ia = getattr(self, "ia", None)
                            if (
                                not solo_diccionario
                                and pool is not None
                                and getattr(pool, "disponible", False)
                                and ia is not None
                            ):
                                candidato = dict(info)
                                candidato["mapeo_previo"] = {
                                    "norm_marca": str(hit.get("norm_marca") or ""),
                                    "accion": str(hit.get("accion") or ""),
                                }
                                candidato["motivos_revalidacion"] = motivos
                                pendientes_ia.append(candidato)
                            else:
                                _registrar_decision(
                                    {
                                        "raw_marca": raw_clave,
                                        "raw_db": info["raw_db"],
                                        "norm_marca": raw_clave.strip().upper(),
                                        "accion": "REVISAR",
                                        "origen": "FALLBACK_LOCAL",
                                        "confianza": 0.0,
                                        "motivo": (
                                            "Regla histórica sospechosa sin Gemini disponible o en modo "
                                            "solo-diccionario; se conserva la marca original. "
                                            + "; ".join(motivos)
                                        ),
                                        "productos_afectados": info["productos_afectados"],
                                        "productos_unicos": info["productos_unicos"],
                                        "registros_analizados": info["registros_analizados"],
                                        "ejemplos": info["ejemplos"],
                                    }
                                )
                            continue

                    regla_decision = meta_global or hit
                    accion_dic = str(regla_decision.get("accion", "REVISAR")).upper()
                    norm_upper = str(regla_decision.get("norm_marca") or hit.get("norm_marca") or raw_clave).strip().upper()
                    if accion_dic == "SIN_MARCA" and not es_marca_basura(raw_clave):
                        # Protege también las reglas heredadas: la política de IA no alcanza
                        # si una regla SIN_MARCA anterior quedó persistida en Supabase.
                        _registrar_decision(
                            {
                                "raw_marca": raw_clave,
                                "raw_db": info["raw_db"],
                                "norm_marca": raw_clave.strip().upper(),
                                "accion": "REVISAR",
                                "origen": "DICCIONARIO_1999",
                                "confianza": 0.0,
                                "motivo": "Protección: regla heredada SIN_MARCA aplicada a una etiqueta aparentemente comercial; requiere validación humana.",
                                "productos_afectados": info["productos_afectados"],
                            "productos_unicos": info["productos_unicos"],
                            "registros_analizados": info["registros_analizados"],
                                "ejemplos": info["ejemplos"],
                            }
                        )
                        continue

                    _registrar_decision(
                        {
                            "raw_marca": raw_clave,
                            "raw_db": info["raw_db"],
                            "norm_marca": norm_upper,
                            "accion": accion_dic,
                            "origen": str(meta_global.get("origen", "GEMINI_IA")) if meta_global else "DICCIONARIO_1999",
                            "confianza": meta_global.get("confianza", 1.0) if meta_global else 1.0,
                            "motivo": meta_global.get("motivo", "") if meta_global else "Coincidencia en mapeo_marcas / semilla canónica",
                            "productos_afectados": info["productos_afectados"],
                            "productos_unicos": info["productos_unicos"],
                            "registros_analizados": info["registros_analizados"],
                            "ejemplos": info["ejemplos"],
                        }
                    )
                    # _registrar_decision puede transformar NORMALIZAR -> REVISAR
                    # cuando el destino es el sentinel SIN MARCA para una marca real.
                    decision_saneada = decisiones[-1]
                    accion_dic = str(decision_saneada.get("accion") or "REVISAR").upper()
                    norm_upper = str(decision_saneada.get("norm_marca") or raw_clave).strip().upper()
                    regla_previa = diccionario.exacto.get(raw_clave)
                    # Las decisiones de Gemini calculadas en el preanálisis global
                    # deben persistirse aunque ya estén en el diccionario de memoria.
                    if (
                        accion_dic in ("NORMALIZAR", "MANTENER", "VALIDA", "SIN_MARCA")
                        and (
                            meta_global
                            or not regla_previa
                            or str(regla_previa.get("norm_marca") or "").strip().upper() != norm_upper
                        )
                    ):
                        nuevas_reglas_mapeo.append(
                            {
                                "raw_marca": raw_clave,
                                "norm_marca": norm_upper,
                                "accion": accion_dic,
                                "origen": "GEMINI_IA" if meta_global else "DICCIONARIO_1999",
                                "confianza": float(meta_global.get("confianza", 1.0)) if meta_global else 1.0,
                                "motivo": str(meta_global.get("motivo", "")) if meta_global else "Coincidencia histórica del diccionario",
                                "productos_afectados": info["productos_afectados"],
                                "productos_unicos": info["productos_unicos"],
                                "registros_analizados": info["registros_analizados"],
                                "ejemplos": list(info["ejemplos"]),
                                "mapeo_previo": dict(meta_global.get("mapeo_previo") or {}) if meta_global else {},
                                "motivos_revalidacion": list(meta_global.get("motivos_revalidacion") or []),
                            }
                        )
                    continue

            if es_basura:
                clave_generica = ("NULL", "") if raw_db is None else (("EMPTY", str(raw_db)) if not str(raw_db).strip() else ("TEXT", str(raw_db)))
                if clave_generica in getattr(self, "_global_generic_decisions", {}):
                    inferida = getattr(self, "_global_generic_decisions", {})[clave_generica]
                else:
                    inferida = diccionario.inferir_desde_ejemplos(info["ejemplos"])
                if inferida:
                    norm_upper = inferida.strip().upper()
                    _registrar_decision(
                        {
                            "raw_marca": raw_clave,
                            "raw_db": info["raw_db"],
                            "norm_marca": norm_upper,
                            "accion": "NORMALIZAR",
                            "origen": "INFERENCIA_NOMBRE",
                            "confianza": 0.90,
                            "motivo": f"Marca inferida desde título del producto ({norm_upper})",
                            "productos_afectados": info["productos_afectados"],
                            "productos_unicos": info["productos_unicos"],
                            "registros_analizados": info["registros_analizados"],
                            "ejemplos": info["ejemplos"],
                        }
                    )
                else:
                    _registrar_decision(
                        {
                            "raw_marca": raw_clave,
                            "raw_db": info["raw_db"],
                            "norm_marca": "SIN MARCA",
                            "accion": "SIN_MARCA",
                            "origen": "REGLA_BASURA_LOCAL",
                            "confianza": 1.0,
                            "motivo": "Etiqueta genérica / sector interno normalizado a SIN MARCA",
                            "productos_afectados": info["productos_afectados"],
                            "productos_unicos": info["productos_unicos"],
                            "registros_analizados": info["registros_analizados"],
                            "ejemplos": info["ejemplos"],
                        }
                    )
                continue

            if solo_diccionario or not self.pool.disponible:
                sugerida = formato_titulo_inteligente(raw_clave).upper()
                _registrar_decision(
                    {
                        "raw_marca": raw_clave,
                        "raw_db": info["raw_db"],
                        "norm_marca": sugerida,
                        "accion": "REVISAR",
                        "origen": "REGLA_LOCAL",
                        "confianza": 0.70,
                        "motivo": "Modo solo-diccionario (sin consulta IA)",
                        "productos_afectados": info["productos_afectados"],
                        "productos_unicos": info["productos_unicos"],
                        "registros_analizados": info["registros_analizados"],
                        "ejemplos": info["ejemplos"],
                    }
                )
            else:
                pendientes_ia.append(info)

        if pendientes_ia and not self.cancel_event.is_set():
            total_lotes = max(
                1,
                (len(pendientes_ia) + self.config.batch_size_marcas - 1) // self.config.batch_size_marcas,
            )
            self._log(
                f"Consultando Gemini IA: {len(pendientes_ia)} marcas nuevas en {total_lotes} lote(s) "
                f"(pool de {len(self.config.gemini_api_keys)} API keys)..."
            )
            mapa_raw_db = {p["raw_marca"]: p["raw_db"] for p in pendientes_ia}
            rango_pct = (pct_fin - pct_inicio) * 0.55

            gemini_suspendido = False

            def registrar_fallback_muestra(candidatos, detalle_error: str) -> None:
                for candidato in candidatos:
                    raw_fallida = str(candidato["raw_marca"])
                    _registrar_decision(
                        {
                            "raw_marca": raw_fallida,
                            "raw_db": candidato.get("raw_db"),
                            "norm_marca": raw_fallida.strip().upper(),
                            "accion": "REVISAR",
                            "origen": "FALLBACK_LOCAL",
                            "confianza": 0.0,
                            "motivo": (
                                "No se pudo consultar Gemini en esta corrida; se conserva la marca original. "
                                + detalle_error
                            ),
                            "productos_afectados": candidato["productos_afectados"],
                            "productos_unicos": candidato["productos_unicos"],
                            "registros_analizados": candidato["registros_analizados"],
                            "ejemplos": candidato["ejemplos"],
                        }
                    )

            for idx_lote, i in enumerate(
                range(0, len(pendientes_ia), self.config.batch_size_marcas), start=1
            ):
                if self.cancel_event.is_set():
                    self._log("[WARN] Corrida detenida por el usuario.", "WARN")
                    break
                pct = pct_inicio + (idx_lote / total_lotes) * rango_pct
                self._emitir(
                    "estado",
                    {
                        "texto": f"Consultando Gemini IA: lote {idx_lote}/{total_lotes}...",
                        "progreso": pct,
                    },
                )

                lote_cand = pendientes_ia[i : i + self.config.batch_size_marcas]
                if gemini_suspendido:
                    registrar_fallback_muestra(
                        lote_cand,
                        "Gemini quedó suspendido tras fallar un lote anterior; se reintentará en otra corrida.",
                    )
                    continue
                try:
                    resueltos_ia = self.ia.normalizar_lote(lote_cand)
                except Exception as exc_gemini:
                    detalle = f"{type(exc_gemini).__name__}: {str(exc_gemini)[:220]}"
                    gemini_suspendido = True
                    self._log(
                        f"[MUESTRA] Falló Gemini: {detalle}. "
                        "Se suspenden las llamadas restantes y las marcas quedan en REVISAR.",
                        "WARN",
                    )
                    registrar_fallback_muestra(lote_cand, detalle)
                    continue

                for r in resueltos_ia:
                    r["raw_db"] = mapa_raw_db.get(r["raw_marca"])
                    candidato = next(
                        (c for c in lote_cand if c["raw_marca"] == r["raw_marca"]), None
                    )
                    if candidato:
                        r["mapeo_previo"] = dict(candidato.get("mapeo_previo") or {})
                        r["motivos_revalidacion"] = list(candidato.get("motivos_revalidacion") or [])
                    r["norm_marca"] = str(r["norm_marca"]).strip().upper()
                    _registrar_decision(r)

                    if (
                        r.get("raw_db") is not None
                        and bool(str(r.get("raw_db")).strip())
                        and not es_marca_basura(r["raw_marca"])
                        and r["accion"] in ("NORMALIZAR", "MANTENER", "SIN_MARCA")
                    ):
                        nuevas_reglas_mapeo.append(
                            {
                                "raw_marca": r["raw_marca"],
                                "norm_marca": r["norm_marca"],
                                "accion": r["accion"],
                                "origen": r.get("origen", "GEMINI_IA"),
                                "confianza": r.get("confianza", 0.0),
                                "motivo": r.get("motivo", ""),
                                "productos_afectados": r.get("productos_afectados", 0),
                                "productos_unicos": r.get("productos_unicos", 0),
                                "registros_analizados": r.get("registros_analizados", 0),
                                "ejemplos": list(r.get("ejemplos") or []),
                                "mapeo_previo": dict(r.get("mapeo_previo") or {}),
                                "motivos_revalidacion": list(r.get("motivos_revalidacion") or []),
                            }
                        )
                        diccionario.registrar_nueva_regla(
                            r["raw_marca"], r["norm_marca"], r["accion"]
                        )

        reglas_guardadas = 0
        filas_actualizadas_1999 = defaultdict(int)
        filas_actualizadas_1997 = 0

        # Asegura que auditoría distinga una corrida APPLY de una decisión efectivamente aplicada.
        for decision in decisiones:
            decision["aplicado_nube"] = False
            decision["error_aplicacion"] = ""

        if apply and not self.cancel_event.is_set():
            if nuevas_reglas_mapeo:
                reglas_guardadas = self.repo.upsert_mapeo_marcas(nuevas_reglas_mapeo)
                self._log(
                    f"Reglas guardadas en 1999.mapeo_marcas: +{reglas_guardadas}", "OK"
                )

            pendientes_update = []
            for decision in decisiones:
                if decision["accion"] not in ("NORMALIZAR", "SIN_MARCA", "MANTENER", "VALIDA"):
                    continue
                raw_db = decision.get("raw_db")
                norm = str(decision["norm_marca"]).strip().upper()
                if raw_db is not None and str(raw_db) == norm:
                    decision["aplicado_nube"] = True  # ya estaba en el valor canónico
                    continue
                pendientes_update.append((decision, raw_db, norm))

            total_upd = len(pendientes_update)
            if total_upd > 0:
                self._log(
                    f"Aplicando actualizaciones en Supabase 1999: {total_upd} marcas distintas..."
                )

            for idx_u, (decision, raw_db, norm) in enumerate(pendientes_update, start=1):
                if self.cancel_event.is_set():
                    self._log("[WARN] Detención solicitada durante escritura en Supabase.", "WARN")
                    break

                etiqueta_raw = decision.get("raw_marca", "(NULL)")
                self._emitir(
                    "estado",
                    {
                        "texto": f"Actualizando Supabase [{idx_u}/{total_upd}]: {etiqueta_raw!r} -> {norm}",
                        "progreso": pct_inicio + (pct_fin - pct_inicio) * (0.55 + 0.45 * (idx_u / max(1, total_upd))),
                    },
                )

                try:
                    editadas_marca = 0
                    for tabla in tablas_update:
                        cantidad = self.repo.actualizar_marca_en_tabla_1999(tabla, raw_db, norm)
                        filas_actualizadas_1999[tabla] += cantidad
                        kpis["actualizadas_1999"] += cantidad
                        editadas_marca += cantidad

                    if self.config.sync_1997_activo:
                        filas_actualizadas_1997 += self.repo.sincronizar_marca_norm_1997(
                            raw_db, norm
                        )

                    decision["aplicado_nube"] = True
                    self._emitir("kpis", dict(kpis))
                    self._log(
                        f"[{idx_u}/{total_upd}] {etiqueta_raw!r} -> {norm}: {editadas_marca} filas actualizadas.",
                        "OK",
                    )
                except Exception as exc_upd:
                    detalle_error = f"{type(exc_upd).__name__}: {str(exc_upd)[:350]}"
                    decision["error_aplicacion"] = detalle_error
                    errores_actualizacion_supabase.append(
                        {"raw_marca": str(etiqueta_raw), "error": detalle_error}
                    )
                    self._log(
                        f"[{idx_u}/{total_upd}] Error aplicando {etiqueta_raw!r} -> {norm}: {detalle_error}",
                        "ERROR",
                    )

        auditoria_productos = self._construir_auditoria_productos(productos, decisiones)

        # Los conflictos EAN se conservan como alertas por registro.
        # No se degrada toda una marca por una colisión puntual ni por no aparecer
        # literalmente en el título: esas señales no prueban una sustitución de identidad.
        conflictos_globales = sum(1 for f in auditoria_productos if f.get("conflicto_marca_ean") == "SI")
        if conflictos_globales:
            self._log(
                f"[AUDITORÍA] {conflictos_globales} filas asociadas a EAN con marcas distintas; "
                "se mantienen como alertas, sin bloquear la decisión de toda la marca.", "WARN"
            )

        integridad_ean = self._resumir_integridad_ean(auditoria_productos)

        # Los reportes se escriben primero y de forma atómica: aun si SQLite falla,
        # no queda una salida anterior aparentando ser la corrida recién ejecutada.
        rutas = self.storage.exportar_reportes(
            decisiones,
            auditoria_productos=auditoria_productos,
            corrida_id=corrida_id,
            reglas_preparadas_mapeo_marcas=nuevas_reglas_mapeo,
        )
        error_auditoria_sqlite = ""
        try:
            self.storage.registrar_corrida(corrida_id, decisiones, aplicado_nube=apply)
        except Exception as exc_auditoria:
            error_auditoria_sqlite = f"{type(exc_auditoria).__name__}: {exc_auditoria}"
            self._log(
                f"[ERROR] Reportes guardados, pero falló la persistencia de auditoría SQLite: "
                f"{error_auditoria_sqlite}",
                "ERROR",
            )

        return {
            "decisiones": decisiones,
            "marcas_distintas": len(decisiones),
            "reglas_upsert_mapeo_marcas": reglas_guardadas,
            "reglas_preparadas_mapeo_marcas": list(nuevas_reglas_mapeo),
            "filas_actualizadas_1999": dict(filas_actualizadas_1999),
            "total_filas_bloque_1999": sum(filas_actualizadas_1999.values()),
            "filas_actualizadas_1997": filas_actualizadas_1997,
            "errores_actualizacion_supabase": errores_actualizacion_supabase,
            "reporte_csv": str(rutas["csv"]),
            "reporte_json": str(rutas["json"]),
            "reglas_propuestas_csv": str(rutas.get("reglas_propuestas_csv", "")),
            "reglas_propuestas_json": str(rutas.get("reglas_propuestas_json", "")),
            "auditoria_productos_csv": str(rutas.get("auditoria_productos_csv", "")),
            "conflictos_ean_csv": str(rutas.get("conflictos_ean_csv", "")),
            "integridad_ean": integridad_ean,
            "error_auditoria_sqlite": error_auditoria_sqlite,
        }

    def ejecutar(
        self,
        apply: bool = False,
        solo_diccionario: bool = False,
        tabla_objetivo: str = "ambas",
        limite: int = 3000,
    ) -> Dict[str, Any]:
        if apply:
            raise RuntimeError(
                "APPLY bloqueado por seguridad: falta actualización individual por PK única de producto, auditoría por producto y rollback. No se realizó ninguna escritura en Supabase."
            )
        self.config.validar_1999()
        corrida_id = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        modo_str = "APPLY (ESCRITURA REAL)" if apply else "DRY-RUN (SOLO LECTURA)"
        self._log(f"=== INICIANDO NORMALIZADOR DE MARCAS [{modo_str}] | Corrida {corrida_id} ===")
        estado_sqlite = self.storage.verificar()
        self._log(
            f"[LOCAL] SQLite: {estado_sqlite['sqlite_path']} | "
            f"tabla {estado_sqlite['tabla']}: {'OK' if estado_sqlite['tabla_ok'] else 'ERROR'} | "
            f"registros históricos: {estado_sqlite['registros']}",
            "OK" if estado_sqlite["tabla_ok"] else "ERROR",
        )
        self._emitir("estado", {"texto": "[1/4] Cargando mapeo_marcas de Supabase 1999...", "progreso": 5.0})

        filas_mapeo = self.repo.cargar_mapeo_marcas()
        diccionario = DiccionarioMarcas(filas_mapeo)
        self._log(f"[1/4] Diccionario mapeo_marcas cargado: {len(filas_mapeo)} reglas en Supabase 1999.", "OK")

        tablas = (
            ["catalogo_completo", "productos_validos"]
            if tabla_objetivo == "ambas"
            else [tabla_objetivo]
        )
        productos_totales: List[Dict[str, Any]] = []
        for idx_t, t in enumerate(tablas):
            if self.cancel_event.is_set():
                break
            self._emitir("estado", {"texto": f"[2/4] Leyendo 1999.{t}...", "progreso": 12.0 + idx_t * 8.0})
            lote = self.repo.obtener_productos_1999(t, limite=limite)
            for producto in lote:
                producto["_tabla_origen"] = t
            self._log(f"[2/4] Leídos {len(lote)} productos de 1999.{t}")
            productos_totales.extend(lote)

        kpis = {
            "escaneados": 0,
            "distintas": 0,
            "diccionario": 0,
            "ia": 0,
            "revisar": 0,
            "actualizadas_1999": 0,
        }
        res_bloque = self._resolver_productos(
            productos=productos_totales,
            diccionario=diccionario,
            tablas_update=tablas,
            apply=apply,
            solo_diccionario=solo_diccionario,
            kpis=kpis,
            corrida_id=corrida_id,
            pct_inicio=30.0,
            pct_fin=92.0,
        )
        if not apply:
            self._log("[4/4] Modo DRY-RUN: no se escribieron cambios en Supabase.")

        self._emitir("estado", {"texto": "Corrida finalizada.", "progreso": 100.0})
        resumen = {
            "corrida_id": corrida_id,
            "modo": modo_str,
            "productos_escaneados": len(productos_totales),
            "marcas_distintas": res_bloque["marcas_distintas"],
            "reglas_upsert_mapeo_marcas": res_bloque["reglas_upsert_mapeo_marcas"],
            "reglas_preparadas_mapeo_marcas": len(res_bloque.get("reglas_preparadas_mapeo_marcas", [])),
            "filas_actualizadas_1999": res_bloque["filas_actualizadas_1999"],
            "filas_actualizadas_1997": res_bloque["filas_actualizadas_1997"],
            "llamadas_gemini_ok": self.pool.llamadas_exitosas,
            "errores_actualizacion_supabase": res_bloque["errores_actualizacion_supabase"],
            "errores_actualizacion_supabase_total": len(res_bloque["errores_actualizacion_supabase"]),
            "metricas_supabase": dict(self.repo.metricas),
            "reporte_csv": res_bloque["reporte_csv"],
            "reporte_json": res_bloque["reporte_json"],
            "reglas_propuestas_csv": res_bloque.get("reglas_propuestas_csv", ""),
            "reglas_propuestas_json": res_bloque.get("reglas_propuestas_json", ""),
            "auditoria_productos_csv": res_bloque.get("auditoria_productos_csv", ""),
            "conflictos_ean_csv": res_bloque.get("conflictos_ean_csv", ""),
            "integridad_ean": res_bloque.get("integridad_ean", {}),
            "error_auditoria_sqlite": res_bloque.get("error_auditoria_sqlite", ""),
        }
        self._emitir("fin_corrida", {"resumen": resumen})
        return resumen

    @staticmethod
    def _motivos_revalidacion_regla(
        raw_marca: str, regla_previa: Optional[Dict[str, str]], conflicto_canonico: bool
    ) -> List[str]:
        """Identifica reglas heredadas sospechosas para que Gemini las reevalúe con productos."""
        motivos: List[str] = []
        raw = str(raw_marca or "").strip()
        accion = str((regla_previa or {}).get("accion", "")).upper()
        if regla_previa and accion == "SIN_MARCA" and not es_marca_basura(raw):
            motivos.append("regla heredada SIN_MARCA aplicada a una etiqueta no genérica")
        if regla_previa and accion == "REVISAR":
            motivos.append("regla histórica ya marcada REVISAR; reintentar con evidencia actual")
        if conflicto_canonico:
            motivos.append("colisión entre reglas con la misma clave canónica")
        norm_previo = str((regla_previa or {}).get("norm_marca") or "").strip()
        clave_raw = clave_canonica_busqueda(raw)
        clave_norm = clave_canonica_busqueda(norm_previo)
        if (
            regla_previa
            and accion in ("VALIDA", "NORMALIZAR", "MANTENER")
            and norm_previo
            and clave_raw
            and clave_norm
            and clave_raw != clave_norm
        ):
            motivos.append(
                "mapeo histórico cambia la identidad textual de la marca; verificar alias, submarca o fabricante"
            )
        if raw and (
            len(raw) > 80
            or re.search(r"[,;|]|\b(?:MÁS|MAS)\s+PRODUCTOS\b", raw, re.IGNORECASE)
        ):
            motivos.append("posible texto de producto mezclado en el campo marca")
        return motivos

    def _preanalizar_contexto_global(self, tablas: List[str], diccionario: DiccionarioMarcas,
                                    solo_diccionario: bool, corrida_id: str) -> None:
        """Inventaría toda la base y pide a Gemini marcas nuevas y reglas heredadas sospechosas."""
        import hashlib
        import json
        self._global_ia_decisions = {}
        self._global_revalidation_pending = set()
        self._global_generic_decisions = {}
        self._global_conflictos_ean = {}
        self._global_ean_counts_by_table = {t: {} for t in tablas}
        grupos = {}
        primer_raw_por_ean = {}
        raw_por_ean_conflictivo = {}
        self._log("[GLOBAL] Iniciando inventario completo de marcas, categorías y EAN antes de decidir...")
        for tabla in tablas:
            cursor = ""
            total = 0
            while not self.cancel_event.is_set():
                lote = self._leer_rango_tabla_1999(tabla, cursor, 2000)
                if not lote: break
                for p in lote:
                    raw = p.get("marca")
                    if raw is None: key, visible = ("NULL", ""), "(NULL)"
                    else:
                        raw_s = str(raw)
                        key, visible = (("TEXT", raw_s), raw_s) if raw_s.strip() else (("EMPTY", raw_s), "(VACIO)")
                    g = grupos.setdefault(key, {"raw_marca": visible, "raw_db": raw, "filas": 0,
                        "eans": set(), "sin_ean": set(), "muestras": {}, "categorias": Counter(),
                        "huella_productos": hashlib.sha256()})
                    g["filas"] += 1
                    nombre = str(p.get("nombre") or "").strip()
                    ean = str(p.get("ean") or "").strip()
                    if ean:
                        g["eans"].add(ean)
                        counts = self._global_ean_counts_by_table[tabla]
                        counts[ean] = counts.get(ean, 0) + 1
                        if ean not in primer_raw_por_ean:
                            primer_raw_por_ean[ean] = key
                        elif primer_raw_por_ean[ean] != key:
                            raw_por_ean_conflictivo.setdefault(ean, {primer_raw_por_ean[ean]}).add(key)
                    else:
                        g["sin_ean"].add((tabla, str(p.get("store_url") or ""), str(p.get("product_id") or ""), nombre))
                    if nombre:
                        digest = hashlib.sha1(nombre.encode("utf-8", errors="replace")).hexdigest()
                        if digest not in g["muestras"] and (len(g["muestras"]) < 20 or digest < max(g["muestras"])):
                            g["muestras"][digest] = nombre[:220]
                            if len(g["muestras"]) > 20: g["muestras"].pop(max(g["muestras"]))
                    cat = " > ".join(str(p.get(k) or "").strip() for k in ("cat1", "cat2", "cat3") if str(p.get(k) or "").strip())
                    if cat: g["categorias"][cat] += 1
                    identidad_producto = {
                        "tabla": tabla,
                        "ean": ean,
                        "store_url": str(p.get("store_url") or ""),
                        "product_id": str(p.get("product_id") or ""),
                        "nombre": nombre,
                        "categoria": cat,
                    }
                    g["huella_productos"].update(
                        json.dumps(
                            identidad_producto, ensure_ascii=False, sort_keys=True
                        ).encode("utf-8") + bytes((10,))
                    )
                total += len(lote)
                if tabla == "productos_validos":
                    cursor = json.dumps([str(lote[-1].get("store_url") or ""), str(lote[-1].get("product_id") or "")], ensure_ascii=False)
                else:
                    cursor = str(lote[-1].get("ean") or "")
                if len(lote) < 2000: break
            self._log(f"[GLOBAL] {tabla}: {total} filas inventariadas.", "OK")
        if self.cancel_event.is_set():
            raise RuntimeError("Preanálisis global cancelado; no se inicia la clasificación por bloques.")

        pendientes = []
        pendientes_ia = []
        if not hasattr(self, "_global_ia_cache"):
            self._global_ia_cache = {}
        for key, g in grupos.items():
            raw = g["raw_db"]
            ejemplos = list(g["muestras"].values())
            if key[0] != "TEXT" or not str(raw or "").strip() or es_marca_basura(str(raw)):
                if key[0] in ("NULL", "EMPTY") or es_marca_basura(str(raw or "")):
                    self._global_generic_decisions[key] = diccionario.inferir_desde_ejemplos(ejemplos)
                continue
            raw_s = str(raw)
            clave = clave_canonica_busqueda(raw_s)
            regla_previa = diccionario.exacto.get(raw_s) or diccionario.buscar_en_diccionario(raw_s)
            motivos_revalidacion = self._motivos_revalidacion_regla(
                raw_s, regla_previa, bool(clave and clave in diccionario.conflictos_clave)
            )
            if regla_previa and not motivos_revalidacion:
                continue
            conflictos = sum(1 for ean, keys in raw_por_ean_conflictivo.items() if key in keys)
            candidato = {
                "raw_marca": raw_s,
                "categoria": g["categorias"].most_common(1)[0][0] if g["categorias"] else "",
                "distribucion_categorias": [{"categoria": c, "filas": n} for c, n in g["categorias"].most_common(10)],
                "productos_afectados": g["filas"],
                "productos_unicos": len(g["eans"]) + len(g["sin_ean"]),
                "ean_unicos": len(g["eans"]),
                "ean_con_marcas_distintas": conflictos,
                "registros_analizados": g["filas"],
                "ejemplos": ejemplos,
                "mapeo_previo": (
                    {
                        "norm_marca": str(regla_previa.get("norm_marca") or ""),
                        "accion": str(regla_previa.get("accion") or ""),
                    } if regla_previa else None
                ),
                "motivos_revalidacion": motivos_revalidacion,
                "huella_productos": g["huella_productos"].hexdigest(),
            }
            fingerprint_payload = {
                "raw_marca": raw_s,
                "huella_productos": candidato["huella_productos"],
                "supabase_project": hashlib.sha256(
                    str(getattr(self.config, "supabase_1999_url", "") or "").strip().rstrip("/").encode("utf-8")
                ).hexdigest(),
                "tablas_consultadas": list(tablas),
                "mapeo_previo": candidato["mapeo_previo"],
                "motivos_revalidacion": list(candidato["motivos_revalidacion"]),
                "productos_unicos": candidato["productos_unicos"],
                "registros_analizados": candidato["registros_analizados"],
                "ean_con_marcas_distintas": candidato["ean_con_marcas_distintas"],
                "distribucion_categorias": candidato["distribucion_categorias"],
                "ejemplos": candidato["ejemplos"],
                "gemini_models": list(
                    getattr(self.pool, "modelos", getattr(self.config, "gemini_models", [])) or []
                ),
                "prompt_version": getattr(self.ia, "VERSION_PROMPT", "marca-contexto-v3"),
                "umbral_confianza": float(getattr(self.ia, "umbral_confianza", getattr(self.config, "umbral_confianza", 0.82))),
            }
            candidato["_cache_key"] = hashlib.sha256(
                json.dumps(fingerprint_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
            ).hexdigest()
            pendientes.append(candidato)
            decision_cache = None if solo_diccionario else self._global_ia_cache.get(candidato["_cache_key"])
            if decision_cache is None and not solo_diccionario:
                getter = getattr(getattr(self, "storage", None), "obtener_decision_ia", None)
                if callable(getter):
                    try:
                        decision_cache = getter(candidato["_cache_key"], raw_marca=raw_s)
                    except Exception as exc_cache:
                        self._log(
                            f"[CACHE GEMINI] No se pudo leer caché para {raw_s!r}: {exc_cache}",
                            "WARN",
                        )
                if decision_cache:
                    self._global_ia_cache[candidato["_cache_key"]] = dict(decision_cache)
            if decision_cache:
                self._global_ia_cache_hits = int(getattr(self, "_global_ia_cache_hits", 0)) + 1
                decision = dict(decision_cache)
                self._global_ia_decisions[raw_s] = decision
                diccionario.registrar_nueva_regla(
                    raw_s, decision["norm_marca"], decision["accion"]
                )
            else:
                if not solo_diccionario:
                    self._global_ia_cache_misses = int(getattr(self, "_global_ia_cache_misses", 0)) + 1
                pendientes_ia.append(candidato)

        if pendientes_ia and not solo_diccionario and self.pool.disponible:
            tam = max(1, int(self.config.batch_size_marcas))
            total_lotes = (len(pendientes_ia) + tam - 1) // tam
            gemini_suspendido = False

            def registrar_fallback_gemini(lote_fallido, detalle_error: str) -> None:
                for candidato in lote_fallido:
                    raw_fallida = str(candidato["raw_marca"])
                    decision_fallback = {
                        "raw_marca": raw_fallida,
                        "norm_marca": raw_fallida.strip().upper(),
                        "accion": "REVISAR",
                        "origen": "FALLBACK_LOCAL",
                        "confianza": 0.0,
                        "motivo": (
                            "No se pudo consultar Gemini en esta corrida; se conserva la marca original. "
                            + detalle_error
                        ),
                        "productos_afectados": int(candidato.get("productos_afectados", 0)),
                        "productos_unicos": int(candidato.get("productos_unicos", 0)),
                        "registros_analizados": int(candidato.get("registros_analizados", 0)),
                        "ejemplos": candidato.get("ejemplos", []),
                    }
                    self._global_ia_decisions[raw_fallida] = decision_fallback
                    self._global_revalidation_pending.add(raw_fallida)
                    diccionario.registrar_nueva_regla(
                        raw_fallida, raw_fallida.strip().upper(), "REVISAR"
                    )

            for idx in range(0, len(pendientes_ia), tam):
                if self.cancel_event.is_set():
                    raise RuntimeError("Preanálisis global cancelado durante Gemini.")
                lote = pendientes_ia[idx:idx + tam]
                if gemini_suspendido:
                    registrar_fallback_gemini(
                        lote,
                        "Gemini quedó suspendido tras fallar un lote anterior; se reintentará en otra corrida.",
                    )
                    continue
                self._log(
                    f"[GLOBAL] Gemini: lote {idx // tam + 1}/{total_lotes}, "
                    f"{len(lote)} marcas nuevas/revalidadas."
                )
                try:
                    decisiones_lote = self.ia.normalizar_lote(lote)
                except Exception as exc_gemini:
                    detalle = f"{type(exc_gemini).__name__}: {str(exc_gemini)[:220]}"
                    gemini_suspendido = True
                    self._log(
                        f"[GLOBAL] Falló Gemini en este lote: {detalle}. "
                        "Se suspenden las llamadas restantes de esta corrida; las marcas quedan en REVISAR.",
                        "WARN",
                    )
                    registrar_fallback_gemini(lote, detalle)
                    continue

                for dec in decisiones_lote:
                    raw_dec = str(dec.get("raw_marca") or "")
                    candidato = next((c for c in lote if c["raw_marca"] == raw_dec), None)
                    if candidato:
                        dec["mapeo_previo"] = dict(candidato.get("mapeo_previo") or {})
                        dec["motivos_revalidacion"] = list(candidato.get("motivos_revalidacion") or [])
                    self._global_ia_decisions[raw_dec] = dec
                    if candidato:
                        if dec.get("origen") == "GEMINI_IA":
                            self._global_ia_cache[candidato["_cache_key"]] = dict(dec)
                            saver = getattr(getattr(self, "storage", None), "guardar_decision_ia", None)
                            if callable(saver):
                                try:
                                    saver(candidato["_cache_key"], raw_dec, dec, ttl_dias=30)
                                except Exception as exc_cache:
                                    self._log(
                                        f"[CACHE GEMINI] No se pudo guardar decisión para {raw_dec!r}: {exc_cache}",
                                        "WARN",
                                    )
                        else:
                            # FALLBACK_LOCAL no es una respuesta válida del modelo:
                            # no debe quedar cacheado y debe reintentarse en otra vuelta.
                            self._global_revalidation_pending.add(raw_dec)
                    diccionario.registrar_nueva_regla(
                        raw_dec, dec["norm_marca"], dec["accion"]
                    )
        elif pendientes_ia:
            self._global_revalidation_pending.update(
                str(c["raw_marca"]) for c in pendientes_ia
            )
            self._log(
                f"[GLOBAL] {len(pendientes_ia)} marcas nuevas/reglas sospechosas "
                "quedan sin Gemini y se conservan sin cambios; las reglas históricas sospechosas "
                "se marcarán REVISAR, sin aplicar su destino previo.",
                "WARN",
            )

        for ean, keys in raw_por_ean_conflictivo.items():
            efectivos = set()
            detalles = []
            for key in keys:
                raw = key[1]
                hit = diccionario.buscar_en_diccionario(raw) if key[0] == "TEXT" else None
                accion = str((hit or {}).get("accion", "REVISAR")).upper()
                marca = str((hit or {}).get("norm_marca") or raw or key[0]) if accion != "REVISAR" else (raw or key[0])
                canon = clave_canonica_busqueda(marca)
                if canon: efectivos.add(canon)
                detalles.append(f"{key[0]}:{raw or '(VACIO)'} -> {marca}")
            if len(efectivos) > 1:
                self._global_conflictos_ean[ean] = " | ".join(sorted(set(detalles)))
        reglas_heredadas_total = sum(1 for c in pendientes if c.get("mapeo_previo"))
        marcas_nuevas_total = len(pendientes) - reglas_heredadas_total
        pendientes_raw = set(self._global_revalidation_pending)
        reglas_heredadas_pendientes = sum(
            1 for c in pendientes
            if c.get("mapeo_previo") and c["raw_marca"] in pendientes_raw
        )
        marcas_nuevas_pendientes = sum(
            1 for c in pendientes
            if not c.get("mapeo_previo") and c["raw_marca"] in pendientes_raw
        )
        self._log(
            f"[GLOBAL] Inventario terminado: {len(grupos)} valores de marca; "
            f"reglas heredadas {reglas_heredadas_total} detectadas "
            f"({reglas_heredadas_total - reglas_heredadas_pendientes} evaluadas, "
            f"{reglas_heredadas_pendientes} pendientes); "
            f"marcas nuevas {marcas_nuevas_total} detectadas "
            f"({marcas_nuevas_total - marcas_nuevas_pendientes} evaluadas, "
            f"{marcas_nuevas_pendientes} pendientes); "
            f"{len(self._global_conflictos_ean)} EAN con marcas efectivamente distintas.",
            "WARN" if pendientes_raw else "OK",
        )

    def ejecutar_barrido_completo(
        self,
        apply: bool = False,
        solo_diccionario: bool = False,
        tabla_objetivo: str = "ambas",
        tamano_bloque: int = 3000,
        continuo: bool = False,
        pausa_seg: float = 1.5,
    ) -> Dict[str, Any]:
        if apply:
            raise RuntimeError(
                "APPLY bloqueado por seguridad: falta actualización individual por PK única de producto, auditoría por producto y rollback. No se realizó ninguna escritura en Supabase."
            )
        if tamano_bloque <= 0:
            raise ValueError("tamano_bloque debe ser mayor que cero.")
        if pausa_seg < 0:
            raise ValueError("pausa_seg no puede ser negativa.")
        if tabla_objetivo not in ("ambas", "catalogo_completo", "productos_validos"):
            raise ValueError(f"tabla_objetivo no válida: {tabla_objetivo!r}")
        self.config.validar_1999()
        corrida_id = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        modo_str = "APPLY (BARRIDO COMPLETO)" if apply else "DRY-RUN (BARRIDO COMPLETO)"
        self._log(f"=== INICIANDO BARRIDO COMPLETO POR CURSOR [{modo_str}] | Bloque: {tamano_bloque} filas ===")
        estado_sqlite = self.storage.verificar()
        self._log(
            f"[LOCAL] SQLite: {estado_sqlite['sqlite_path']} | "
            f"tabla {estado_sqlite['tabla']}: {'OK' if estado_sqlite['tabla_ok'] else 'ERROR'} | "
            f"registros históricos: {estado_sqlite['registros']}",
            "OK" if estado_sqlite["tabla_ok"] else "ERROR",
        )
        self._emitir("estado", {"texto": "Cargando diccionario mapeo_marcas de Supabase 1999...", "progreso": 4.0})

        filas_mapeo = self.repo.cargar_mapeo_marcas()
        diccionario = DiccionarioMarcas(filas_mapeo)
        self._log(f"Diccionario inicial cargado: {len(filas_mapeo)} reglas en Supabase 1999.", "OK")

        tablas_barrido = (
            ["catalogo_completo", "productos_validos"]
            if tabla_objetivo == "ambas"
            else [tabla_objetivo]
        )
        # La selección define tanto qué tabla se lee como cuáles se actualizan.
        tablas_update = list(tablas_barrido)
        # Un checkpoint solo es válido para el mismo proyecto y selección de tablas.
        # Evita interpretar un EAN como cursor PK (o viceversa) al cambiar de modo.
        estado = self.cargar_estado_barrido()
        identidad_actual = self._identidad_barrido(tablas_barrido)
        if (
            estado.get("version") != 2
            or estado.get("identidad_barrido") != identidad_actual
            or estado.get("tablas_barrido") != tablas_barrido
        ):
            self._log(
                "Checkpoint inexistente/antiguo o de otra selección de tablas: "
                "se reinicia el cursor de forma segura y se conservan los contadores históricos.",
                "WARN",
            )
            estado = self._nuevo_estado_barrido(tablas_barrido, conservar=estado)
            self.guardar_estado_barrido(estado)
        if int(estado.get("tabla_idx", 0)) > len(tablas_barrido):
            self._log("Checkpoint fuera de rango: se reinicia el cursor.", "WARN")
            estado = self._nuevo_estado_barrido(tablas_barrido, conservar=estado)
            self.guardar_estado_barrido(estado)

        self._validar_ean_para_barrido(tablas_barrido)
        self._preanalizar_contexto_global(tablas_barrido, diccionario, solo_diccionario, corrida_id)
        # El barrido de productos_validos usa su PK compuesta; no depende de EAN.
        if int(estado.get("tabla_idx", 0)) < len(tablas_barrido) and tablas_barrido[int(estado.get("tabla_idx", 0))] == "productos_validos" and estado.get("ultimo_ean"):
            import json
            try:
                cursor_guardado = json.loads(str(estado["ultimo_ean"]))
                if not isinstance(cursor_guardado, list) or len(cursor_guardado) != 2: raise ValueError("formato")
            except Exception:
                self._log("Checkpoint previo de productos_validos basado en EAN: reinicio de esa tabla para usar la PK compuesta.", "WARN")
                estado["offset"] = 0
                estado["ultimo_ean"] = ""
                self.guardar_estado_barrido(estado)
        if int(estado.get("tabla_idx", 0)) >= len(tablas_barrido):
            estado["tabla_idx"] = 0
            estado["offset"] = 0
            estado["ultimo_ean"] = ""

        # Un checkpoint antiguo que solo guardaba offset no identifica un límite
        # exacto si hay EAN repetidos. Reiniciar esa tabla evita saltar registros.
        if not estado.get("ultimo_ean") and int(estado.get("offset", 0)) > 0:
            t_mig = tablas_barrido[int(estado.get("tabla_idx", 0))]
            self._log(
                f"Checkpoint antiguo sin cursor EAN para {t_mig}: se reinicia esa tabla "
                "desde el comienzo para no omitir duplicados.",
                "WARN",
            )
            estado["offset"] = 0
            estado["ultimo_ean"] = ""
            self.guardar_estado_barrido(estado)

        kpis = {
            "escaneados": 0,
            "distintas": 0,
            "diccionario": 0,
            "ia": 0,
            "revisar": 0,
            "actualizadas_1999": 0,
        }
        self._emitir("kpis", dict(kpis))

        todas_decisiones_sesion: List[Dict[str, Any]] = []
        reglas_preparadas_sesion: Dict[str, Dict[str, Any]] = {}
        # El preanálisis global contiene todas las decisiones de marcas nuevas o
        # sospechosas (incluidas las recuperadas del caché persistente si se reanuda).
        # Precargar las propuestas evita que un reinicio pierda las reglas de bloques
        # que ya se procesaron en una sesión anterior.
        for raw_global, decision_global in getattr(self, "_global_ia_decisions", {}).items():
            accion_global = str(decision_global.get("accion") or "").upper()
            norm_global = str(decision_global.get("norm_marca") or "").strip().upper()
            if (
                raw_global
                and not es_marca_basura(str(raw_global))
                and norm_global
                and accion_global in ("NORMALIZAR", "MANTENER", "VALIDA", "SIN_MARCA")
            ):
                reglas_preparadas_sesion[str(raw_global)] = {
                    "raw_marca": str(raw_global),
                    "norm_marca": "SIN MARCA" if accion_global == "SIN_MARCA" else norm_global,
                    "accion": accion_global,
                    "origen": decision_global.get("origen", "GEMINI_IA"),
                    "confianza": decision_global.get("confianza", 0.0),
                    "motivo": decision_global.get("motivo", ""),
                    "productos_afectados": decision_global.get("productos_afectados", 0),
                    "productos_unicos": decision_global.get("productos_unicos", 0),
                    "registros_analizados": decision_global.get("registros_analizados", 0),
                    "ejemplos": list(decision_global.get("ejemplos") or []),
                    "mapeo_previo": dict(decision_global.get("mapeo_previo") or {}),
                    "motivos_revalidacion": list(decision_global.get("motivos_revalidacion") or []),
                }
        reglas_totales = 0
        filas_1999_totales = defaultdict(int)
        filas_1997_totales = 0
        errores_actualizacion_totales: List[Dict[str, str]] = []
        ultimo_csv = str(Path(self.config.sqlite_path).parent / "reporte_ultima_corrida.csv")
        ultimo_json = str(Path(self.config.sqlite_path).parent / "reporte_ultima_corrida.json")
        bloque_num = 0

        while not self.cancel_event.is_set():
            tabla_idx = int(estado.get("tabla_idx", 0))
            if tabla_idx >= len(tablas_barrido):
                estado["vueltas_completadas"] = int(estado.get("vueltas_completadas", 0)) + 1
                estado["tabla_idx"] = 0
                estado["offset"] = 0
                estado["ultimo_ean"] = ""
                self.guardar_estado_barrido(estado)
                self._log(
                    f"Vuelta #{estado['vueltas_completadas']} completada sobre toda la base.", "OK"
                )
                if not continuo:
                    break
                self._log("Modo continuo activo: esperando 10 min antes de revisar productos nuevos...")
                for seg in range(600, 0, -1):
                    if self.cancel_event.is_set():
                        break
                    if seg % 15 == 0:
                        self._emitir(
                            "estado",
                            {
                                "texto": f"Vuelta completa. Próximo chequeo en {seg}s...",
                                "progreso": 100.0,
                            },
                        )
                    time.sleep(1)
                if self.cancel_event.is_set():
                    break
                # Cada vuelta vuelve a tomar el mapeo vigente y rehace el contexto
                # global. El caché interno evita pagar Gemini de nuevo si la evidencia
                # de una marca no cambió entre vueltas.
                self._log("[GLOBAL] Actualizando mapeo y reanalizando productos nuevos...")
                filas_mapeo = self.repo.cargar_mapeo_marcas()
                diccionario = DiccionarioMarcas(filas_mapeo)
                self._validar_ean_para_barrido(tablas_barrido)
                self._preanalizar_contexto_global(
                    tablas_barrido, diccionario, solo_diccionario, corrida_id
                )
                continue

            tabla_actual = tablas_barrido[tabla_idx]
            offset = int(estado.get("offset", 0))
            ultimo_ean = str(estado.get("ultimo_ean") or "")
            bloque_num += 1
            progreso_visual = 10.0 + ((bloque_num % 10) * 8.5)

            self._emitir(
                "estado",
                {
                    "texto": f"Bloque #{bloque_num} | {tabla_actual} (cursor EAN > {ultimo_ean or 'INICIO'})...",
                    "progreso": progreso_visual,
                },
            )
            self._log(
                f"[Bloque #{bloque_num}] Leyendo {tabla_actual} | acumulado ~{offset} | cursor EAN > '{ultimo_ean or 'INICIO'}'..."
            )

            lote = self._leer_rango_tabla_1999(
                tabla=tabla_actual, ultimo_ean=ultimo_ean, cantidad=tamano_bloque
            )
            for producto in lote:
                producto["_tabla_origen"] = tabla_actual
            if self.cancel_event.is_set():
                break

            if not lote:
                self._log(f"Tabla {tabla_actual} finalizada en ~{offset} filas.", "OK")
                estado["tabla_idx"] = tabla_idx + 1
                estado["offset"] = 0
                estado["ultimo_ean"] = ""
                self.guardar_estado_barrido(estado)
                continue

            res_bloque = self._resolver_productos(
                productos=lote,
                diccionario=diccionario,
                tablas_update=tablas_update,
                apply=apply,
                solo_diccionario=solo_diccionario,
                kpis=kpis,
                corrida_id=f"{corrida_id}_b{bloque_num}",
                pct_inicio=progreso_visual,
                pct_fin=min(96.0, progreso_visual + 7.0),
            )

            todas_decisiones_sesion.extend(res_bloque["decisiones"])
            for regla in res_bloque.get("reglas_preparadas_mapeo_marcas", []):
                raw_regla = str(regla.get("raw_marca") or "")
                if raw_regla:
                    propuesta = reglas_preparadas_sesion.setdefault(raw_regla, {})
                    propuesta.update(dict(regla))
            errores_actualizacion_totales.extend(res_bloque["errores_actualizacion_supabase"])
            reglas_totales += res_bloque["reglas_upsert_mapeo_marcas"]
            filas_1997_totales += res_bloque["filas_actualizadas_1997"]
            for t_nom, cant in res_bloque["filas_actualizadas_1999"].items():
                filas_1999_totales[t_nom] += cant

            if self.cancel_event.is_set():
                self._log(
                    "Bloque interrumpido por cancelación: el cursor NO avanza y se reanudará desde este bloque.",
                    "WARN",
                )
                break

            if res_bloque.get("error_auditoria_sqlite"):
                self._log(
                    "Bloque detenido: no se pudo persistir la auditoría local en SQLite. "
                    "El cursor NO avanza; al reanudar se reintentará este bloque.",
                    "ERROR",
                )
                break

            if res_bloque["errores_actualizacion_supabase"]:
                self._log(
                    f"Bloque detenido: {len(res_bloque['errores_actualizacion_supabase'])} errores de escritura. "
                    "El cursor NO avanza; al reanudar se reintentará este bloque.",
                    "ERROR",
                )
                break

            if tabla_actual == "productos_validos":
                import json
                nuevo_ultimo_ean = json.dumps([str(lote[-1].get("store_url") or ""), str(lote[-1].get("product_id") or "")], ensure_ascii=False)
            else:
                nuevo_ultimo_ean = str(lote[-1].get("ean") or ultimo_ean)
            estado["offset"] = offset + len(lote)
            estado["ultimo_ean"] = nuevo_ultimo_ean
            estado["total_productos_leidos"] = int(estado.get("total_productos_leidos", 0)) + len(lote)
            estado["total_filas_actualizadas_1999"] = (
                int(estado.get("total_filas_actualizadas_1999", 0))
                + res_bloque["total_filas_bloque_1999"]
            )
            estado["total_reglas_nuevas"] = (
                int(estado.get("total_reglas_nuevas", 0))
                + res_bloque["reglas_upsert_mapeo_marcas"]
            )
            self.guardar_estado_barrido(estado)

            self._log(
                f"[Bloque #{bloque_num} OK] Leídos: {len(lote)} | Reglas +: {res_bloque['reglas_upsert_mapeo_marcas']} | "
                f"Filas 1999 +: {res_bloque['total_filas_bloque_1999']} | Último EAN: {nuevo_ultimo_ean}",
                "OK",
            )

            if len(lote) < tamano_bloque:
                self._log(f"Tabla {tabla_actual} completada (fin de registros en ~{estado['offset']}).", "OK")
                estado["tabla_idx"] = tabla_idx + 1
                estado["offset"] = 0
                estado["ultimo_ean"] = ""
                self.guardar_estado_barrido(estado)

            if not self.cancel_event.is_set() and pausa_seg > 0:
                time.sleep(pausa_seg)

        rutas = self.storage.exportar_reportes(
            todas_decisiones_sesion,
            corrida_id=corrida_id,
            reglas_preparadas_mapeo_marcas=list(reglas_preparadas_sesion.values()),
        )
        ultimo_csv = str(rutas["csv"])
        ultimo_json = str(rutas["json"])
        ultimo_reglas_csv = str(rutas.get("reglas_propuestas_csv", ""))
        ultimo_reglas_json = str(rutas.get("reglas_propuestas_json", ""))

        self._emitir("estado", {"texto": "Barrido completo finalizado / pausado.", "progreso": 100.0})
        resumen = {
            "corrida_id": corrida_id,
            "modo": modo_str,
            "productos_escaneados": kpis["escaneados"],
            "marcas_distintas": len(todas_decisiones_sesion),
            "reglas_upsert_mapeo_marcas": reglas_totales,
            "reglas_preparadas_mapeo_marcas": len(reglas_preparadas_sesion),
            "cache_gemini_reutilizadas": int(getattr(self, "_global_ia_cache_hits", 0)),
            "cache_gemini_misses": int(getattr(self, "_global_ia_cache_misses", 0)),
            "filas_actualizadas_1999": dict(filas_1999_totales),
            "filas_actualizadas_1997": filas_1997_totales,
            "llamadas_gemini_ok": self.pool.llamadas_exitosas,
            "errores_actualizacion_supabase": errores_actualizacion_totales,
            "errores_actualizacion_supabase_total": len(errores_actualizacion_totales),
            "metricas_supabase": dict(self.repo.metricas),
            "reporte_csv": ultimo_csv,
            "reporte_json": ultimo_json,
            "reglas_propuestas_csv": ultimo_reglas_csv,
            "reglas_propuestas_json": ultimo_reglas_json,
        }
        self._emitir("fin_corrida", {"resumen": resumen})
        return resumen

# PARCHE_GLOBAL_MARCAS_V2

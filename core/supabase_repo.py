import re
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

import requests


class SupabaseRepo:
    """Cliente PostgREST con reintentos acotados, paginación y escritura observable."""

    RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}

    def __init__(
        self,
        url_1999: str,
        key_1999: str,
        url_1997: str = "",
        key_1997: str = "",
        sync_1997: bool = False,
        timeout: int = 30,
        connect_timeout: int = 5,
        reintentos: int = 3,
        lote_update: int = 250,
        on_evento: Optional[Callable[[str, Dict[str, Any]], None]] = None,
        cancel_event: Any = None,
    ):
        self.url_1999 = url_1999.rstrip("/")
        self.key_1999 = key_1999
        self.url_1997 = url_1997.rstrip("/")
        self.key_1997 = key_1997
        self.sync_1997 = bool(sync_1997 and self.url_1997 and self.key_1997)
        self.timeout = max(5, int(timeout))
        self.connect_timeout = max(2, int(connect_timeout))
        self.reintentos = max(1, int(reintentos))
        self.lote_update = max(1, int(lote_update))
        self.on_evento = on_evento
        self.cancel_event = cancel_event
        self.session = requests.Session()
        self.metricas = {
            "solicitudes": 0,
            "reintentos": 0,
            "errores": 0,
            "duracion_segundos": 0.0,
        }

    def _emitir(self, tipo: str, datos: Dict[str, Any]) -> None:
        if self.on_evento:
            self.on_evento(tipo, datos)

    def _verificar_cancelacion(self) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise RuntimeError("Operación Supabase cancelada por el usuario.")

    @staticmethod
    def _headers(api_key: str, prefer: Optional[str] = None) -> Dict[str, str]:
        headers = {
            "apikey": api_key,
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        if prefer:
            headers["Prefer"] = prefer
        return headers

    @staticmethod
    def _filtro_eq(valor: str) -> str:
        """Codifica valores de texto con sintaxis PostgREST para caracteres reservados."""
        texto = str(valor)
        if re.search(r'[,:()"\\\s]', texto):
            texto = '"' + texto.replace("\\", "\\\\").replace('"', '\\"') + '"'
        return f"eq.{texto}"

    @classmethod
    def _filtro_in(cls, valores: List[str]) -> str:
        elementos = []
        for valor in valores:
            texto = str(valor)
            if re.search(r'[,:()"\\\s]', texto):
                texto = '"' + texto.replace("\\", "\\\\").replace('"', '\\"') + '"'
            elementos.append(texto)
        return "in.(" + ",".join(elementos) + ")"

    @staticmethod
    def _cantidad_representada(resp: requests.Response) -> int:
        try:
            contenido = resp.json()
            if isinstance(contenido, list):
                return len(contenido)
        except ValueError:
            pass
        content_range = resp.headers.get("Content-Range", "")
        match = re.search(r"/(\d+)$", content_range)
        return int(match.group(1)) if match else 0

    def _request_con_reintento(
        self,
        metodo: str,
        url: str,
        headers: Dict[str, str],
        params: Optional[Dict[str, Any]] = None,
        json_body: Any = None,
        reintentos: Optional[int] = None,
    ) -> requests.Response:
        max_intentos = max(1, int(reintentos or self.reintentos))
        ultimo_error: Optional[Exception] = None

        for intento in range(1, max_intentos + 1):
            self._verificar_cancelacion()
            inicio = time.monotonic()
            try:
                resp = self.session.request(
                    method=metodo,
                    url=url,
                    headers=headers,
                    params=params,
                    json=json_body,
                    timeout=(self.connect_timeout, self.timeout),
                )
                duracion = time.monotonic() - inicio
                self.metricas["solicitudes"] += 1
                self.metricas["duracion_segundos"] += duracion

                if resp.status_code in self.RETRYABLE_STATUS and intento < max_intentos:
                    ultimo_error = requests.HTTPError(
                        f"{resp.status_code} {resp.reason} en {url}", response=resp
                    )
                    retry_after = resp.headers.get("Retry-After", "")
                    try:
                        espera = min(15.0, max(0.0, float(retry_after)))
                    except (TypeError, ValueError):
                        espera = min(8.0, 1.5 * (2 ** (intento - 1)))
                    self.metricas["reintentos"] += 1
                    self._emitir(
                        "log",
                        {
                            "mensaje": f"[Supabase] HTTP {resp.status_code}; reintento {intento}/{max_intentos - 1} en {espera:.1f}s.",
                            "nivel": "WARN",
                        },
                    )
                    time.sleep(espera)
                    continue

                if not resp.ok:
                    detalle = (resp.text or "").strip()[:300]
                    self.metricas["errores"] += 1
                    raise requests.HTTPError(
                        f"{resp.status_code} {resp.reason} en {url} | Detalle Supabase: {detalle}",
                        response=resp,
                    )

                if duracion >= 2.0:
                    self._emitir(
                        "log",
                        {
                            "mensaje": f"[Supabase] {metodo} completado en {duracion:.1f}s ({resp.status_code}).",
                            "nivel": "INFO",
                        },
                    )
                return resp

            except (requests.Timeout, requests.ConnectionError, requests.ChunkedEncodingError) as exc:
                ultimo_error = exc
                self.metricas["errores"] += 1
                if intento >= max_intentos:
                    raise
                espera = min(8.0, 1.5 * (2 ** (intento - 1)))
                self.metricas["reintentos"] += 1
                self._emitir(
                    "log",
                    {
                        "mensaje": f"[Supabase] {type(exc).__name__}; reintento {intento}/{max_intentos - 1} en {espera:.1f}s.",
                        "nivel": "WARN",
                    },
                )
                time.sleep(espera)

        raise RuntimeError(f"Error tras {max_intentos} intentos en {url}: {ultimo_error}")

    def probar_conexion_1999(self) -> Dict[str, Any]:
        endpoint = f"{self.url_1999}/rest/v1/mapeo_marcas"
        resp = self._request_con_reintento(
            "GET",
            endpoint,
            headers=self._headers(self.key_1999, prefer="count=exact"),
            params={"select": "raw_marca", "limit": "1"},
        )
        content_range = resp.headers.get("Content-Range", "*/0")
        total = content_range.split("/")[-1]
        return {"ok": True, "mapeo_marcas_total": total}

    def cargar_mapeo_marcas(self) -> List[Dict[str, Any]]:
        endpoint = f"{self.url_1999}/rest/v1/mapeo_marcas"
        filas: List[Dict[str, Any]] = []
        paso = 1000
        inicio = 0
        while True:
            headers = self._headers(self.key_1999)
            headers["Range-Unit"] = "items"
            headers["Range"] = f"{inicio}-{inicio + paso - 1}"
            resp = self._request_con_reintento(
                "GET",
                endpoint,
                headers=headers,
                params={
                    "select": "raw_marca,norm_marca,accion,updated_at",
                    "order": "raw_marca.asc",
                },
            )
            lote = resp.json()
            if not lote:
                break
            filas.extend(lote)
            if len(lote) < paso:
                break
            inicio += paso
        return filas

    def obtener_productos_1999(self, tabla: str, limite: int = 3000) -> List[Dict[str, Any]]:
        if tabla not in ("catalogo_completo", "productos_validos"):
            raise ValueError(f"Tabla no soportada en 1999: {tabla}")
        if limite <= 0:
            return []

        endpoint = f"{self.url_1999}/rest/v1/{tabla}"
        filas: List[Dict[str, Any]] = []
        paso = min(1000, limite)
        inicio = 0
        while len(filas) < limite:
            restante = limite - len(filas)
            tamano = min(paso, restante)
            headers = self._headers(self.key_1999)
            headers["Range-Unit"] = "items"
            headers["Range"] = f"{inicio}-{inicio + tamano - 1}"
            resp = self._request_con_reintento(
                "GET",
                endpoint,
                headers=headers,
                params={"select": "ean,nombre,marca,cat1,cat2", "order": "ean.asc"},
            )
            lote = resp.json()
            if not lote:
                break
            filas.extend(lote)
            if len(lote) < tamano:
                break
            inicio += tamano
        return filas

    def upsert_mapeo_marcas(self, registros: List[Dict[str, str]]) -> int:
        if not registros:
            return 0
        ahora_iso = datetime.now(timezone.utc).isoformat()
        payload = [
            {
                "raw_marca": r["raw_marca"],
                "norm_marca": r["norm_marca"],
                "accion": r["accion"],
                "updated_at": ahora_iso,
            }
            for r in registros
        ]
        endpoint = f"{self.url_1999}/rest/v1/mapeo_marcas"
        total_guardados = 0
        for i in range(0, len(payload), 200):
            bloque = payload[i : i + 200]
            self._request_con_reintento(
                "POST",
                endpoint,
                headers=self._headers(
                    self.key_1999,
                    prefer="resolution=merge-duplicates,return=minimal",
                ),
                params={"on_conflict": "raw_marca"},
                json_body=bloque,
            )
            total_guardados += len(bloque)
        return total_guardados

    def _actualizar_por_lotes_ean(
        self,
        base_url: str,
        api_key: str,
        tabla: str,
        raw_marca: Optional[str],
        campo_destino: str,
        valor_nuevo: str,
        lote_size: Optional[int] = None,
    ) -> int:
        """Actualiza por páginas keyset; no depende de que el filtro de marca desaparezca.

        Esto es importante para 1997: allí se escribe en ``marca_norm`` pero el
        filtro se hace por ``marca``, que permanece intacta. Un bucle basado en
        volver a pedir la primera página repetiría indefinidamente las mismas filas.
        Se presupone que EAN es único y ordenable; el diagnóstico incluye SQL para
        comprobarlo antes de un barrido completo.
        """
        if raw_marca is not None and str(raw_marca) == valor_nuevo and campo_destino == "marca":
            return 0

        lote_size = max(1, int(lote_size or self.lote_update))
        endpoint = f"{base_url}/rest/v1/{tabla}"
        filtro_base = {"marca": "is.null"} if raw_marca is None else {
            "marca": self._filtro_eq(str(raw_marca))
        }
        total_actualizados = 0

        # EAN NULL y EAN vacío son casos especiales: no se pueden incluir en IN.
        # Se resuelven una sola vez cada uno para que no bloqueen el cursor.
        for filtro_ean, etiqueta in (("is.null", "NULL"), ("eq.", "vacío")):
            self._verificar_cancelacion()
            resp_get = self._request_con_reintento(
                "GET",
                endpoint,
                headers=self._headers(api_key),
                params={**filtro_base, "ean": filtro_ean, "select": "ean", "limit": "1"},
            )
            if not resp_get.json():
                continue
            resp_patch = self._request_con_reintento(
                "PATCH",
                endpoint,
                headers=self._headers(api_key, prefer="return=representation"),
                params={**filtro_base, "ean": filtro_ean},
                json_body={campo_destino: valor_nuevo},
            )
            cantidad = self._cantidad_representada(resp_patch)
            if cantidad <= 0:
                raise RuntimeError(
                    f"Supabase no confirmó la actualización de filas con EAN {etiqueta} en {tabla}."
                )
            total_actualizados += cantidad
            self._emitir(
                "log",
                {
                    "mensaje": f"[Supabase] {tabla}: actualizadas {cantidad} filas con EAN {etiqueta} para {raw_marca!r}.",
                    "nivel": "INFO",
                },
            )

        ultimo_ean = ""
        numero_lote = 0
        while True:
            self._verificar_cancelacion()
            resp_get = self._request_con_reintento(
                "GET",
                endpoint,
                headers=self._headers(api_key),
                params={
                    **filtro_base,
                    "ean": f"gt.{ultimo_ean}",
                    "select": "ean",
                    "order": "ean.asc",
                    "limit": str(lote_size),
                },
            )
            filas = resp_get.json()
            if not filas:
                break

            eans = list(dict.fromkeys(
                str(fila["ean"])
                for fila in filas
                if isinstance(fila, dict) and fila.get("ean") is not None and str(fila.get("ean")) != ""
            ))
            if not eans:
                raise RuntimeError(
                    f"Supabase devolvió una página sin EAN utilizable en {tabla}; no se avanza el cursor."
                )

            nuevo_cursor = str(filas[-1].get("ean") or "")
            if not nuevo_cursor or nuevo_cursor <= ultimo_ean:
                raise RuntimeError(
                    f"Cursor EAN sin progreso en {tabla} para {raw_marca!r}; se aborta para evitar un bucle infinito."
                )

            numero_lote += 1
            self._emitir(
                "log",
                {
                    "mensaje": f"[Supabase] {tabla}: enviando lote {numero_lote} ({len(eans)} EAN; marca {raw_marca!r}).",
                    "nivel": "INFO",
                },
            )
            resp_patch = self._request_con_reintento(
                "PATCH",
                endpoint,
                headers=self._headers(api_key, prefer="return=representation"),
                params={**filtro_base, "ean": self._filtro_in(eans)},
                json_body={campo_destino: valor_nuevo},
            )
            cantidad = self._cantidad_representada(resp_patch)
            if cantidad <= 0:
                raise RuntimeError(
                    f"Supabase no confirmó cambios en {tabla}, lote {numero_lote}, marca {raw_marca!r}."
                )
            total_actualizados += cantidad
            ultimo_ean = nuevo_cursor
            self._emitir(
                "log",
                {
                    "mensaje": f"[Supabase] {tabla}: lote {numero_lote} aplicado ({cantidad} filas; acumulado {total_actualizados}; cursor EAN {ultimo_ean}).",
                    "nivel": "INFO",
                },
            )

        return total_actualizados

    def actualizar_marca_en_tabla_1999(
        self, tabla: str, raw_marca: Optional[str], norm_marca: str
    ) -> int:
        if tabla not in ("catalogo_completo", "productos_validos"):
            raise ValueError(f"Tabla no soportada en 1999: {tabla}")
        return self._actualizar_por_lotes_ean(
            base_url=self.url_1999,
            api_key=self.key_1999,
            tabla=tabla,
            raw_marca=raw_marca,
            campo_destino="marca",
            valor_nuevo=norm_marca,
        )

    def sincronizar_marca_norm_1997(self, raw_marca: Optional[str], norm_marca: str) -> int:
        if not self.sync_1997:
            return 0
        return self._actualizar_por_lotes_ean(
            base_url=self.url_1997,
            api_key=self.key_1997,
            tabla="productos",
            raw_marca=raw_marca,
            campo_destino="marca_norm",
            valor_nuevo=norm_marca,
        )

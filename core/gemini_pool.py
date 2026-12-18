import json
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
try:
    from google import genai
    from google.genai import types
except ImportError:  # Permite ejecutar pruebas/reglas locales sin instalar el SDK de Gemini.
    genai = None
    types = None


class GeminiPool:
    """Administra múltiples API keys de Gemini con rotación automática y cooldowns."""

    def __init__(
        self,
        api_keys: List[str],
        modelos: List[str],
        temperatura: float = 0.1,
        on_evento: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    ):
        self.api_keys = list(api_keys)
        if self.api_keys and genai is None:
            raise RuntimeError(
                "Hay API keys configuradas, pero falta google-genai. Ejecutá: pip install -r requirements.txt"
            )
        self.modelos = list(modelos) or ["gemini-3.8-flash", "gemini-3.5-flash", "gemini-3.5-flash-lite"]
        self.temperatura = temperatura
        self.on_evento = on_evento
        self._clientes = {idx: genai.Client(api_key=k) for idx, k in enumerate(self.api_keys)}
        self._cooldowns: Dict[Tuple[int, str], float] = {}
        self._modelos_invalidos: set[Tuple[int, str]] = set()
        self._indice_rotacion = 0
        self.llamadas_exitosas = 0
        self.errores_totales = 0

    def _emitir(self, tipo: str, datos: Dict[str, Any]) -> None:
        if self.on_evento:
            self.on_evento(tipo, datos)

    @property
    def disponible(self) -> bool:
        return len(self.api_keys) > 0

    def _seleccionar_par_activo(self) -> Optional[Tuple[int, str]]:
        if not self.api_keys:
            return None

        ahora = time.time()
        total_keys = len(self.api_keys)

        for modelo in self.modelos:
            for offset in range(total_keys):
                key_idx = (self._indice_rotacion + offset) % total_keys
                par = (key_idx, modelo)
                if par in self._modelos_invalidos:
                    continue
                expira = self._cooldowns.get(par, 0.0)
                if ahora >= expira:
                    self._indice_rotacion = (key_idx + 1) % total_keys
                    return par

        return None

    def _tiempo_espera_minimo(self) -> float:
        ahora = time.time()
        pendientes = [
            max(0.0, exp - ahora)
            for par, exp in self._cooldowns.items()
            if par not in self._modelos_invalidos and exp > ahora
        ]
        return min(pendientes) if pendientes else 0.0

    def generar_json(self, prompt: str, reintentos_max: int = 6) -> Any:
        if not self.api_keys:
            raise RuntimeError("No hay API keys de Gemini configuradas en GEMINI_API_KEYS.")

        ultimo_error: Optional[Exception] = None

        for intento in range(1, reintentos_max + 1):
            par = self._seleccionar_par_activo()
            if par is None:
                espera = self._tiempo_espera_minimo()
                if espera > 0:
                    msg_wait = f"[GeminiPool] Todas las keys en cooldown. Esperando {espera:.1f}s..."
                    print(msg_wait)
                    self._emitir("log", {"mensaje": msg_wait, "nivel": "WARN"})
                    time.sleep(espera + 0.5)
                    par = self._seleccionar_par_activo()

            if par is None:
                raise RuntimeError(
                    f"No quedaron pares (API key, modelo) disponibles tras {intento - 1} intentos."
                )

            key_idx, modelo = par
            cliente = self._clientes[key_idx]
            self._emitir("key_activa", {"key_num": key_idx + 1, "modelo": modelo})

            try:
                respuesta = cliente.models.generate_content(
                    model=modelo,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        temperature=self.temperatura,
                        response_mime_type="application/json",
                    ),
                )
                texto = (respuesta.text or "").strip()
                if not texto:
                    raise ValueError("Respuesta vacía de Gemini")

                texto = re.sub(r"^```(?:json)?\s*", "", texto)
                texto = re.sub(r"\s*```$", "", texto)
                datos = json.loads(texto)
                self.llamadas_exitosas += 1
                return datos

            except Exception as exc:
                ultimo_error = exc
                self.errores_totales += 1
                msg = str(exc)

                if "404" in msg or "NOT_FOUND" in msg:
                    aviso = f"[GeminiPool] Key #{key_idx + 1} | {modelo} -> 404 no disponible, descartando modelo."
                    self._modelos_invalidos.add(par)
                elif "429" in msg or "RESOURCE_EXHAUSTED" in msg or "quota" in msg.lower():
                    aviso = f"[GeminiPool] Key #{key_idx + 1} | {modelo} -> 429 cuota alcanzada, rotando key (65s)."
                    self._cooldowns[par] = time.time() + 65.0
                elif "503" in msg or "UNAVAILABLE" in msg or "overloaded" in msg.lower():
                    aviso = f"[GeminiPool] Key #{key_idx + 1} | {modelo} -> 503 saturado, rotando key (12s)."
                    self._cooldowns[par] = time.time() + 12.0
                else:
                    aviso = f"[GeminiPool] Key #{key_idx + 1} | {modelo} -> Error ({type(exc).__name__}): {msg[:120]}"
                    self._cooldowns[par] = time.time() + 8.0

                print(aviso)
                self._emitir("log", {"mensaje": aviso, "nivel": "WARN"})

        raise RuntimeError(f"Fallaron todos los reintentos en GeminiPool: {ultimo_error}")

    def probar_todas_las_keys(self) -> List[Dict[str, Any]]:
        resultados: List[Dict[str, Any]] = []
        if not self.api_keys:
            return resultados

        modelo_test = self.modelos[0]
        for idx, key in enumerate(self.api_keys):
            enmascarada = f"{key[:6]}...{key[-4:]}" if len(key) > 10 else "***"
            cliente = self._clientes[idx]
            ok = False
            modelo_usado = ""
            detalle = ""

            for modelo in self.modelos:
                try:
                    resp = cliente.models.generate_content(
                        model=modelo,
                        contents='Responde exactamente con {"ok": true}',
                        config=types.GenerateContentConfig(
                            temperature=0.0,
                            response_mime_type="application/json",
                        ),
                    )
                    if resp.text:
                        ok = True
                        modelo_usado = modelo
                        detalle = "OK"
                        break
                except Exception as exc:
                    detalle = f"{modelo}: {str(exc)[:110]}"

            resultados.append(
                {
                    "key_num": idx + 1,
                    "key_preview": enmascarada,
                    "ok": ok,
                    "modelo": modelo_usado or modelo_test,
                    "detalle": detalle,
                }
            )
        return resultados

# PARCHE_GLOBAL_MARCAS_V2

import json
import math
import re
from difflib import SequenceMatcher
from typing import Any, Dict, List

from core.gemini_pool import GeminiPool
from normalizador.reglas import (
    clave_canonica_busqueda,
    es_marca_basura,
    formato_titulo_inteligente,
)


def _clave_compacta(texto: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", clave_canonica_busqueda(texto))


def _es_cambio_de_marca_distinta(raw: str, norm: str) -> bool:
    """Permite errores tipográficos cercanos, pero no recortes de submarcas."""
    c_raw = _clave_compacta(raw)
    c_norm = _clave_compacta(norm)
    if not c_raw or not c_norm or c_raw == c_norm:
        return False
    ratio = SequenceMatcher(None, c_raw, c_norm).ratio()
    diferencia = abs(len(c_raw) - len(c_norm))
    # Ej.: LE MERE POULARD -> LA MERE POULARD. No permite NIVEA SUN -> NIVEA.
    return not (min(len(c_raw), len(c_norm)) >= 6 and ratio >= 0.92 and diferencia <= 2)

def _es_recorte_semantico(raw: str, norm: str) -> bool:
    """Detecta una reducción de palabras, no meros cambios de tildes/espacios."""
    compacto_raw = _clave_compacta(raw)
    compacto_norm = _clave_compacta(norm)
    if not compacto_raw or not compacto_norm or compacto_raw == compacto_norm:
        return False
    # Si solo se elimina una forma societaria, es una limpieza estructural conocida.
    raw_limpio = formato_titulo_inteligente(raw)
    if _clave_compacta(raw_limpio) == compacto_norm:
        return False
    return compacto_norm in compacto_raw


class NormalizadorIAMarcas:
    """Resuelve lotes con Gemini; toda decisión de alto impacto queda conservadora."""

    ACCIONES_VALIDAS = {"NORMALIZAR", "SIN_MARCA", "REVISAR"}
    # Incrementar si cambian el criterio del prompt o el esquema de contexto/decisión cacheado.
    VERSION_PROMPT = "marca-contexto-v3"

    def __init__(self, gemini_pool: GeminiPool, umbral_confianza: float = 0.82):
        self.pool = gemini_pool
        self.umbral_confianza = min(1.0, max(0.0, float(umbral_confianza)))

    def normalizar_lote(self, candidatos: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if not candidatos:
            return []

        carga_prompt = [
            {
                "raw_marca": c["raw_marca"],
                "categoria": c.get("categoria", ""),
                "productos_unicos": int(c.get("productos_unicos", c.get("productos_afectados", 0))),
                "registros_analizados": int(c.get("registros_analizados", c.get("productos_afectados", 0))),
                "ejemplos_productos": [str(x)[:220] for x in c.get("ejemplos", [])[:12]],
                "distribucion_categorias": c.get("distribucion_categorias", [])[:10],
                "ean_con_marcas_distintas": int(c.get("ean_con_marcas_distintas", 0)),
                "ean_unicos": int(c.get("ean_unicos", c.get("productos_unicos", 0))),
                "mapeo_previo": c.get("mapeo_previo"),
                "motivos_revalidacion": c.get("motivos_revalidacion", []),
            }
            for c in candidatos
        ]

        prompt = (
            "Eres un especialista en catalogación POS y limpieza de bases de datos de supermercados y farmacias en Argentina.\n"
            "Tu tarea es normalizar las marcas comerciales de cada ítem recibido.\n\n"
            "REGLAS ESTRICTAS:\n"
            "1. Devuelve la marca comercial visible al consumidor, NO el grupo corporativo (ej: 'DOVE' en lugar de 'UNILEVER', 'LUCCHETTI' en lugar de 'MOLINOS RÍO DE LA PLATA', 'COCA-COLA' en lugar de 'COCA-COLA FEMSA').\n"
            "2. Devuelve norm_marca SIEMPRE EN MAYÚSCULAS, conservando tildes, apóstrofos y guiones oficiales.\n"
            "3. Elimina palabras genéricas de producto mezcladas en la marca cuando la evidencia sea inequívoca.\n"
            "4. Usa SIN_MARCA solo cuando raw_marca sea claramente genérica, vacía o una etiqueta interna sin marca comercial.\n"
            "5. Si raw_marca parece una marca real pero los títulos muestran otra marca, NO cambies la marca: usa REVISAR.\n"
            "6. No infieras que toda una marca es incorrecta a partir de un solo SKU.\n"
            "7. Conserva submarcas y líneas comerciales cuando el término adicional pueda distinguir una familia; no las reduzcas a la marca matriz.\n"
            "8. Una colisión de EAN es una señal para investigar esos registros, no una prueba de que toda una marca sea incorrecta.\n"
            "9. La ausencia de la marca en el título NO demuestra que el campo marca sea incorrecto.\n"
            "10. Corrige errores ortográficos pequeños solo si la identidad es inequívoca; no sustituyas marca por fabricante, matriz, distribuidor o competidor.\n"
            "11. Si recibes mapeo_previo, trátalo como una decisión histórica no verificada: vuelve a evaluar la marca desde los productos y categorías, sin asumir que el destino previo es correcto.\n"
            "12. Si se informa motivos_revalidacion, investiga específicamente ese riesgo; conserva la regla anterior solo si la evidencia del catálogo la respalda. Si no alcanza, usa REVISAR.\n"
            f"13. Si tienes dudas reales, devuelve confianza por debajo de {self.umbral_confianza}.\n\n"
            "Responde ÚNICAMENTE con un array JSON válido. Cada objeto debe tener exactamente:\n"
            '- "raw_marca": string idéntico al recibido\n'
            '- "norm_marca": string en MAYÚSCULAS\n'
            '- "accion": "NORMALIZAR" | "SIN_MARCA" | "REVISAR"\n'
            '- "confianza": número entre 0.0 y 1.0\n'
            '- "motivo": string breve\n\n'
            "DATOS A PROCESAR:\n"
            + json.dumps(carga_prompt, ensure_ascii=False)
        )

        respuesta_ia = self.pool.generar_json(prompt)
        if not isinstance(respuesta_ia, list):
            raise ValueError("Gemini no devolvió una lista JSON.")

        mapa_ia: Dict[str, Dict[str, Any]] = {}
        duplicadas: set[str] = set()
        for item in respuesta_ia:
            if not isinstance(item, dict):
                continue
            raw_item = str(item.get("raw_marca", ""))
            if raw_item in mapa_ia:
                duplicadas.add(raw_item)
            mapa_ia[raw_item] = item

        resultados: List[Dict[str, Any]] = []
        for cand in candidatos:
            raw = str(cand["raw_marca"])
            productos_unicos = int(cand.get("productos_unicos", cand.get("productos_afectados", 0)))
            registros_analizados = int(cand.get("registros_analizados", cand.get("productos_afectados", productos_unicos)))
            productos_afectados = int(cand.get("productos_afectados", registros_analizados))
            item = mapa_ia.get(raw)

            if not item or raw in duplicadas:
                sugerida = formato_titulo_inteligente(raw) if not es_marca_basura(raw) else "SIN MARCA"
                resultados.append(
                    {
                        "raw_marca": raw,
                        "norm_marca": sugerida or raw.upper(),
                        "accion": "REVISAR",
                        "origen": "FALLBACK_LOCAL",
                        "confianza": 0.50,
                        "motivo": (
                            "Respuesta IA omitida o duplicada; requiere revisión manual"
                            if raw in duplicadas
                            else "Ítem omitido en respuesta IA; requiere revisión manual"
                        ),
                        "productos_afectados": productos_afectados,
                        "productos_unicos": productos_unicos,
                        "registros_analizados": registros_analizados,
                        "ejemplos": cand.get("ejemplos", []),
                    }
                )
                continue

            norm_cruda = str(item.get("norm_marca", "")).strip()
            norm = formato_titulo_inteligente(norm_cruda) if norm_cruda else formato_titulo_inteligente(raw)
            norm = norm or raw.strip().upper()
            accion = str(item.get("accion", "REVISAR")).strip().upper()
            motivo = str(item.get("motivo", "")).strip()
            try:
                confianza = float(item.get("confianza", 0.0))
                if not math.isfinite(confianza) or not 0.0 <= confianza <= 1.0:
                    raise ValueError("confianza fuera de rango")
            except (TypeError, ValueError):
                confianza = 0.0
                accion = "REVISAR"
                motivo = f"Confianza inválida en respuesta IA. {motivo}".strip()

            if accion not in self.ACCIONES_VALIDAS:
                accion = "REVISAR"
                motivo = f"Acción IA desconocida. {motivo}".strip()

            if accion == "SIN_MARCA" and not es_marca_basura(raw):
                # Una IA no puede borrar una marca aparentemente real por un solo contexto de SKU.
                accion = "REVISAR"
                motivo = f"Protección: IA propuso SIN_MARCA para una etiqueta no genérica. {motivo}".strip()
            elif accion == "NORMALIZAR" and confianza < self.umbral_confianza:
                accion = "REVISAR"
            elif accion == "NORMALIZAR" and _es_cambio_de_marca_distinta(raw, norm):
                # Una sustitución de marca por otra distinta requiere revisión humana, sin importar
                # el score autodeclarado por el modelo o la cantidad de SKU agrupados.
                accion = "REVISAR"
                if productos_unicos <= 1 and _es_recorte_semantico(raw, norm):
                    motivo = f"Protección: recorte de marca con evidencia de un solo EAN; requiere revisión humana. {motivo}".strip()
                else:
                    motivo = f"Protección de identidad: posible sustitución por otra marca. {motivo}".strip()
            elif (
                accion == "NORMALIZAR"
                and productos_unicos <= 1
                and _es_recorte_semantico(raw, norm)
            ):
                # La IA no puede abreviar una marca basándose en un único EAN.
                accion = "REVISAR"
                motivo = (
                    "Protección: recorte de marca con evidencia de un solo EAN; "
                    "requiere revisión humana. " + motivo
                ).strip()

            if accion == "SIN_MARCA":
                norm = "SIN MARCA"

            resultados.append(
                {
                    "raw_marca": raw,
                    "norm_marca": norm.upper(),
                    "accion": accion,
                    "origen": "GEMINI_IA",
                    "confianza": round(confianza, 3),
                    "motivo": motivo,
                    "productos_afectados": productos_afectados,
                    "productos_unicos": productos_unicos,
                    "registros_analizados": registros_analizados,
                    "ejemplos": cand.get("ejemplos", []),
                }
            )

        return resultados

# PARCHE_GLOBAL_MARCAS_V2

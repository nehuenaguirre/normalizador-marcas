"""Clasificación conservadora de relaciones entre marcas. Solo lectura; no aplica cambios."""
from __future__ import annotations

import re
import statistics
import unicodedata
from difflib import SequenceMatcher
from typing import Any

TIPOS_GENERICO = {"GENERICO", "SIN_MARCA", "SIN_DATO"}
PRIORIDAD_ALTA = "ALTO_"


def _s(value: Any) -> str:
    return str(value or "").strip()


def _tokens(value: str) -> set[str]:
    value = unicodedata.normalize("NFKD", _s(value).lower())
    value = "".join(c for c in value if not unicodedata.combining(c))
    return {x for x in re.sub(r"[^a-z0-9]+", " ", value).split() if len(x) > 1}


def _brand_key(value: str) -> str:
    value = unicodedata.normalize("NFKD", _s(value).lower())
    value = "".join(c for c in value if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]", "", value)


def similitud_marca(a: str, b: str) -> float:
    ka, kb = _brand_key(a), _brand_key(b)
    if not ka or not kb:
        return 0.0
    return round(SequenceMatcher(None, ka, kb).ratio(), 4)


def similitud_titulo(a: str, b: str) -> float:
    """Similitud de tokens y secuencia; se usa como señal, nunca como prueba."""
    a, b = _s(a), _s(b)
    if not a or not b:
        return 0.0
    ta, tb = _tokens(a), _tokens(b)
    union = ta | tb
    jaccard = len(ta & tb) / len(union) if union else 0.0
    secuencia = SequenceMatcher(None, a.lower(), b.lower()).ratio() * 0.75
    return round(max(jaccard, secuencia), 4)


def _examples(value: str) -> list[str]:
    return [x.strip() for x in _s(value).split("||") if x.strip()]


def clasificar_relacion(row: dict[str, Any]) -> dict[str, Any]:
    """Devuelve dimensiones independientes: prioridad, tipo de relación y señales."""
    a, b = _s(row.get("marca_clave_a")), _s(row.get("marca_clave_b"))
    tipos = {_s(row.get("tipo_marca_a")).upper(), _s(row.get("tipo_marca_b")).upper()}
    prioridad_origen = _s(row.get("prioridades_observadas")).upper()
    tit_a, tit_b = _examples(row.get("productos_a")), _examples(row.get("productos_b"))

    sims = [similitud_titulo(x, y) for x in tit_a for y in tit_b]
    sims_positivas = [v for v in sims if v > 0]
    sim_max = max(sims, default=0.0)
    sim_mediana = round(statistics.median(sims_positivas), 4) if sims_positivas else 0.0
    pares_con_solape = sum(v >= 0.25 for v in sims)
    cobertura = round(pares_con_solape / len(sims), 4) if sims else 0.0
    sim_brand = similitud_marca(a, b)

    es_p0 = prioridad_origen.startswith(PRIORIDAD_ALTA)
    hay_generico = bool(tipos & TIPOS_GENERICO)

    # La prioridad de identidad se calcula SIEMPRE, sin depender del tipo de marca.
    prioridad_identidad = "P0_CRITICO" if es_p0 else "P1_REVISAR_RELACION"

    if es_p0:
        tipo_relacion = "CONFLICTO_IDENTIDAD_GTIN"
        motivo = "La fuente marca prioridad ALTO; la identidad del GTIN requiere revisión aunque intervenga un genérico."
        accion = "Bloquear fusiones y normalizaciones derivadas de este vínculo hasta revisar registros fuente."
        confianza = "ALTA_EN_PRIORIDAD; IDENTIDAD_NO_RESUELTA"
    elif hay_generico:
        tipo_relacion = "MARCA_VS_GENERICO_O_SIN_MARCA"
        motivo = "Al menos un extremo es genérico, sin marca o sin dato."
        accion = "Revisar política de marca y registros fuente; no crear alias automáticamente."
        confianza = "ALTA_EN_TIPO_DE_CASO"
    elif sim_brand >= 0.90 and sim_mediana >= 0.25 and cobertura >= 0.20:
        tipo_relacion = "POSIBLE_ALIAS_TEXTUAL"
        motivo = "Las claves son muy similares y existe coincidencia distribuida en títulos; candidato, no equivalencia confirmada."
        accion = "Validar denominación comercial y fuentes independientes antes de aprobar un alias."
        confianza = "CANDIDATO; NO CONFIRMADO"
    else:
        tipo_relacion = "POSIBLE_JERARQUIA_O_MARCAS_DISTINTAS"
        motivo = "La evidencia no alcanza para afirmar equivalencia; pueden ser marcas distintas o existir jerarquía."
        accion = "Mantener identidades separadas y revisar fabricante, marca principal y submarca."
        confianza = "INDETERMINADA"

    # Campo de compatibilidad con reportes previos; ya no reemplaza las dimensiones nuevas.
    categoria_revision = tipo_relacion
    return {
        "prioridad_identidad": prioridad_identidad,
        "tipo_relacion": tipo_relacion,
        "categoria_revision": categoria_revision,
        "es_conflicto_p0": "SI" if es_p0 else "NO",
        "interviene_generico": "SI" if hay_generico else "NO",
        "similitud_marcas": sim_brand,
        "similitud_maxima_titulos": round(sim_max, 4),
        "similitud_mediana_titulos": sim_mediana,
        "cobertura_pares_titulos_ge_025": cobertura,
        "cantidad_comparaciones_titulos": len(sims),
        "cantidad_titulos_a": len(tit_a),
        "cantidad_titulos_b": len(tit_b),
        "motivo_clasificacion": motivo,
        "accion_sugerida": accion,
        "confianza_clasificacion": confianza,
        "decision_humana": "PENDIENTE",
    }

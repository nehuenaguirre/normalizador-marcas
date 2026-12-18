import re
from typing import Any, Dict, List, Optional, Tuple
from normalizador.reglas import (
    clave_canonica_busqueda,
    es_marca_basura,
    formato_titulo_inteligente,
)

SEMILLA_MARCAS_AR = [
    "COCA-COLA", "PEPSI", "SPRITE", "FANTA", "7UP", "PASO DE LOS TOROS",
    "VILLAVICENCIO", "ECO DE LOS ANDES", "VILLA DEL SUR", "BAGGIO", "CEPITA",
    "AQUARIUS", "LEVITE", "QUILMES", "BRAHMA", "STELLA ARTOIS", "ANDES ORIGEN",
    "SCHNEIDER", "IMPERIAL", "HEINEKEN", "LA SERENÍSIMA", "SANCOR", "ILOLAY",
    "TREGAR", "MILKAUT", "YOGURÍSIMO", "SER", "ACTIVIA", "DANETTE", "CASANCREM",
    "FINLANDIA", "MENDICRIM", "ARCOR", "BAGLEY", "TERRABUSI", "OREO", "PEPITOS",
    "CHOCOLINAS", "COFLER", "BON O BON", "AGUILA", "GEORGALOS", "FELFORT",
    "MAROLIO", "MOLINOS", "LUCCHETTI", "MATARAZZO", "DON VICENTE", "GALLO",
    "KNORR", "HELLMANN'S", "NATURA", "COCINERO", "LIRA", "CAÑUELAS", "PUREZA",
    "BLANCAFLOR", "FAVORITA", "BIMBO", "FARGO", "LACTAL", "TARAGÜI", "PLAYADITO",
    "AMANDA", "ROSAMONTE", "LA MERCED", "CBSÉ", "CACHAMAI", "NOBLEZA GAUCHA",
    "LA VIRGINIA", "CABRALES", "NESCAFÉ", "DOLCA", "PATY", "SWIFT", "PALADINI",
    "CAMPO AUSTRAL", "CALCHAQUÍ", "ALA", "SKIP", "VIVERE", "COMFORT", "CIF",
    "AYUDÍN", "MAGISTRAL", "POETT", "PROCÉNEX", "RAID", "FUYÍ", "OFF!",
    "DOVE", "REXONA", "AXE", "SEDAL", "PANTENE", "HEAD & SHOULDERS", "ELVIVE",
    "L'ORÉAL", "NIVEA", "COLGATE", "ORAL-B", "SENSODYNE", "PLUSBELLE",
    "PAMPERS", "HUGGIES", "BABYSEC", "ALWAYS", "KOTEX", "ELITE", "HIGIENOL", "SUSSEX",
]


class DiccionarioMarcas:
    """Gestiona mapeo_marcas de Supabase 1999 y búsqueda rápida en MAYÚSCULAS."""

    def __init__(self, filas_mapeo: Optional[List[Dict[str, Any]]] = None):
        self.exacto: Dict[str, Dict[str, str]] = {}
        self.por_clave: Dict[str, Dict[str, str]] = {}
        self.canonicas_verificadas: set[str] = set(SEMILLA_MARCAS_AR)
        self.conflictos_clave: set[str] = set()
        self._regex_inferencia: List[Tuple[str, re.Pattern]] = []

        for marca in SEMILLA_MARCAS_AR:
            clave = clave_canonica_busqueda(marca)
            if clave:
                self._registrar_clave(
                    clave,
                    {"raw_marca": marca, "norm_marca": marca.upper(), "accion": "MANTENER"},
                )

        if filas_mapeo:
            self.cargar_desde_filas(filas_mapeo)
        else:
            self._reconstruir_regex_inferencia()

    def _registrar_clave(self, clave: str, entrada: Dict[str, str]) -> None:
        actual = self.por_clave.get(clave)
        if actual and actual.get("norm_marca", "").upper() != entrada.get("norm_marca", "").upper():
            self.conflictos_clave.add(clave)
            return
        self.por_clave[clave] = entrada

    def cargar_desde_filas(self, filas: List[Dict[str, Any]]) -> None:
        for fila in filas:
            raw = str(fila.get("raw_marca") or "")
            norm_raw = str(fila.get("norm_marca") or "").strip()
            accion = str(fila.get("accion") or "NORMALIZAR").strip().upper()
            if not raw.strip() or not norm_raw:
                continue

            norm = "SIN MARCA" if accion == "SIN_MARCA" else norm_raw.upper()
            entrada = {"raw_marca": raw, "norm_marca": norm, "accion": accion}
            self.exacto[raw] = entrada

            clave = clave_canonica_busqueda(raw)
            if clave and accion != "SIN_MARCA":
                self._registrar_clave(clave, entrada)

            if accion in ("NORMALIZAR", "MANTENER", "VALIDA") and not es_marca_basura(norm):
                self.canonicas_verificadas.add(norm)

        self._reconstruir_regex_inferencia()

    def _reconstruir_regex_inferencia(self) -> None:
        ordenadas = sorted(
            [m for m in self.canonicas_verificadas if len(m.strip()) >= 3],
            key=len,
            reverse=True,
        )
        compiladas: List[Tuple[str, re.Pattern]] = []
        for marca in ordenadas:
            clave = clave_canonica_busqueda(marca)
            if len(clave) < 3:
                continue
            patron = re.compile(rf"(?:^|\s){re.escape(clave)}(?:$|\s)")
            compiladas.append((marca.upper(), patron))
        self._regex_inferencia = compiladas

    def buscar_en_diccionario(self, raw_marca: str) -> Optional[Dict[str, str]]:
        original = str(raw_marca)
        limpia = original.strip()
        if original in self.exacto:
            hit = dict(self.exacto[original])
            hit["norm_marca"] = hit["norm_marca"].upper()
            return hit
        clave = clave_canonica_busqueda(limpia)
        # Una colisión canónica también bloquea el fallback por trim; de otro modo
        # una variante con espacios podría elegir silenciosamente una de dos reglas.
        if clave and clave in self.conflictos_clave:
            return None
        if limpia in self.exacto:
            hit = dict(self.exacto[limpia])
            hit["norm_marca"] = hit["norm_marca"].upper()
            return hit
        if clave and clave in self.por_clave:
            hit = dict(self.por_clave[clave])
            hit["norm_marca"] = hit["norm_marca"].upper()
            return hit
        return None

    def inferir_desde_ejemplos(self, ejemplos_nombres: List[str]) -> Optional[str]:
        """Infere solo con consenso fuerte; un hit aislado no representa un grupo entero."""
        if not ejemplos_nombres or not self._regex_inferencia:
            return None

        evaluados = [
            clave_canonica_busqueda(nombre)
            for nombre in ejemplos_nombres[:5]
            if clave_canonica_busqueda(nombre)
        ]
        # Sin cuatro ejemplos válidos no alcanza la evidencia para asignar una marca
        # a todos los productos cuyo campo marca está vacío/genérico.
        if len(evaluados) < 4:
            return None

        conteo: Dict[str, int] = {}
        for clave_nombre in evaluados:
            for marca_canonica, patron in self._regex_inferencia:
                if patron.search(clave_nombre):
                    conteo[marca_canonica] = conteo.get(marca_canonica, 0) + 1
                    break

        # Si aparecen dos marcas canónicas diferentes, el grupo es heterogéneo.
        if len(conteo) != 1:
            return None

        mejor_marca, hits = next(iter(conteo.items()))
        minimo = max(4, int(len(evaluados) * 0.80 + 0.999))
        if hits >= minimo:
            return mejor_marca.upper()
        return None

    def registrar_nueva_regla(self, raw_marca: str, norm_marca: str, accion: str) -> None:
        norm_upper = "SIN MARCA" if accion == "SIN_MARCA" else norm_marca.strip().upper()
        entrada = {"raw_marca": raw_marca, "norm_marca": norm_upper, "accion": accion}
        self.exacto[raw_marca] = entrada
        clave = clave_canonica_busqueda(raw_marca)
        if clave and accion != "SIN_MARCA":
            self._registrar_clave(clave, entrada)
        if accion in ("NORMALIZAR", "MANTENER", "VALIDA") and not es_marca_basura(norm_upper):
            self.canonicas_verificadas.add(norm_upper)

    @staticmethod
    def sugerencia_rapida(raw_marca: str) -> str:
        return formato_titulo_inteligente(raw_marca).upper()
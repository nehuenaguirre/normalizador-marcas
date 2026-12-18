import csv
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List
from contextlib import contextmanager


class StorageLocal:
    """Persistencia SQLite local y reportes CSV/JSON con escritura atómica."""

    def __init__(self, sqlite_path: Path):
        self.sqlite_path = Path(sqlite_path).expanduser().resolve()
        self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        self._inicializar_tablas()

    def _asegurar_esquema(self, conn: sqlite3.Connection) -> None:
        """Asegura el esquema en CADA conexión que vaya a usar la auditoría.

        Esto evita que una conexión a un archivo SQLite recién creado o cambiado
        entre la inicialización y el INSERT falle con 'no such table'.
        """
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS auditoria_marcas (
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
                created_at TEXT NOT NULL,
                productos_unicos INTEGER,
                registros_analizados INTEGER
            )
            """
        )
        columnas = {
            fila[1] for fila in conn.execute("PRAGMA table_info(auditoria_marcas)")
        }
        migraciones = {
            "tipo_confianza": "ALTER TABLE auditoria_marcas ADD COLUMN tipo_confianza TEXT NOT NULL DEFAULT 'NO_CALIBRADA'",
            # Historical rows stay NULL: their unique-EAN count cannot be reconstructed
            # from the aggregate audit table without the corresponding product snapshot.
            "productos_unicos": "ALTER TABLE auditoria_marcas ADD COLUMN productos_unicos INTEGER",
            "registros_analizados": "ALTER TABLE auditoria_marcas ADD COLUMN registros_analizados INTEGER",
        }
        for columna, sql in migraciones.items():
            if columna not in columnas:
                conn.execute(sql)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_auditoria_marcas_corrida ON auditoria_marcas(corrida_id)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS cache_decisiones_ia (
                cache_key TEXT PRIMARY KEY,
                raw_marca TEXT NOT NULL,
                decision_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cache_decisiones_ia_expira ON cache_decisiones_ia(expires_at)"
        )
        conn.commit()

    @contextmanager
    def _conectar(self):
        conn = sqlite3.connect(str(self.sqlite_path), timeout=30)
        try:
            conn.execute("PRAGMA busy_timeout = 30000")
            self._asegurar_esquema(conn)
            with conn:
                yield conn
        finally:
            conn.close()

    def _inicializar_tablas(self) -> None:
        # El contexto ejecuta el aseguramiento de esquema y confirma migraciones.
        with self._conectar():
            pass

    def verificar(self) -> Dict[str, Any]:
        """Devuelve el archivo real abierto y el estado de la tabla de auditoría."""
        with self._conectar() as conn:
            cantidad = int(
                conn.execute("SELECT COUNT(*) FROM auditoria_marcas").fetchone()[0]
            )
            columnas = [
                fila[1] for fila in conn.execute("PRAGMA table_info(auditoria_marcas)")
            ]
        return {
            "sqlite_path": str(self.sqlite_path),
            "existe": self.sqlite_path.is_file(),
            "tabla": "auditoria_marcas",
            "tabla_ok": bool(columnas) and {"corrida_id", "raw_marca", "norm_marca", "accion", "origen"}.issubset(set(columnas)),
            "registros": cantidad,
            "columnas": columnas,
        }

    def registrar_corrida(
        self, corrida_id: str, decisiones: List[Dict[str, Any]], aplicado_nube: bool
    ) -> None:
        if not corrida_id:
            raise ValueError("corrida_id no puede estar vacío al registrar auditoría.")
        ahora = datetime.now(timezone.utc).isoformat()
        try:
            with self._conectar() as conn:
                for d in decisiones:
                    raw_marca = d.get("raw_marca")
                    if raw_marca is None:
                        raw_marca = "(NULL)"
                    conn.execute(
                        """
                        INSERT INTO auditoria_marcas (
                            corrida_id, raw_marca, norm_marca, accion, origen,
                            confianza, tipo_confianza, motivo, productos_afectados,
                            aplicado_nube, created_at, productos_unicos, registros_analizados
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            corrida_id,
                            str(raw_marca),
                            str(d.get("norm_marca") or ""),
                            str(d.get("accion") or "REVISAR"),
                            str(d.get("origen") or "DESCONOCIDO"),
                            float(d.get("confianza", 0.0)),
                            str(d.get("tipo_confianza", "NO_CALIBRADA")),
                            str(d.get("motivo", "")),
                            int(d.get("productos_afectados", 0)),
                            1 if d.get("aplicado_nube", aplicado_nube) else 0,
                            ahora,
                            int(d.get("productos_unicos", d.get("productos_afectados", 0))),
                            int(d.get("registros_analizados", d.get("productos_afectados", 0))),
                        ),
                    )
        except sqlite3.Error as exc:
            raise RuntimeError(
                f"No se pudo guardar la auditoría SQLite en '{self.sqlite_path}': "
                f"{type(exc).__name__}: {exc}"
            ) from exc

    def obtener_decision_ia(
        self, cache_key: str, raw_marca: str | None = None
    ) -> Dict[str, Any] | None:
        """Recupera una decisión Gemini vigente solo para la misma huella de evidencia."""
        if not cache_key:
            return None
        ahora = datetime.now(timezone.utc)
        with self._conectar() as conn:
            fila = conn.execute(
                "SELECT raw_marca, decision_json, expires_at FROM cache_decisiones_ia WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if not fila:
                return None
            raw_guardada, decision_json, expira_raw = fila
            try:
                expira = datetime.fromisoformat(str(expira_raw))
                decision = json.loads(decision_json)
            except (TypeError, ValueError, json.JSONDecodeError):
                conn.execute("DELETE FROM cache_decisiones_ia WHERE cache_key = ?", (cache_key,))
                return None
            if expira.tzinfo is None:
                expira = expira.replace(tzinfo=timezone.utc)
            if expira <= ahora or not isinstance(decision, dict):
                conn.execute("DELETE FROM cache_decisiones_ia WHERE cache_key = ?", (cache_key,))
                return None
            if raw_marca is not None and str(raw_guardada) != str(raw_marca):
                return None
            if str(decision.get("raw_marca") or "") != str(raw_guardada):
                conn.execute("DELETE FROM cache_decisiones_ia WHERE cache_key = ?", (cache_key,))
                return None
            return decision

    def guardar_decision_ia(
        self,
        cache_key: str,
        raw_marca: str,
        decision: Dict[str, Any],
        ttl_dias: int = 30,
    ) -> None:
        """Guarda la respuesta Gemini aceptada para no repetir tokens con evidencia idéntica."""
        if not cache_key or not str(raw_marca).strip():
            raise ValueError("cache_key y raw_marca son obligatorios para cachear Gemini.")
        if not isinstance(decision, dict):
            raise TypeError("La decisión Gemini debe ser un objeto.")
        ttl = max(1, int(ttl_dias))
        ahora = datetime.now(timezone.utc)
        expira = ahora + timedelta(days=ttl)
        serializada = json.dumps(decision, ensure_ascii=False, allow_nan=False)
        with self._conectar() as conn:
            conn.execute(
                """
                INSERT INTO cache_decisiones_ia (
                    cache_key, raw_marca, decision_json, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    raw_marca = excluded.raw_marca,
                    decision_json = excluded.decision_json,
                    created_at = excluded.created_at,
                    expires_at = excluded.expires_at
                """,
                (
                    cache_key,
                    str(raw_marca),
                    serializada,
                    ahora.isoformat(),
                    expira.isoformat(),
                ),
            )

    def limpiar_cache_decisiones_ia(self) -> int:
        """Elimina únicamente entradas vencidas del caché de Gemini."""
        ahora = datetime.now(timezone.utc).isoformat()
        with self._conectar() as conn:
            cursor = conn.execute(
                "DELETE FROM cache_decisiones_ia WHERE expires_at <= ?", (ahora,)
            )
            return int(cursor.rowcount)

    @staticmethod
    def _escribir_atomico(ruta: Path, escritor) -> None:
        temporal = ruta.with_name(ruta.name + ".tmp")
        try:
            escritor(temporal)
            os.replace(temporal, ruta)
        finally:
            if temporal.exists():
                temporal.unlink(missing_ok=True)

    def exportar_reportes(
        self,
        decisiones: List[Dict[str, Any]],
        auditoria_productos: List[Dict[str, Any]] | None = None,
        corrida_id: str = "",
        reglas_preparadas_mapeo_marcas: List[Dict[str, Any]] | None = None,
    ) -> Dict[str, Path]:
        carpeta = self.sqlite_path.parent
        carpeta.mkdir(parents=True, exist_ok=True)
        ruta_csv = carpeta / "reporte_ultima_corrida.csv"
        ruta_json = carpeta / "reporte_ultima_corrida.json"
        decisiones_reporte = [
            {**d, "corrida_id": corrida_id} for d in decisiones
        ]
        campos = [
            "corrida_id", "raw_marca", "raw_db", "norm_marca", "accion", "origen",
            "confianza", "tipo_confianza", "productos_afectados", "productos_unicos",
            "registros_analizados", "motivo", "aplicado_nube", "error_aplicacion", "ejemplos",
        ]

        def escribir_csv(path: Path) -> None:
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                writer = csv.DictWriter(f, fieldnames=campos, extrasaction="ignore")
                writer.writeheader()
                for d in decisiones_reporte:
                    fila = {k: d.get(k, "") for k in campos}
                    if isinstance(fila["ejemplos"], list):
                        fila["ejemplos"] = " | ".join(fila["ejemplos"][:3])
                    writer.writerow(fila)

        self._escribir_atomico(ruta_csv, escribir_csv)

        def escribir_json(path: Path) -> None:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(decisiones_reporte, f, ensure_ascii=False, indent=2)

        self._escribir_atomico(ruta_json, escribir_json)
        rutas = {"csv": ruta_csv, "json": ruta_json}

        if auditoria_productos is not None:
            sufijo = "_" + "".join(
                ch for ch in str(corrida_id) if ch.isalnum() or ch in "-_"
            ) if corrida_id else ""
            ruta_detalle = carpeta / f"auditoria_productos{sufijo}.csv"
            campos_detalle = [
                "corrida_id", "tabla_origen", "ean", "raw_marca", "nombre_producto",
                "cat1", "cat2", "norm_marca", "accion", "origen", "confianza",
                "tipo_confianza", "productos_afectados_grupo", "productos_unicos_grupo",
                "registros_analizados_grupo", "titulo_menciona_destino", "motivo_grupo",
                "ean_duplicado_en_tabla", "cantidad_registros_ean", "conflicto_marca_ean",
                "detalle_conflicto_ean", "aplicado_nube",
            ]
            filas_auditoria = [
                {**fila, "corrida_id": corrida_id} for fila in auditoria_productos
            ]

            def escribir_detalle(path: Path) -> None:
                with open(path, "w", newline="", encoding="utf-8-sig") as f:
                    writer = csv.DictWriter(
                        f, fieldnames=campos_detalle, extrasaction="ignore"
                    )
                    writer.writeheader()
                    writer.writerows(filas_auditoria)

            self._escribir_atomico(ruta_detalle, escribir_detalle)
            rutas["auditoria_productos_csv"] = ruta_detalle

            filas_revision = [
                fila for fila in filas_auditoria
                if fila.get("ean_duplicado_en_tabla") == "SI"
                or fila.get("conflicto_marca_ean") == "SI"
            ]
            if filas_revision:
                ruta_conflictos = carpeta / f"conflictos_ean{sufijo}.csv"

                def escribir_conflictos(path: Path) -> None:
                    with open(path, "w", newline="", encoding="utf-8-sig") as f:
                        writer = csv.DictWriter(
                            f, fieldnames=campos_detalle, extrasaction="ignore"
                        )
                        writer.writeheader()
                        writer.writerows(filas_revision)

                self._escribir_atomico(ruta_conflictos, escribir_conflictos)
                rutas["conflictos_ean_csv"] = ruta_conflictos
        if reglas_preparadas_mapeo_marcas is not None:
            ruta_reglas_csv = carpeta / "reglas_propuestas_ultima_corrida.csv"
            ruta_reglas_json = carpeta / "reglas_propuestas_ultima_corrida.json"
            reglas_unicas: Dict[str, Dict[str, Any]] = {}
            for regla in reglas_preparadas_mapeo_marcas:
                raw = str(regla.get("raw_marca") or "")
                norm = str(regla.get("norm_marca") or "").strip().upper()
                accion = str(regla.get("accion") or "").strip().upper()
                if not raw or not norm or accion not in ("NORMALIZAR", "MANTENER", "VALIDA", "SIN_MARCA"):
                    continue
                try:
                    confianza = float(regla.get("confianza", 0.0))
                except (TypeError, ValueError):
                    confianza = 0.0
                ejemplos = regla.get("ejemplos") or []
                motivos = regla.get("motivos_revalidacion") or []
                mapeo_previo = regla.get("mapeo_previo") or {}
                reglas_unicas[raw] = {
                    "raw_marca": raw,
                    "norm_marca": "SIN MARCA" if accion == "SIN_MARCA" else norm,
                    "accion": accion,
                    "origen": str(regla.get("origen") or "DESCONOCIDO"),
                    "confianza": confianza,
                    "productos_afectados": int(regla.get("productos_afectados") or 0),
                    "productos_unicos": int(regla.get("productos_unicos") or 0),
                    "registros_analizados": int(regla.get("registros_analizados") or 0),
                    "motivo": str(regla.get("motivo") or ""),
                    "ejemplos": [str(x) for x in ejemplos] if isinstance(ejemplos, list) else [str(ejemplos)],
                    "mapeo_previo": mapeo_previo if isinstance(mapeo_previo, dict) else {},
                    "motivos_revalidacion": [str(x) for x in motivos] if isinstance(motivos, list) else [str(motivos)],
                }
            filas_reglas = sorted(reglas_unicas.values(), key=lambda item: item["raw_marca"].casefold())

            def escribir_reglas_csv(path: Path) -> None:
                campos_reglas = [
                    "raw_marca", "norm_marca", "accion", "origen", "confianza",
                    "productos_afectados", "productos_unicos", "registros_analizados",
                    "motivo", "ejemplos", "mapeo_previo", "motivos_revalidacion",
                ]
                with open(path, "w", newline="", encoding="utf-8-sig") as f:
                    writer = csv.DictWriter(f, fieldnames=campos_reglas)
                    writer.writeheader()
                    for regla in filas_reglas:
                        fila = dict(regla)
                        fila["ejemplos"] = " | ".join(regla["ejemplos"][:5])
                        fila["mapeo_previo"] = json.dumps(
                            regla["mapeo_previo"], ensure_ascii=False, sort_keys=True
                        )
                        fila["motivos_revalidacion"] = " | ".join(
                            regla["motivos_revalidacion"]
                        )
                        writer.writerow(fila)

            self._escribir_atomico(ruta_reglas_csv, escribir_reglas_csv)

            def escribir_reglas_json(path: Path) -> None:
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(filas_reglas, f, ensure_ascii=False, indent=2)

            self._escribir_atomico(ruta_reglas_json, escribir_reglas_json)
            rutas["reglas_propuestas_csv"] = ruta_reglas_csv
            rutas["reglas_propuestas_json"] = ruta_reglas_json

        return rutas

import os
import queue
import threading
import tkinter as tk
from datetime import datetime
from tkinter import messagebox, ttk
from typing import Any, Dict, List
from core.config import Config
from core.gemini_pool import GeminiPool
from core.supabase_repo import SupabaseRepo
from normalizador.pipeline import PipelineMarcas


class VisorMarcasApp:
    # Pantalla visualizadora en tiempo real del normalizador de marcas

    def __init__(self, root: tk.Tk, config: Config):
        self.root = root
        self.config = config
        self.root.title("Normalizador de Marcas — Monitor en Tiempo Real (Supabase 1999)")
        self.root.geometry("1260x820")
        self.root.minsize(1060, 680)
        self.root.configure(bg="#0f172a")

        self.cola_eventos: queue.Queue = queue.Queue()
        self.cancel_event = threading.Event()
        self.en_ejecucion = False
        self.todas_decisiones: List[Dict[str, Any]] = []
        self.ultimo_csv = ""

        self._configurar_estilos()
        self._construir_ui()
        self._actualizar_texto_progreso_guardado()
        self._procesar_cola()

    def _configurar_estilos(self) -> None:
        style = ttk.Style()
        style.theme_use("clam")

        style.configure("TFrame", background="#0f172a")
        style.configure("Card.TFrame", background="#1e293b", relief="flat")
        style.configure("TLabel", background="#0f172a", foreground="#e2e8f0", font=("Segoe UI", 10))
        style.configure("CardTitle.TLabel", background="#1e293b", foreground="#94a3b8", font=("Segoe UI", 9, "bold"))
        style.configure("Header.TLabel", background="#0f172a", foreground="#f8fafc", font=("Segoe UI", 14, "bold"))

        style.configure(
            "Treeview",
            background="#1e293b",
            foreground="#f1f5f9",
            fieldbackground="#1e293b",
            rowheight=26,
            font=("Segoe UI", 9),
        )
        style.configure(
            "Treeview.Heading",
            background="#334155",
            foreground="#f8fafc",
            font=("Segoe UI", 9, "bold"),
        )
        style.map("Treeview", background=[("selected", "#0284c7")])

    def _construir_ui(self) -> None:
        top = ttk.Frame(self.root, padding=(14, 10))
        top.pack(fill="x")

        ttk.Label(top, text="NORMALIZADOR DE MARCAS (SUPABASE 1999)", style="Header.TLabel").pack(side="left")

        self.lbl_key_activa = tk.Label(
            top,
            text=f"Keys Gemini cargadas: {len(self.config.gemini_api_keys)}",
            bg="#1e293b",
            fg="#34d399",
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=4,
        )
        self.lbl_key_activa.pack(side="right")

        ctrl = ttk.Frame(self.root, style="Card.TFrame", padding=12)
        ctrl.pack(fill="x", padx=14, pady=(0, 10))

        ttk.Label(ctrl, text="Modo:", background="#1e293b").grid(row=0, column=0, padx=(0, 6), sticky="w")
        self.var_modo = tk.StringVar(value="DRY-RUN (Simulación segura)")
        cb_modo = ttk.Combobox(
            ctrl,
            textvariable=self.var_modo,
            values=["DRY-RUN (Simulación segura)", "APPLY BLOQUEADO (falta PK única + rollback)"],
            state="readonly",
            width=30,
        )
        cb_modo.grid(row=0, column=1, padx=(0, 14))

        ttk.Label(ctrl, text="Tabla 1999:", background="#1e293b").grid(row=0, column=2, padx=(0, 6), sticky="w")
        self.var_tabla = tk.StringVar(value="ambas")
        cb_tabla = ttk.Combobox(
            ctrl,
            textvariable=self.var_tabla,
            values=["ambas", "catalogo_completo", "productos_validos"],
            state="readonly",
            width=18,
        )
        cb_tabla.grid(row=0, column=3, padx=(0, 14))

        ttk.Label(ctrl, text="Filas/bloque:", background="#1e293b").grid(row=0, column=4, padx=(0, 6), sticky="w")
        self.var_limite = tk.StringVar(value=str(self.config.limite_productos))
        ent_limite = ttk.Entry(ctrl, textvariable=self.var_limite, width=9)
        ent_limite.grid(row=0, column=5, padx=(0, 14))

        self.var_solo_dic = tk.BooleanVar(value=False)
        chk_dic = tk.Checkbutton(
            ctrl,
            text="Solo diccionario (0 tokens)",
            variable=self.var_solo_dic,
            bg="#1e293b",
            fg="#e2e8f0",
            selectcolor="#0f172a",
            activebackground="#1e293b",
            activeforeground="#e2e8f0",
        )
        chk_dic.grid(row=0, column=6, padx=(0, 14))

        self.btn_probar = tk.Button(
            ctrl,
            text="Probar Conexión",
            command=self._iniciar_prueba_conexion,
            bg="#334155",
            fg="#f8fafc",
            relief="flat",
            padx=10,
            pady=4,
            cursor="hand2",
        )
        self.btn_probar.grid(row=0, column=7, padx=4)

        self.btn_iniciar = tk.Button(
            ctrl,
            text="Iniciar Corrida",
            command=self._iniciar_corrida,
            bg="#0284c7",
            fg="#ffffff",
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            padx=12,
            pady=4,
            cursor="hand2",
        )
        self.btn_iniciar.grid(row=0, column=8, padx=4)

        self.btn_detener = tk.Button(
            ctrl,
            text="Detener",
            command=self._detener_corrida,
            bg="#dc2626",
            fg="#ffffff",
            relief="flat",
            padx=10,
            pady=4,
            state="disabled",
            cursor="hand2",
        )
        self.btn_detener.grid(row=0, column=9, padx=4)

        self.btn_csv = tk.Button(
            ctrl,
            text="Abrir CSV",
            command=self._abrir_csv,
            bg="#059669",
            fg="#ffffff",
            relief="flat",
            padx=10,
            pady=4,
            cursor="hand2",
        )
        self.btn_csv.grid(row=0, column=10, padx=(4, 0))

        # Fila 2: Controles de barrido completo paginado
        barrido_bar = ttk.Frame(ctrl, style="Card.TFrame")
        barrido_bar.grid(row=1, column=0, columnspan=11, sticky="we", pady=(10, 0))

        # El uso normal debe cubrir la base completa; el modo muestra siempre DRY-RUN.
        self.var_barrido_completo = tk.BooleanVar(value=True)
        chk_barrido = tk.Checkbutton(
            barrido_bar,
            text="Barrer TODA la base por bloques (guarda offset y reanuda)",
            variable=self.var_barrido_completo,
            bg="#1e293b",
            fg="#38bdf8",
            font=("Segoe UI", 9, "bold"),
            selectcolor="#0f172a",
            activebackground="#1e293b",
            activeforeground="#38bdf8",
        )
        chk_barrido.pack(side="left", padx=(0, 14))

        self.var_continuo = tk.BooleanVar(value=False)
        chk_continuo = tk.Checkbutton(
            barrido_bar,
            text="Bucle continuo (espera 10 min al terminar)",
            variable=self.var_continuo,
            bg="#1e293b",
            fg="#cbd5e1",
            selectcolor="#0f172a",
            activebackground="#1e293b",
            activeforeground="#cbd5e1",
        )
        chk_continuo.pack(side="left", padx=(0, 14))

        self.btn_reiniciar_offset = tk.Button(
            barrido_bar,
            text="Reiniciar Offset (0)",
            command=self._reiniciar_offset_barrido,
            bg="#475569",
            fg="#f8fafc",
            font=("Segoe UI", 8, "bold"),
            relief="flat",
            padx=8,
            pady=2,
            cursor="hand2",
        )
        self.btn_reiniciar_offset.pack(side="left", padx=(0, 12))

        self.lbl_progreso_guardado = tk.Label(
            barrido_bar,
            text="",
            bg="#1e293b",
            fg="#94a3b8",
            font=("Segoe UI", 9),
        )
        self.lbl_progreso_guardado.pack(side="left")

        kpi_frame = ttk.Frame(self.root)
        kpi_frame.pack(fill="x", padx=14, pady=(0, 10))

        self.vars_kpi = {
            "escaneados": tk.StringVar(value="0"),
            "distintas": tk.StringVar(value="0"),
            "diccionario": tk.StringVar(value="0"),
            "ia": tk.StringVar(value="0"),
            "revisar": tk.StringVar(value="0"),
            "actualizadas_1999": tk.StringVar(value="0"),
        }
        definiciones_kpi = [
            ("Productos Escaneados", "escaneados", "#38bdf8"),
            ("Marcas Distintas", "distintas", "#a78bfa"),
            ("Diccionario / Reglas", "diccionario", "#34d399"),
            ("Resueltas Gemini IA", "ia", "#fbbf24"),
            ("Revisar / Sin Marca", "revisar", "#f87171"),
            ("Filas Editadas 1999", "actualizadas_1999", "#2dd4bf"),
        ]
        for idx, (titulo, clave, color) in enumerate(definiciones_kpi):
            card = ttk.Frame(kpi_frame, style="Card.TFrame", padding=(12, 8))
            card.grid(row=0, column=idx, sticky="nsew", padx=(0 if idx == 0 else 6, 0))
            kpi_frame.columnconfigure(idx, weight=1)
            ttk.Label(card, text=titulo, style="CardTitle.TLabel").pack(anchor="w")
            lbl = tk.Label(
                card,
                textvariable=self.vars_kpi[clave],
                bg="#1e293b",
                fg=color,
                font=("Segoe UI", 17, "bold"),
            )
            lbl.pack(anchor="w")

        prog_frame = ttk.Frame(self.root)
        prog_frame.pack(fill="x", padx=14, pady=(0, 8))
        self.lbl_estado = ttk.Label(prog_frame, text="Listo para iniciar. Verificá tu conexión o ejecutá el barrido.")
        self.lbl_estado.pack(side="left")
        self.barra = ttk.Progressbar(prog_frame, mode="determinate", length=320, maximum=100)
        self.barra.pack(side="right")

        filtro_frame = ttk.Frame(self.root)
        filtro_frame.pack(fill="x", padx=14, pady=(0, 6))

        ttk.Label(filtro_frame, text="Filtrar acción:").pack(side="left", padx=(0, 6))
        self.var_filtro_accion = tk.StringVar(value="TODAS")
        cb_filtro = ttk.Combobox(
            filtro_frame,
            textvariable=self.var_filtro_accion,
            values=["TODAS", "NORMALIZAR", "VALIDA", "MANTENER", "REVISAR", "SIN_MARCA"],
            state="readonly",
            width=15,
        )
        cb_filtro.pack(side="left", padx=(0, 14))
        cb_filtro.bind("<<ComboboxSelected>>", lambda _e: self._refrescar_tabla())

        ttk.Label(filtro_frame, text="Buscar marca/producto:").pack(side="left", padx=(0, 6))
        self.var_busqueda = tk.StringVar()
        self.var_busqueda.trace_add("write", lambda *_a: self._refrescar_tabla())
        ttk.Entry(filtro_frame, textvariable=self.var_busqueda, width=32).pack(side="left")

        tabla_frame = ttk.Frame(self.root)
        tabla_frame.pack(fill="both", expand=True, padx=14, pady=(0, 8))

        columnas = ("raw", "norm", "accion", "origen", "conf", "cant", "ejemplos")
        self.tree = ttk.Treeview(tabla_frame, columns=columnas, show="headings", selectmode="browse")

        encabezados = [
            ("raw", "Marca Original (Raw)", 180),
            ("norm", "Marca Normalizada", 180),
            ("accion", "Acción", 105),
            ("origen", "Origen", 145),
            ("conf", "Conf.", 65),
            ("cant", "EAN únicos", 75),
            ("ejemplos", "Ejemplos de Productos", 450),
        ]
        for col, texto, ancho in encabezados:
            self.tree.heading(col, text=texto)
            self.tree.column(col, width=ancho, anchor="center" if col in ("accion", "conf", "cant") else "w")

        self.tree.tag_configure("NORMALIZAR", foreground="#34d399")
        self.tree.tag_configure("VALIDA", foreground="#93c5fd")
        self.tree.tag_configure("MANTENER", foreground="#93c5fd")
        self.tree.tag_configure("REVISAR", foreground="#fbbf24")
        self.tree.tag_configure("SIN_MARCA", foreground="#f87171")

        scroll_y = ttk.Scrollbar(tabla_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll_y.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll_y.pack(side="right", fill="y")

        log_frame = ttk.Frame(self.root)
        log_frame.pack(fill="x", padx=14, pady=(0, 12))
        self.txt_log = tk.Text(
            log_frame,
            height=7,
            bg="#020617",
            fg="#cbd5e1",
            font=("Consolas", 9),
            relief="flat",
            state="disabled",
        )
        self.txt_log.pack(fill="x")

    def _actualizar_texto_progreso_guardado(self, estado: Dict[str, Any] = None) -> None:
        if estado is None:
            pipe = PipelineMarcas(self.config)
            try:
                estado = pipe.cargar_estado_barrido()
            except RuntimeError as exc:
                self.lbl_progreso_guardado.configure(
                    text="Checkpoint inválido: usa Reiniciar Offset para comenzar desde cero."
                )
                self._agregar_log(str(exc), "WARN")
                return
        tablas = estado.get("tablas_barrido") or ["catalogo_completo", "productos_validos"]
        t_idx = int(estado.get("tabla_idx", 0))
        t_nom = tablas[t_idx] if t_idx < len(tablas) else "COMPLETADO"
        offset = int(estado.get("offset", 0))
        vueltas = int(estado.get("vueltas_completadas", 0))
        self.lbl_progreso_guardado.configure(
            text=f"Punto guardado: {t_nom} @ offset {offset} (Vueltas: {vueltas})"
        )

    def _reiniciar_offset_barrido(self) -> None:
        if self.en_ejecucion:
            return
        tabla_seleccionada = self.var_tabla.get()
        descripcion_tabla = (
            "catalogo_completo y productos_validos"
            if tabla_seleccionada == "ambas" else tabla_seleccionada
        )
        if messagebox.askyesno(
            "Reiniciar progreso",
            f"¿Querés reiniciar el checkpoint de {descripcion_tabla} y comenzar desde el primer registro?",
        ):
            pipe = PipelineMarcas(self.config)
            tablas = (
                ["catalogo_completo", "productos_validos"]
                if tabla_seleccionada == "ambas" else [tabla_seleccionada]
            )
            est = pipe.reiniciar_estado_barrido(tablas)
            self._actualizar_texto_progreso_guardado(est)
            self._agregar_log("Progreso del barrido reiniciado a offset 0.", "INFO")

    def _agregar_log(self, texto: str, nivel: str = "INFO") -> None:
        hora = datetime.now().strftime("%H:%M:%S")
        self.txt_log.configure(state="normal")
        self.txt_log.insert("end", f"[{hora}] [{nivel}] {texto}\n")
        self.txt_log.see("end")
        self.txt_log.configure(state="disabled")

    def _insertar_fila_tree(self, d: Dict[str, Any]) -> None:
        accion = d.get("accion", "NORMALIZAR")
        filtro = self.var_filtro_accion.get()
        if filtro != "TODAS" and accion != filtro:
            return

        q = self.var_busqueda.get().strip().lower()
        ejemplos_str = " | ".join(d.get("ejemplos", [])[:3])
        if q:
            blob = f"{d.get('raw_marca', '')} {d.get('norm_marca', '')} {ejemplos_str}".lower()
            if q not in blob:
                return

        tag = (
            accion
            if accion in ("NORMALIZAR", "VALIDA", "MANTENER", "REVISAR", "SIN_MARCA")
            else "NORMALIZAR"
        )
        self.tree.insert(
            "",
            0,
            values=(
                d.get("raw_marca", ""),
                d.get("norm_marca", ""),
                accion,
                d.get("origen", ""),
                f"{float(d.get('confianza', 0)):.2f}",
                d.get("productos_unicos", d.get("productos_afectados", 0)),
                ejemplos_str,
            ),
            tags=(tag,),
        )
        hijos = self.tree.get_children()
        if len(hijos) > 1500:
            self.tree.delete(hijos[-1])

    def _refrescar_tabla(self) -> None:
        for item in self.tree.get_children():
            self.tree.delete(item)
        for d in self.todas_decisiones[-1500:]:
            self._insertar_fila_tree(d)

    def _set_botones_ejecucion(self, activo: bool) -> None:
        self.en_ejecucion = activo
        self.btn_iniciar.configure(state="disabled" if activo else "normal")
        self.btn_probar.configure(state="disabled" if activo else "normal")
        self.btn_reiniciar_offset.configure(state="disabled" if activo else "normal")
        self.btn_detener.configure(state="normal" if activo else "disabled")

    def _emitir_desde_hilo(self, tipo: str, datos: Dict[str, Any]) -> None:
        self.cola_eventos.put((tipo, datos))

    def _iniciar_prueba_conexion(self) -> None:
        if self.en_ejecucion:
            return
        self.config = Config.desde_env()
        self.lbl_key_activa.configure(text=f"Keys Gemini cargadas: {len(self.config.gemini_api_keys)}")
        self._set_botones_ejecucion(True)
        self._agregar_log("Verificando conexión con Supabase 1999 y las API keys de Gemini...")

        def worker() -> None:
            try:
                self.config.validar_1999()
                repo = SupabaseRepo(
                    url_1999=self.config.supabase_1999_url,
                    key_1999=self.config.supabase_1999_key,
                )
                est = repo.probar_conexion_1999()
                self._emitir_desde_hilo(
                    "log",
                    {
                        "mensaje": f"Supabase 1999 OK | Reglas en mapeo_marcas: {est['mapeo_marcas_total']}",
                        "nivel": "OK",
                    },
                )
                pool = GeminiPool(self.config.gemini_api_keys, self.config.gemini_models)
                if not pool.disponible:
                    self._emitir_desde_hilo(
                        "log",
                        {"mensaje": "No hay GEMINI_API_KEYS configuradas en .env", "nivel": "WARN"},
                    )
                else:
                    res_keys = pool.probar_todas_las_keys()
                    for r in res_keys:
                        lvl = "OK" if r["ok"] else "ERROR"
                        self._emitir_desde_hilo(
                            "log",
                            {
                                "mensaje": f"Gemini Key #{r['key_num']} ({r['key_preview']}): {r['modelo']} -> {r['detalle']}",
                                "nivel": lvl,
                            },
                        )
            except Exception as exc:
                self._emitir_desde_hilo("error", {"mensaje": str(exc)})
            finally:
                self._emitir_desde_hilo("fin_prueba", {})

        threading.Thread(target=worker, daemon=True).start()

    def _iniciar_corrida(self) -> None:
        if self.en_ejecucion:
            return

        self.config = Config.desde_env()
        self.lbl_key_activa.configure(text=f"Keys Gemini cargadas: {len(self.config.gemini_api_keys)}")
        try:
            limite = max(10, int(self.var_limite.get().strip()))
        except ValueError:
            messagebox.showerror("Límite inválido", "Ingresá un número entero válido en 'Filas/bloque'.")
            return

        apply = self.var_modo.get().startswith("APPLY")
        if apply:
            messagebox.showwarning(
                "APPLY bloqueado por seguridad",
                "Las escrituras están deshabilitadas hasta implementar actualización por PK única, auditoría por producto y rollback. Ejecutá DRY-RUN.",
            )
            self.var_modo.set("DRY-RUN (Simulación segura)")
            return
        barrido_completo = bool(self.var_barrido_completo.get())
        continuo = bool(self.var_continuo.get())

        self.todas_decisiones.clear()
        self._refrescar_tabla()
        for v in self.vars_kpi.values():
            v.set("0")
        self.barra["value"] = 0
        self.cancel_event.clear()
        self._set_botones_ejecucion(True)

        tabla = self.var_tabla.get()
        solo_dic = bool(self.var_solo_dic.get())

        def worker() -> None:
            try:
                pipeline = PipelineMarcas(
                    self.config,
                    on_evento=self._emitir_desde_hilo,
                    cancel_event=self.cancel_event,
                )
                if barrido_completo:
                    pipeline.ejecutar_barrido_completo(
                        apply=apply,
                        solo_diccionario=solo_dic,
                        tabla_objetivo=tabla,
                        tamano_bloque=limite,
                        continuo=continuo,
                    )
                else:
                    pipeline.ejecutar(
                        apply=apply,
                        solo_diccionario=solo_dic,
                        tabla_objetivo=tabla,
                        limite=limite,
                    )
            except Exception as exc:
                self._emitir_desde_hilo("error", {"mensaje": str(exc)})
            finally:
                self._emitir_desde_hilo("fin_prueba", {})

        threading.Thread(target=worker, daemon=True).start()

    def _detener_corrida(self) -> None:
        if self.en_ejecucion:
            self.cancel_event.set()
            self._agregar_log("Deteniendo al finalizar el paso actual y guardando offset...", "WARN")

    def _abrir_csv(self) -> None:
        ruta = self.ultimo_csv or str(self.config.sqlite_path.parent / "reporte_ultima_corrida.csv")
        if os.path.exists(ruta):
            os.startfile(ruta)
        else:
            messagebox.showinfo("Sin reporte aún", "Ejecutá primero una corrida para generar el reporte CSV.")

    def _procesar_cola(self) -> None:
        try:
            while True:
                tipo, datos = self.cola_eventos.get_nowait()
                if tipo == "log":
                    self._agregar_log(datos["mensaje"], datos.get("nivel", "INFO"))
                elif tipo == "estado":
                    self.lbl_estado.configure(text=datos["texto"])
                    self.barra["value"] = float(datos.get("progreso", 0))
                elif tipo == "kpis":
                    for k, val in datos.items():
                        if k in self.vars_kpi:
                            self.vars_kpi[k].set(str(val))
                elif tipo == "decision":
                    self.todas_decisiones.append(datos)
                    self._insertar_fila_tree(datos)
                elif tipo == "key_activa":
                    self.lbl_key_activa.configure(
                        text=f"Activa: Key #{datos['key_num']} ({datos['modelo']})"
                    )
                elif tipo == "progreso_barrido":
                    self._actualizar_texto_progreso_guardado(datos)
                elif tipo == "fin_corrida":
                    res = datos["resumen"]
                    self.ultimo_csv = res.get("reporte_csv", "")
                    fallas = int(res.get("errores_actualizacion_supabase_total", 0))
                    nivel = "ERROR" if fallas else "OK"
                    propuestas = res.get("reglas_propuestas_csv", "")
                    self._agregar_log(
                        f"Finalizado | Escaneados: {res['productos_escaneados']} | "
                        f"Gemini OK: {res['llamadas_gemini_ok']} | "
                        f"Reglas propuestas: {res.get('reglas_preparadas_mapeo_marcas', 0)} | "
                        f"Caché Gemini: {res.get('cache_gemini_reutilizadas', 0)} reutilizadas / "
                        f"{res.get('cache_gemini_misses', 0)} nuevas | "
                        f"Errores Supabase: {fallas} | CSV: {self.ultimo_csv} | "
                        f"Propuestas: {propuestas}",
                        nivel,
                    )
                elif tipo == "error":
                    self._agregar_log(datos["mensaje"], "ERROR")
                    messagebox.showerror("Error en ejecución", datos["mensaje"])
                elif tipo == "fin_prueba":
                    self._set_botones_ejecucion(False)
        except queue.Empty:
            pass
        finally:
            self.root.after(80, self._procesar_cola)


def iniciar_visor(config: Config) -> None:
    root = tk.Tk()
    VisorMarcasApp(root, config)
    root.mainloop()

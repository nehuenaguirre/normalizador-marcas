# Normalizador de marcas — Supabase 1999 + Gemini

Herramienta local para analizar y normalizar marcas del catálogo. Lee productos y el diccionario `mapeo_marcas` de Supabase, reúne ejemplos y categorías, y usa Gemini para proponer decisiones conservadoras. El modo normal es **DRY-RUN**: genera reportes y no modifica productos ni reglas en Supabase.

## Requisitos

- Python 3.12 o 3.13.
- Acceso al proyecto Supabase de la base 1999.
- Una o más claves de Gemini para las corridas con IA.
- Las dependencias de Python se instalan con versiones fijadas en `requirements.txt` para mantener el mismo entorno en local y en GitHub Actions.

## Instalación en Windows (PowerShell)

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Editá `.env` y completá:
- `SUPABASE_1999_URL`
- `SUPABASE_1999_KEY`
- `GEMINI_API_KEYS`

Podés colocar varias claves Gemini separadas por coma. Nunca subas el archivo `.env` al repositorio ni compartas una clave `service_role`; debe permanecer únicamente en el entorno local/backend.

## Verificar las conexiones

```powershell
python scripts/check_connections.py
```

La prueba consulta Supabase y envía una solicitud pequeña a Gemini por cada clave/modelo hasta encontrar uno disponible. No modifica datos. Para probar únicamente Supabase:

```powershell
python scripts/check_connections.py --solo-supabase
```

También existe `python main.py --probar-conexion`.

## Ejecutar

### Interfaz gráfica

```powershell
python main.py
```

El barrido completo aparece seleccionado por defecto. El modo continuo no se activa solo: debe seleccionarse expresamente.

### Consola: barrido completo de una vez

```powershell
python main.py --dry-run
```

El CLI recorre toda la base por bloques y usa checkpoint para reanudar desde el último bloque confirmado. Para cambiar el tamaño de bloque:

```powershell
python main.py --dry-run --limite 1500
```

Para comenzar nuevamente desde el primer registro y descartar el cursor guardado:

```powershell
python main.py --dry-run --reiniciar-barrido
```

Podés combinarlo con `--tabla catalogo_completo` o `--tabla productos_validos`; el checkpoint se guarda con esa selección.

### Modo muestra (limitado)

```powershell
python main.py --dry-run --muestra --limite 3000
```

`--muestra` limita la lectura a la cantidad indicada por tabla. Es una opción explícita para pruebas acotadas.

### Modo continuo

```powershell
python main.py --continuo
```

Al finalizar cada vuelta completa, espera 10 minutos, vuelve a cargar `mapeo_marcas` y reconstruye el contexto global para detectar marcas/productos nuevos. Se puede cambiar la pausa entre bloques:

```powershell
python main.py --continuo --pausa-bloques 2
```

## Validación local paso a paso

Seguí el checklist detallado de [docs/PRUEBAS_LOCALES.md](docs/PRUEBAS_LOCALES.md) antes de activar cualquier automatización. Incluye conectividad, muestra inicial, barrido completo, verificación del caché y prueba continua local.

## Preparación futura para GitHub Actions (todavía inactiva)

La plantilla está guardada en `docs/github-actions/normalizador-dry-run.yml.example`. **No es un workflow activo**: la extensión `.example` impide que GitHub Actions la ejecute y no hay ningún schedule configurado en el repositorio.

Cuando el modo local esté validado, el plan es:
1. Renombrar/copiar la plantilla a `.github/workflows/normalizador-dry-run.yml`.
2. Cargar como *Repository secrets* `SUPABASE_1999_URL`, `SUPABASE_1999_KEY` y `GEMINI_API_KEYS`.
3. Ejecutar primero manualmente con `workflow_dispatch` y revisar los reportes publicados como artifact.
4. Solo después de validar varias corridas manuales, habilitar un horario en el bloque comentado.

Cada futura ejecución de Actions hará **una sola vuelta completa** en DRY-RUN y finalizará; el schedule iniciará la siguiente. No se usará `--continuo` dentro de un runner, porque mantendría el job ocupado durante horas. La plantilla conserva únicamente el SQLite local (`data/normalizador_marcas.db`) y el checkpoint (`data/estado_barrido_completo.json`); los CSV/JSON se publican aparte como artifacts para no arrastrar reportes grandes entre ejecuciones. No incluye `--apply`, ni permisos para escribir en el repositorio.

El workflow `.github/workflows/tests.yml` sí está activo para probar cambios de código en los pull requests; no ejecuta el normalizador ni consulta Supabase/Gemini.

La caché de GitHub Actions conserva solo SQLite y checkpoint entre futuras ejecuciones: SQLite permite reutilizar decisiones Gemini y el checkpoint permite reanudar bloques. Los reportes CSV/JSON se publican como artifacts del job y no quedan en la caché persistente. La plantilla futura ejecuta una vuelta finita por job y nunca activa `APPLY`. No se debe programar hasta revisar manualmente resultados, consumo de Gemini y tiempos reales de una corrida.

## Qué revisa Gemini

Además de marcas que todavía no tienen regla, el preanálisis global reevalúa:
- reglas heredadas `SIN_MARCA` aplicadas a etiquetas que parecen comerciales;
- colisiones de claves canónicas;
- mapeos históricos donde el destino cambia la identidad textual de la marca (posibles alias, submarcas o confusiones con fabricantes);
- campos marca que parecen contener texto de producto mezclado.

Gemini recibe el destino anterior como antecedente, pero no debe asumir que es correcto. Cuando no hay evidencia suficiente, la decisión queda en `REVISAR`. Si Gemini no está disponible, las reglas históricas sospechosas tampoco se aceptan silenciosamente.

La primera corrida completa puede consumir bastantes solicitudes porque también revisa reglas históricas de alias/submarcas; el total depende de cuántas reglas sospechosas encuentre y del tamaño de lote. El tamaño predeterminado es 35 marcas por solicitud. `--solo-diccionario` evita llamadas a Gemini, pero las reglas históricas sospechosas quedan en `REVISAR` en vez de darse por válidas.

Las decisiones Gemini se guardan en el SQLite local para evitar repetir llamadas al reiniciar el programa. El caché se reutiliza solo cuando coincide la huella completa de productos de la marca, el proyecto Supabase, las tablas analizadas, el mapeo anterior, los modelos configurados y el umbral de confianza. Las entradas vencen a los 30 días; una modificación de producto invalida la huella correspondiente. El caché local está en `data/normalizador_marcas.db` y se excluye de Git.

Los reportes se guardan dentro de `data/`: `reporte_ultima_corrida.csv`, `reporte_ultima_corrida.json`, `reglas_propuestas_ultima_corrida.csv`, `reglas_propuestas_ultima_corrida.json` y reportes de auditoría por producto. El reporte de propuestas incluye marca original, destino, acción, procedencia, confianza, cantidad de productos, ejemplos, motivo y mapeo anterior cuando corresponde. Son reglas listas para evaluación posterior; no se escriben en Supabase en DRY-RUN. En la interfaz y el resumen de consola también se informan las decisiones recuperadas del caché y las consultas que necesitaron evaluación nueva.

## Importante: APPLY todavía bloqueado

Las escrituras reales en productos siguen bloqueadas intencionalmente. Las tablas tienen claves diferentes:
- `catalogo_completo`: PK `ean`.
- `productos_validos`: PK compuesta `(store_url, product_id)`.

El actualizador anterior agrupaba por marca/EAN y no respetaba esa identidad de producto, especialmente con EAN repetidos o vacíos en `productos_validos`. No ejecutes escrituras manuales basadas en esos métodos. Antes de habilitar APPLY hace falta implementar y probar actualización por PK, journal de cada cambio y rollback verificable.

## Variables principales

| Variable | Uso |
|---|---|
| `GEMINI_API_KEYS` | Claves Gemini separadas por coma |
| `GEMINI_MODELS` | Orden de modelos Gemini |
| `BATCH_SIZE_MARCAS` | Marcas por solicitud a Gemini |
| `UMBRAL_CONFIANZA` | Umbral mínimo para normalizaciones |
| `LIMITE_PRODUCTOS_POR_CORRIDA` | Tamaño de bloque; en `--muestra`, máximo por tabla |
| `SYNC_1997_ACTIVO` | Sincronización opcional con base 1997; desactivada por defecto |

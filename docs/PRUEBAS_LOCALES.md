# Plan de validación local antes de activar GitHub Actions

El objetivo es comprobar el normalizador localmente con DRY-RUN, sin modificar la tabla de productos ni el diccionario de Supabase. No actives el workflow futuro hasta cerrar estos pasos.

## 1. Preparar el entorno una sola vez

Desde PowerShell, en la carpeta raíz del repositorio:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Completar en `.env` las variables `SUPABASE_1999_URL`, `SUPABASE_1999_KEY` y `GEMINI_API_KEYS`. La clave de Supabase queda solo en el entorno local; nunca se debe subir al repositorio.

## 2. Verificar conectividad

Primero validar solo lectura de Supabase:

```powershell
python scripts/check_connections.py --solo-supabase
```

Después, validar las claves/modelos de Gemini:

```powershell
python scripts/check_connections.py
```

La última orden genera solicitudes de prueba a Gemini; hacerlo una vez antes de iniciar el barrido.

## 3. Hacer una prueba acotada

Comenzar con una muestra chica:

```powershell
python main.py --dry-run --muestra --limite 300
```

Revisar:
- `data/reporte_ultima_corrida.csv` y `.json`.
- `data/reglas_propuestas_ultima_corrida.csv` y `.json`.
- `data/auditoria_productos_*.csv`.

Prestar especial atención a las reglas que antes estaban como `SIN_MARCA`, submarcas y marcas que terminan en `REVISAR`. Las propuestas no se suben a Supabase.

## 4. Hacer una vuelta completa local

Cuando la muestra sea razonable:

```powershell
python main.py --dry-run
```

El proceso hace el inventario global, consulta Gemini solo para marcas nuevas o reglas sospechosas, y procesa las tablas por bloques. El checkpoint se guarda en `data/estado_barrido_completo.json`; si se interrumpe, volver a ejecutar el mismo comando reanuda el bloque pendiente.

Para comenzar de cero, sin borrar archivos manualmente:

```powershell
python main.py --dry-run --reiniciar-barrido
```

## 5. Verificar caché antes de repetir

Ejecutar nuevamente `python main.py --dry-run` sin cambiar los productos ni las reglas. El resumen debe mostrar decisiones Gemini reutilizadas del SQLite local. Si cambian títulos, EAN, categorías, reglas previas, modelos, umbral o versión del prompt, la huella cambia y la marca se vuelve a consultar. Las decisiones cacheadas vencen a los 30 días.

No comparar el consumo de Gemini de una corrida nueva con una repetición que usa caché: no son equivalentes. Revisar los contadores del resumen.

## 6. Probar modo continuo solo localmente

Después de validar varias corridas completas:

```powershell
python main.py --continuo
```

Este proceso queda activo localmente, hace una vuelta, espera diez minutos, vuelve a cargar el mapeo y revisa el catálogo otra vez. Para detenerlo se usa el botón Detener en la interfaz o Ctrl+C en consola.

No activar el modo continuo en GitHub Actions. La futura plantilla de Actions debe realizar una sola vuelta finita por ejecución programada y terminar, para no mantener un runner ocupado de forma indefinida.

## Condiciones para avanzar a GitHub Actions

Antes de renombrar `docs/github-actions/normalizador-dry-run.yml.example` a un workflow activo, confirmar:
- Varias vueltas completas locales sin errores de paginación, checkpoint ni auditoría SQLite.
- Las propuestas de Gemini son coherentes al revisar los ejemplos de productos, especialmente en alias/submarcas y `SIN_MARCA`.
- La segunda corrida muestra reutilización de caché.
- El tiempo real de una vuelta y el consumo de Gemini caben dentro de los límites de GitHub Actions.
- Los reportes pueden revisarse y recuperarse.

`APPLY` debe seguir deshabilitado hasta implementar y probar actualización por PK individual, bitácora por producto y rollback. Esta guía no habilita escrituras.

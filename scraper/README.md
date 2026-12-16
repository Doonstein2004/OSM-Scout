# OSM-Scout Scraper

Scraper en Python (`uv`) que sincroniza todas las ligas ojeables de Online Soccer Manager (OSM) y `World 2026` hacia Supabase consumiendo directamente la **API JSON pública de OSM** (sin Playwright ni login por correo).

Ver referencia completa de los endpoints y mapeos en [docs/osm_api.md](../docs/osm_api.md).

## Requisitos

- [uv](https://docs.astral.sh/uv/) (gestor de entorno y dependencias Python)
- Variables de entorno en `.env` (en la raíz o en `scraper/.env`):
  ```env
  SUPABASE_URL=https://<tu-proyecto>.supabase.co
  SUPABASE_KEY=<service-role-o-anon-key-con-permisos>
  ```

## Instalación

```powershell
uv sync --directory scraper
```

## Uso

### Corrida completa (146 ligas regulares + World 2026)
```powershell
uv run --directory scraper python main.py
```

### Opciones de línea de comandos

| Flag | Descripción | Ejemplo |
|---|---|---|
| `--dry-run` | Descarga y valida desde OSM sin escribir en Supabase ni `osm_data.json` | `uv run --directory scraper python main.py --dry-run` |
| `--league "<Nombre>"` | Procesa una sola liga exacta | `uv run --directory scraper python main.py --league "England"` |
| `--world-cup` | Procesa únicamente `World 2026` (`is_world_cup=True`) | `uv run --directory scraper python main.py --world-cup` |
| `--start-from "<Nombre>"` | Reanuda alfabéticamente a partir de una liga | `uv run --directory scraper python main.py --start-from "Italy"` |
| `--workers N` | Cantidad de hilos paralelos para descargar clubes por liga (default: `6`) | `uv run --directory scraper python main.py --workers 8` |

## Arquitectura y Seguridad de Datos

1. **Descarga paralela por liga (`main.py`):**
   - Obtiene `/leagueTypes`, filtra `isScoutable=True` y excluye torneos especiales (`is_special_league`).
   - Por cada liga descarga `/teams` y en paralelo (`/teams/{id}/players`) con `httpx.Client` y reintentos automáticos.
2. **Sincronización en lote por liga (`supabase_sync.py`):**
   - 1 `upsert` de liga + 1 `upsert` masivo de clubes + 1 `select` paginado de jugadores existentes + `upsert` masivo de jugadores en bloques de 500 + 1 `delete` solo para clubes con bajas o cumpleaños (`edad-1 → edad`).
   - Reduce ~100 llamadas HTTP por liga a **4–5 llamadas**.
3. **Protecciones contra borrados accidentales:**
   - Si un club reporta `had_scrape_errors=True`, se omite su limpieza de jugadores.
   - `cleanup_missing_clubs` borra clubes obsoletos de una liga solo si no hubo errores en la liga **y** los clubes a borrar no superan el **30%** del total de la liga.
4. **Logs generados:**
   - `scraper.log`: log detallado de la corrida.
   - `errors.log`: advertencias y errores.
   - `changes.log`: historial de diffs (`[+]` nuevos, `[*]` cambios de OVR/VAL/POS/EDAD, `[-]` bajas).

## Automatización con GitHub Actions

El workflow [.github/workflows/weekly-scraper.yml](../.github/workflows/weekly-scraper.yml) ejecuta el scraper automáticamente todos los **lunes a las 06:00 UTC (03:00 GMT-3)** y también permite disparos manuales (`workflow_dispatch`, con opción de `dry_run`, `league` o `world_cup`).

Para habilitarlo en GitHub, configura en **Settings → Secrets and variables → Actions**:
- `SUPABASE_URL`
- `SUPABASE_KEY`

Al finalizar cada corrida, los logs (`changes.log`, `errors.log`, `scraper.log`) se suben como artifact durante 14 días.

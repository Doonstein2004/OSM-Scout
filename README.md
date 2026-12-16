# OSM Scout Pro

Aplicación móvil y web de **OSM-Scout** para scouting inteligente en Online Soccer Manager, junto con su scraper automatizado y backend en Supabase.

## Arquitectura del Proyecto

- **[`/mobile`](./mobile)**: Aplicación React Native / Expo (Android, iOS y Web).
  - `/screens`: Pantallas principales (`ScoutScreen`, `SmartScreen`, `ChemistryScreen`, `LeaguesScreen`, `ListsScreen`, `FantasyScreen`, `WorldCupScreen`).
  - `/lib`: Cliente Supabase, resiliencia de arranque en frío (`dbWake.ts`, `http.ts`), motor de probabilidades (`scouter.ts`), caché TTL (`cache.ts`) y sincronización de listas (`savedFilters.ts`).
  - `/context`: Estado global (`StoreContext`) y suscripciones/cuotas (`SubscriptionContext`).
- **[`/scraper`](./scraper)**: Scraper en Python (`uv`) que consume la API JSON pública de OSM y sincroniza en lote con Supabase en ~5 minutos (ver [scraper/README.md](./scraper/README.md)).
- **[`/supabase`](./supabase)**: Migraciones SQL y Edge Functions (cuotas, Stripe, entitlements).
- **[`/database`](./database)**: Esquema SQL base (`leagues`, `clubs`, `players`).
- **[`/docs`](./docs)**: Documentación técnica, incluyendo la [referencia de la API de OSM](./docs/osm_api.md).

## Destacados Recientes

### ⚡ Scraper vía API JSON de OSM (6h → ~5 min)
- Migración completa desde Playwright/Chromium a la API pública `web-api.onlinesoccermanager.com/api/v1` usando `httpx` y descarga paralela por liga (ver [docs/osm_api.md](./docs/osm_api.md)).
- Sincronización a Supabase en lote por liga (~5 llamadas HTTP por liga en lugar de ~100), con tracking de diffs en `changes.log` y protecciones anti-borrado.

### 🛡️ Resiliencia ante Cold Starts de Supabase (App)
- `withDbRetry` ([mobile/lib/dbWake.ts](./mobile/lib/dbWake.ts)) y `fetchWithTimeout` ([mobile/lib/http.ts](./mobile/lib/http.ts)) con cancelación real vía `AbortSignal` para evitar acumulación de consultas colgadas.
- En `Smart` ([mobile/lib/scouter.ts](./mobile/lib/scouter.ts)), consulta primero la página 0 antes de paginar en paralelo (evita saturar la BD con 6 escaneos simultáneos en búsquedas filtradas por nacionalidad o edad).
- Aviso dinámico `DbWakingNotice` con fases de espera en `Scout`, `Smart` y `Plan (Chemistry)` para cualquier combinación de filtros.

### 📡 Rendimiento y Modo Offline (App)
- Virtualización con `FlatList` (`memo`, `initialNumToRender`, `removeClippedSubviews`).
- Caché TTL de 24h en `AsyncStorage` para ligas y clubes, más caché de última búsqueda offline.

## Tecnologías Utilizadas
- **App:** React Native (Expo), HeroUI Native, React Native Reanimated, i18next, `pnpm`.
- **Backend:** Supabase (Postgres, Auth, Edge Functions).
- **Scraper:** Python + `uv` + `httpx` + `supabase-py`.

## Instalación y Desarrollo

### App móvil / web (`pnpm`)
```powershell
cd mobile
pnpm install
pnpm exec expo start
```

### Scraper (`uv`)
```powershell
uv sync --directory scraper
uv run --directory scraper python main.py --dry-run   # prueba sin escribir en Supabase
uv run --directory scraper python main.py             # sincronización completa
```

# OSM Web API Reference (Scraper)

Documentación de los endpoints JSON públicos de Online Soccer Manager (OSM) utilizados por `scraper/main.py` para extraer ligas, clubes y plantillas sin necesidad de navegador ni login.

- **Base URL:** `https://web-api.onlinesoccermanager.com/api/v1`
- **Autenticación:** No requerida para los endpoints de `leagueTypes` (públicos vía `GET` con `Accept: application/json`).

---

## Endpoints

### 1. Listar todas las ligas
`GET /leagueTypes`

Devuelve un array con todas las ligas y torneos (~170 entradas, ~132 KB).

| Campo | Tipo | Uso en OSM-Scout |
|---|---|---|
| `id` | `int` | Identificador de liga para consultar `/teams` (ej. `51` = Albania, `2498` = World 2026) |
| `name` | `string` | Nombre de la liga (**aplicar `.strip()`**: algunas ligas traen espacios al final, ej. `"Netherlands 3rd Division "`) |
| `isScoutable` | `bool` | `true` en las 146 ligas regulares ojeables; `false` en torneos especiales (`Europe U21`, `Golden Ball`, copas, etc.) |
| `teamCount` | `int` | Cantidad de clubes en la liga |
| `type` / `leagueTypeTab` | `int` | Categoría interna de OSM |
| `lastUpdate` | `string` | Fecha de última actualización en OSM |

**Reglas de selección en el scraper:**
- **Ligas regulares:** `isScoutable == True` y `not is_special_league(name)`.
- **Mundial:** `name.strip() == "World 2026"` (se sincroniza con `is_world_cup = True`).

---

### 2. Listar clubes de una liga
`GET /leagueTypes/{leagueTypeId}/teams`

Devuelve todos los clubes de la liga.

| Campo | Tipo | Mapeo en Supabase (`clubs`) |
|---|---|---|
| `id` | `int` | ID interno del club dentro de esa liga (se usa en `/teams/{teamId}/players`) |
| `name` | `string` | `clubs.name` (con `.strip()`) |
| `goal` | `int` | `clubs.objective` (`None` si `<= 0`) |
| `budget` | `int` | `clubs.fixed_income` (entero exacto; la web lo mostraba redondeado, ej. `1350000` → `1.4M`) |
| `finance.balance` | `int` | Saldo inicial (no utilizado) |

> **Nota sobre `squad_value`:** Se calcula como la suma exacta de `value` de todos los jugadores de la plantilla.

---

### 3. Listar jugadores de un club
`GET /leagueTypes/{leagueTypeId}/teams/{teamId}/players`

Devuelve la plantilla completa del club (~25–35 jugadores, ~15–20 KB).

| Campo | Tipo | Mapeo en Supabase (`players`) |
|---|---|---|
| `name` | `string` | `players.name` (nombre corto mostrado en tablas; fallback a `fullName`) |
| `fullName` | `string` | Nombre completo (fallback si falta `name`) |
| `age` | `int` | `players.age` |
| `nationality.name` | `string` | `players.nationality` (ej. `"English"`, `"Spanish"`, `"Brazilian"`; `"N/A"` si falta) |
| `position` | `int` | `players.position` (ver tabla de mapeo abajo) |
| `specificPosition` | `int` | `players.detailed_position` (ver tabla de mapeo abajo) |
| `statAtt` | `int` | `players.attack` |
| `statDef` | `int` | `players.defense` |
| `statOvr` | `int` | Media general (usada como `overall` para Mediocampistas) |
| `value` | `int` | `players.value_amount` (entero exacto) y formateado a `players.value_str` (`11.1M`, `850K`) |

---

## Tablas de Mapeo Verificadas

### `position` → `players.position` y cálculo de `overall`

| `position` | `players.position` | Fórmula de `overall` |
|---|---|---|
| `1` | `Forwards` | `statAtt` |
| `2` | `Midfielders` | `statOvr` |
| `3` | `Defenders` | `statDef` |
| `4` | `Goalkeepers` | `statDef` |

### `specificPosition` → `players.detailed_position`

| `specificPosition` | Posición | `specificPosition` | Posición |
|---|---|---|---|
| `1` | `CAM` | `7` | `LM` |
| `2` | `CM` | `8` | `LW` |
| `3` | `CB` | `9` | `LB` |
| `4` | `ST` | `10` | `RM` |
| `5` | `CDM` | `11` | `RW` |
| `6` | `GK` | `12` | `RB` |

---

## Concurrencia y Resiliencia

- El scraper utiliza `httpx.Client` con pool de conexiones keep-alive (`max_connections=16`) y `ThreadPoolExecutor` con `6` workers por liga por defecto.
- Ante respuestas `429`, `5xx`, `522`, `524` o errores transitorios de red, reintenta hasta 4 veces con backoff lineal (`1.5s`, `3.0s`, `4.5s`).
- Rendimiento medido en producción: **~2 minutos** para descargar las 146 ligas regulares + World 2026 (~65.000 jugadores).

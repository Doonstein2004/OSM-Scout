import os
import json
import re
import time
import logging
from datetime import datetime, timezone
from playwright.sync_api import sync_playwright, TimeoutError
from utils import login_to_osm, handle_popups, safe_navigate, BrowserCrashError, is_browser_crash
from supabase_sync import sync_to_supabase, cleanup_missing_clubs
import dotenv

# Configuración de Logging
log_filename = "scraper.log"
error_filename = "errors.log"

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)

# Handler para ARCHIVO (Todo el detalle)
file_handler = logging.FileHandler(log_filename, encoding='utf-8')
file_handler.setLevel(logging.DEBUG)
file_handler.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(message)s'))

# Handler para TERMINAL (Solo lo esencial)
console_handler = logging.StreamHandler()
console_handler.setLevel(logging.INFO)
console_handler.setFormatter(logging.Formatter('%(message)s'))

# Handler específico para ERRORES y ADVERTENCIAS en archivo separado
error_handler = logging.FileHandler(error_filename, encoding='utf-8')
error_handler.setLevel(logging.WARNING)
error_handler.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] (%(filename)s:%(lineno)d) %(message)s'))

logger.addHandler(file_handler)
logger.addHandler(console_handler)
logger.addHandler(error_handler)

dotenv.load_dotenv()

def is_special_league(league_name):
    name_lower = league_name.lower()
    special_keywords = [
        "history", "champions", "tournament", "battle", "royale",
        "fantasy", "cup", "team of the season", "quarter-finals",
        "semi-finals", "final", "community", "stars", "boss", "winner",
        "nation's finest"
    ]
    if any(keyword in name_lower for keyword in special_keywords):
        return True
        
    # Buscar patrones de temporadas (ej: 16/17, 25/26) o años de 4 dígitos (ej: 2026, 1996)
    if re.search(r'\d{2}/\d{2}|\b(?:19|20)\d{2}\b', league_name):
        return True
        
    return False


# Configuración para empezar desde una liga específica (poner None para empezar desde el principio)
START_FROM = None

def parse_value_string(value_str):
    if not isinstance(value_str, str): return 0, "N/A"
    clean_str = value_str.upper().strip().replace(',', '')
    clean_str = re.sub(r'[^\d.MK]', '', clean_str)
    
    value = 0
    if 'M' in clean_str:
        try: value = float(clean_str.replace('M', '')) * 1_000_000
        except: pass
    elif 'K' in clean_str:
        try: value = float(clean_str.replace('K', '')) * 1_000
        except: pass
    else:
        try: value = float(clean_str)
        except: pass
    return value, value_str

def normalize_club_name(name: str) -> str:
    """Normaliza variantes de nombres de club para evitar duplicados en DB.
    Agregar aliases aquí si el scraper captura un nombre inconsistente vs la BD."""
    _ALIASES: dict[str, str] = {
        # Ejemplo: "NombreIncorrecto": "NombreCorrecto",
    }
    return _ALIASES.get(name, name)

def parse_player_data(page, expected_club):
    """Returns (players, had_row_errors). had_row_errors=True means at least one
    player row failed to parse — callers should skip DB cleanup to avoid
    incorrectly deleting players that were missed due to transient errors."""
    players = []
    had_row_errors = False
    logger.debug(f"    🔍 Iniciando extracción de jugadores para: {expected_club}")
    try:
        header_selector = 'h2[data-bind="text: name"]'
        try:
            safe_club = expected_club.replace('"', '\\"')
            page.wait_for_selector(f'{header_selector}:has-text("{safe_club}")', timeout=12000)
            actual_name = page.locator(header_selector).inner_text().strip()
            logger.debug(f"    ✅ Confirmado: Estamos en la página de {actual_name}")
        except Exception:
            logger.warning(f"    ⚠️ No se pudo confirmar el header '{expected_club}' con el selector H2. Intentando continuar...")
            page.wait_for_selector("table.table-sticky", timeout=10000)

        table = page.locator("table.table-sticky")
        theads = table.locator("thead")
        tbodies = table.locator("tbody")

        for i in range(theads.count()):
            category = theads.nth(i).locator("th").first.inner_text().strip()
            rows = tbodies.nth(i).locator("tr")
            for r in range(rows.count()):
                row = rows.nth(r)
                try:
                    # Leer todos los datos de la fila en un único call JS atómico.
                    # Evita el problema de stale locators: si Playwright re-consulta el DOM
                    # entre llamadas separadas y la tabla re-renderizó, los datos se mezclan
                    # entre filas distintas (ej: nombre de Grealish con stats de Haaland).
                    d = row.evaluate("""
                        el => {
                            const nameEl = el.querySelector('td.td-player-name span.semi-bold');
                            if (!nameEl) return null;
                            const tds = Array.from(el.querySelectorAll('td'));
                            const flagEl = tds[3] ? tds[3].querySelector('span.flag-icon') : null;
                            const valEl  = el.querySelector('td.td-price span.club-funds-amount');
                            return {
                                name:       nameEl.innerText.trim(),
                                pos_detail: (tds[1] || {}).innerText?.trim() || '',
                                age:        (tds[2] || {}).innerText?.trim() || '',
                                nationality: flagEl ? (flagEl.getAttribute('title') || 'N/A') : 'N/A',
                                att:        (tds[5] || {}).innerText?.trim() || '',
                                defe:       (tds[6] || {}).innerText?.trim() || '',
                                ovr:        (tds[7] || {}).innerText?.trim() || '',
                                val_str:    valEl ? valEl.innerText.trim() : 'N/A',
                            };
                        }
                    """)

                    if not d or not d.get("name"):
                        continue

                    name       = d["name"]
                    pos_detail = d["pos_detail"]
                    age        = int(d["age"]) if d["age"].isdigit() else None
                    if age is None:
                        continue  # fila de cabecera o vacía
                    nationality = d["nationality"]
                    att      = int(d["att"])  if d["att"].isdigit()  else 0
                    defe     = int(d["defe"]) if d["defe"].isdigit() else 0
                    ovr_stat = int(d["ovr"])  if d["ovr"].isdigit()  else 0
                    val_str  = d["val_str"]
                    val_amount, _ = parse_value_string(val_str)

                    final_overall = att if "Forward" in category else ovr_stat if "Midfielder" in category else defe

                    player_obj = {
                        "name": name, "position": category, "detailed_position": pos_detail,
                        "age": age, "nationality": nationality, "attack": att, "defense": defe,
                        "overall": final_overall, "value_amount": val_amount, "value_str": val_str
                    }
                    players.append(player_obj)
                    logger.debug(f"      - {name} ({pos_detail}) | OVR: {final_overall}")
                except Exception as e:
                    had_row_errors = True
                    logger.warning(f"      ❌ Fila omitida en {category}: {e}")

            logger.debug(f"    📊 {category}: {rows.count()} filas -> {len([p for p in players if p['position'] == category])} válidos.")

        return players, had_row_errors
    except Exception as e:
        logger.error(f"    💥 Error crítico extrayendo jugadores: {e}")
        return [], True

def scrape_osm(email):
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context()
        page = context.new_page()

        if not login_to_osm(page, email):
            logger.error("❌ Login fallido.")
            return

        logger.info("✅ Login exitoso. Iniciando scrape...")
        if not safe_navigate(page, "https://en.onlinesoccermanager.com/LeagueTypes", "table#leaguetypes-table"):
            logger.error("❌ No se pudo cargar la lista de ligas.")
            return
        
        leagues_data_final = []
        league_rows = page.locator("table#leaguetypes-table tbody tr.clickable")
        num_leagues = league_rows.count()
        found_start = False if START_FROM else True
        
        for i in range(num_leagues):
            try:
                row = page.locator("table#leaguetypes-table tbody tr.clickable").nth(i)
                league_name = row.locator("td span.semi-bold").inner_text().strip()
                
                if is_special_league(league_name):
                    logger.info(f"⏭️ Saltando Liga Especial: {league_name}")
                    continue

                if not found_start:
                    if START_FROM.lower() in league_name.lower():
                        found_start = True
                        logger.info(f"📍 Punto de inicio encontrado: {league_name}")
                    else:
                        logger.debug(f"⏭️ Saltando (buscando {START_FROM}): {league_name}")
                        continue

                country = league_name.split(' 1st')[0].split(' 2nd')[0].split(' Division')[0].strip()
                logger.info(f"\n🏆 Liga: {league_name} | País: {country}")
                row.click()
                
                page.wait_for_selector("table#leaguetypes-table thead th", timeout=30000)
                league_url = page.url # Guardar URL para recuperación
                logger.debug(f"    🔗 URL de la Liga: {league_url}")
                
                headers = page.locator("table#leaguetypes-table thead th")
                header_map = {"club": 0, "obj": 1, "val": 2, "inc": 3}
                for h in range(headers.count()):
                    txt = headers.nth(h).inner_text().lower().strip()
                    if "club" in txt: header_map["club"] = h
                    elif "obj" in txt or "goal" in txt: header_map["obj"] = h
                    elif "val" in txt: header_map["val"] = h
                    elif "inc" in txt or "funds" in txt: header_map["inc"] = h

                # Marca de tiempo ANTES de tocar ningún club de esta liga — es el
                # corte que usa cleanup_missing_clubs() para decidir qué clubes
                # no se tocaron en esta corrida (y por lo tanto ya no existen).
                league_started_at = datetime.now(timezone.utc).isoformat()
                # Se pone en True ante cualquier señal de que la lista de clubes
                # o su procesamiento no fue completo/confiable — desactiva la
                # limpieza de clubes faltantes para esta liga si ocurre.
                league_had_errors = False

                # Paso 1: Obtener la lista de nombres de todos los clubes primero.
                # Usamos evaluate_all() para leer TODAS las filas en una sola
                # llamada JS atómica sobre el DOM tal como está en ese instante —
                # no un .nth(i).evaluate() por fila en un loop de Python, que deja
                # una ventana entre cada llamada para que la tabla (Knockout.js)
                # se re-renderice a mitad de camino y una fila se lea dos veces
                # (a costa de que otra nunca se lea). Eso fue justamente la causa
                # real de los "club duplicado" con listas que no tenían ningún
                # duplicado real — no un problema de los datos de OSM.
                # Matchea SOLO 'text: name' y no 'text: nameShort', etc. que
                # comparten el prefijo.
                _NAMES_BIND_JS = """
                    (rows, colIndex) => rows.map(row => {
                        const cell = row.querySelectorAll('td')[colIndex];
                        if (!cell) return null;
                        const spans = Array.from(cell.querySelectorAll('span[data-bind]'));
                        const span = spans.find(s => {
                            const b = s.getAttribute('data-bind') || '';
                            // Buscar 'text: name' seguido de coma, espacio o fin de string
                            // para evitar matchear 'text: nameShort', 'text: nameInitials', etc.
                            return /(?:^|[,]\\s*)text:\\s*name(?:\\s*[,]|$)/.test(b);
                        });
                        return span ? span.innerText.trim() : null;
                    })
                """
                rows_loc = page.locator("table#leaguetypes-table tbody tr.clickable")
                raw_names = rows_loc.evaluate_all(_NAMES_BIND_JS, header_map["club"])
                club_names = [name for name in raw_names if name]
                
                # La tabla puede devolver el mismo club dos veces (fila duplicada
                # del lado de OSM, o el DOM no había terminado de re-renderizar
                # cuando se leyó). Si eso pasa, un "cupo" de la lista se gasta
                # reprocesando un club ya visto en vez del club real que
                # correspondía a esa fila — dejando ese otro club sin tocar en
                # esta corrida. No hay forma de saber CUÁL quedó afuera, así que
                # esta corrida deja de ser confiable para borrar "lo que falta".
                seen_names = set()
                deduped_names = []
                for name in club_names:
                    if name in seen_names:
                        logger.warning(f"    ⚠️ Club duplicado en la lista de la liga: {name} — la lista puede estar incompleta.")
                        league_had_errors = True
                        continue
                    seen_names.add(name)
                    deduped_names.append(name)
                club_names = deduped_names

                num_clubs = len(club_names)
                logger.debug(f"    📋 Lista de clubes detectada ({num_clubs}): {', '.join(club_names[:5])}...")

                clubs_in_league = []

                for j, club_target in enumerate(club_names):
                    max_retries = 3
                    club_name = club_target 
                    for attempt in range(max_retries):
                        try:
                            # Buscar la fila que contiene exactamente este nombre de club
                            # Usamos comillas dobles y escape para nombres con apóstrofes
                            safe_target = club_target.replace('"', '\\"')
                            current_club_row = page.locator(f"table#leaguetypes-table tbody tr.clickable:has(span[data-bind*='text: name']:text-is(\"{safe_target}\"))").first
                            
                            if not current_club_row.is_visible(timeout=5000):
                                logger.warning(f"    ⚠️ No se visualiza la fila de {club_target}. Recargando liga...")
                                if not safe_navigate(page, league_url, "table#leaguetypes-table"):
                                    raise Exception("No se pudo recargar la liga.")
                                handle_popups(page)
                                current_club_row = page.locator(f"table#leaguetypes-table tbody tr.clickable:has(span[data-bind*='text: name']:text-is(\"{safe_target}\"))").first

                            current_club_row.scroll_into_view_if_needed()
                            tds = current_club_row.locator("td")
                            
                            # Re-extraer datos de la fila (objetivo, valores)
                            objective = tds.nth(header_map["obj"]).inner_text().strip()
                            
                            squad_val_str = ""
                            for _ in range(5):
                                squad_val_str = tds.nth(header_map["val"]).inner_text().strip()
                                if squad_val_str: break
                                time.sleep(0.5)
                            
                            fixed_income_str = ""
                            if tds.count() > header_map["inc"]:
                                for _ in range(3):
                                    fixed_income_str = tds.nth(header_map["inc"]).inner_text().strip()
                                    if fixed_income_str: break
                                    time.sleep(0.3)

                            logger.info(f"  ➡️ Procesando Club {j+1}/{num_clubs}: {club_name} | Intento {attempt+1}")
                            current_club_row.click()
                            
                            # Verificación de carga
                            header_selector = 'h2[data-bind="text: name"]'
                            safe_club_name = club_name.replace('"', '\\"')
                            try:
                                page.wait_for_selector(f'{header_selector}:has-text("{safe_club_name}")', timeout=12000)
                            except:
                                handle_popups(page)
                                # Evitar click_force si ya estamos en la página del equipo
                                if "LeagueTypes/Team" not in page.url:
                                    current_club_row.click(force=True, timeout=5000)
                                page.wait_for_selector(f'{header_selector}:has-text("{safe_club_name}")', timeout=15000)

                            players, had_row_errors = parse_player_data(page, club_name)
                            if not players:
                                raise Exception("No se pudieron extraer jugadores.")

                            # Leer el h2 de la página del equipo y usarlo como nombre
                            # canónico en DB SOLO si club_name es una versión abreviada:
                            # club_name in h2_name  →  "Paris" in "Paris Saint-Germain"  ✓
                            # club_name == h2_name  →  "Manchester City" == "Manchester City" ✓
                            # h2_name abreviado     →  "Manchester City" in "Man City"   ✗ (no aplica)
                            try:
                                h2_text = page.locator('h2[data-bind="text: name"]').inner_text(timeout=5000).strip()
                                if h2_text and club_name in h2_text:
                                    club_name = h2_text
                            except Exception:
                                pass  # Mantener club_name original si falla la lectura

                            club_data = {
                                "name": club_name, "objective": objective, "squad_value": squad_val_str,
                                "fixed_income": fixed_income_str, "players": players,
                                "had_scrape_errors": had_row_errors
                            }
                            clubs_in_league.append(club_data)
                            
                            # Sync Supabase
                            sync_to_supabase([{
                                "league_name": league_name, "country": country, "clubs": [club_data]
                            }])
                            
                            # Volver atrás
                            page.go_back(wait_until="domcontentloaded", timeout=20000)
                            page.wait_for_selector("table#leaguetypes-table", timeout=15000)
                            break # Exito!
                        except Exception as e:
                            error_str = str(e)
                            # Browser crash → surface immediately, no recovery possible
                            if is_browser_crash(error_str):
                                raise BrowserCrashError(error_str)

                            logger.error(f"    ❌ Error en club {j} (Intento {attempt+1}): {e}")
                            if attempt == max_retries - 1:
                                logger.error(f"    ‼️ Fallo definitivo en {club_name}")
                                # This club never made it into clubs_in_league, so
                                # it'll look "missing" to cleanup_missing_clubs —
                                # but it's missing because the scrape failed on
                                # it, not because it's actually gone.
                                league_had_errors = True

                            handle_popups(page)
                            logger.info(f"    🔄 Intentando recuperar navegando a: {league_url}")
                            if not safe_navigate(page, league_url, "table#leaguetypes-table"):
                                logger.error(f"    💥 Fallo crítico recuperando liga {league_url}")
                                raise Exception(f"No se pudo recuperar la navegación a la liga.")
                            time.sleep(2)

                leagues_data_final.append({"league_name": league_name, "clubs": clubs_in_league})

                # Borra los clubes de esta liga que no se tocaron desde que
                # empezamos a procesarla — es decir, ya no están en su lista de
                # clubes actual. Solo si nada dio señales de que la corrida fue
                # incompleta (club duplicado en la lista, o algún club falló
                # definitivamente).
                if not league_had_errors:
                    cleanup_missing_clubs(league_name, league_started_at)

                # Ir a la lista de ligas
                if not safe_navigate(page, "https://en.onlinesoccermanager.com/LeagueTypes", "table#leaguetypes-table"):
                    logger.warning("    ⚠️ No se pudo volver a la lista de ligas normalmente.")

            except BrowserCrashError as crash_err:
                logger.error(f"💀 Browser crash en liga {i}. Reiniciando browser...")
                try:
                    browser.close()
                except Exception:
                    pass
                try:
                    browser = p.chromium.launch(headless=True)
                    context = browser.new_context()
                    page = context.new_page()
                    logger.info("🔄 Nuevo browser iniciado. Re-autenticando...")
                    if not login_to_osm(page, email):
                        logger.error("❌ Re-login fallido tras crash. Abortando scrape.")
                        break
                    if not safe_navigate(page, "https://en.onlinesoccermanager.com/LeagueTypes", "table#leaguetypes-table"):
                        logger.error("❌ No se pudo recargar lista de ligas. Abortando.")
                        break
                    logger.info(f"✅ Browser reiniciado. Retomando desde liga {i+1}...")
                except Exception as restart_err:
                    logger.error(f"💥 Fallo fatal al reiniciar browser: {restart_err}. Abortando.")
                    break
            except Exception as e:
                logger.error(f"💥 Error grave en liga {i}: {e}")
                logger.info("    ⏳ Esperando 15s para estabilizar conexión...")
                time.sleep(15)
                safe_navigate(page, "https://en.onlinesoccermanager.com/LeagueTypes", "table#leaguetypes-table", max_retries=5)

        # Final save
        with open("osm_data.json", "w", encoding="utf-8") as f:
            json.dump(leagues_data_final, f, indent=4, ensure_ascii=False)

        scrape_world_cup(page)
        logger.info("✨ Scrape completado.")
        browser.close()

def scrape_world_cup(page):
    """Scrape específico para World 2026, aislado del ojeador normal."""
    WORLD_CUP_NAME = "World 2026"
    logger.info(f"\n🌍 Iniciando scrape del {WORLD_CUP_NAME}...")

    if not safe_navigate(page, "https://en.onlinesoccermanager.com/LeagueTypes", "table#leaguetypes-table"):
        logger.error("❌ No se pudo cargar la lista de ligas para el Mundial.")
        return

    league_rows = page.locator("table#leaguetypes-table tbody tr.clickable")
    num_leagues = league_rows.count()
    world_cup_row = None

    for i in range(num_leagues):
        row = page.locator("table#leaguetypes-table tbody tr.clickable").nth(i)
        name = row.locator("td span.semi-bold").inner_text().strip()
        if name == WORLD_CUP_NAME:
            world_cup_row = row
            logger.info(f"✅ Encontrado: {WORLD_CUP_NAME}")
            break

    if not world_cup_row:
        logger.error(f"❌ No se encontró '{WORLD_CUP_NAME}' en la lista de ligas.")
        return

    world_cup_row.click()
    page.wait_for_selector("table#leaguetypes-table thead th", timeout=30000)
    league_url = page.url

    # Detect column positions dynamically (same as regular scraper)
    header_map = {"club": 0, "obj": 1, "val": 2, "inc": 3}
    headers = page.locator("table#leaguetypes-table thead th")
    for h in range(headers.count()):
        txt = headers.nth(h).inner_text().lower().strip()
        if "club" in txt or "team" in txt or "name" in txt:
            header_map["club"] = h
        elif "obj" in txt or "goal" in txt:
            header_map["obj"] = h
        elif "val" in txt:
            header_map["val"] = h
        elif "inc" in txt or "funds" in txt or "budget" in txt:
            header_map["inc"] = h
    logger.debug(f"  📋 Header map Mundial: {header_map}")

    club_names = []
    rows_loc = page.locator("table#leaguetypes-table tbody tr.clickable")
    for c_idx in range(rows_loc.count()):
        name = rows_loc.nth(c_idx).locator("td").nth(header_map["club"]).locator("span[data-bind*='text: name']").inner_text().strip()
        if name:
            club_names.append(name)

    logger.info(f"🌍 {len(club_names)} selecciones encontradas en {WORLD_CUP_NAME}")
    clubs_data = []

    for j, club_target in enumerate(club_names):
        max_retries = 3
        for attempt in range(max_retries):
            try:
                safe_target = club_target.replace('"', '\\"')
                club_row = page.locator(f"table#leaguetypes-table tbody tr.clickable:has(span[data-bind*='text: name']:text-is(\"{safe_target}\"))").first
                if not club_row.is_visible(timeout=5000):
                    safe_navigate(page, league_url, "table#leaguetypes-table")
                    club_row = page.locator(f"table#leaguetypes-table tbody tr.clickable:has(span[data-bind*='text: name']:text-is(\"{safe_target}\"))").first

                club_row.scroll_into_view_if_needed()
                tds = club_row.locator("td")

                # Objective (may not exist for national teams)
                objective = ""
                if tds.count() > header_map["obj"]:
                    try:
                        objective = tds.nth(header_map["obj"]).inner_text(timeout=2000).strip()
                    except Exception:
                        pass

                # Squad value — retry loop, value loads dynamically
                squad_val_str = ""
                for _ in range(6):
                    try:
                        squad_val_str = tds.nth(header_map["val"]).inner_text(timeout=2000).strip()
                    except Exception:
                        pass
                    if squad_val_str and squad_val_str not in ("0", "-", ""):
                        break
                    time.sleep(0.5)

                # Fixed income / budget
                fixed_income_str = "0"
                if tds.count() > header_map["inc"]:
                    for _ in range(3):
                        try:
                            fixed_income_str = tds.nth(header_map["inc"]).inner_text(timeout=2000).strip()
                        except Exception:
                            pass
                        if fixed_income_str:
                            break
                        time.sleep(0.3)

                logger.info(f"  🌍 Selección {j+1}/{len(club_names)}: {club_target} | Valor: {squad_val_str} | Obj: {objective}")
                club_row.click()

                players, had_row_errors = parse_player_data(page, club_target)
                if not players:
                    raise Exception("Sin jugadores.")

                # Usar club_target como nombre canónico — el h2 puede ser abreviado.
                club_data = {
                    "name": club_target, "objective": objective,
                    "squad_value": squad_val_str, "fixed_income": fixed_income_str,
                    "players": players, "had_scrape_errors": had_row_errors
                }
                clubs_data.append(club_data)

                sync_to_supabase([{
                    "league_name": WORLD_CUP_NAME,
                    "country": "World",
                    "clubs": [club_data]
                }], is_world_cup=True)

                page.go_back(wait_until="domcontentloaded", timeout=20000)
                page.wait_for_selector("table#leaguetypes-table", timeout=15000)
                break
            except BrowserCrashError:
                raise
            except Exception as e:
                logger.error(f"  ❌ Error en selección {club_target} (intento {attempt+1}): {e}")
                handle_popups(page)
                safe_navigate(page, league_url, "table#leaguetypes-table")
                time.sleep(2)

    logger.info(f"✅ Mundial scrapeado: {len(clubs_data)} selecciones.")


if __name__ == "__main__":
    import sys
    EMAIL = os.getenv("OSM_EMAIL")
    if not EMAIL:
        logger.error("❌ Falta OSM_EMAIL en el entorno.")
        sys.exit(1)

    if "--world-cup" in sys.argv:
        # Solo scraper del Mundial — útil para re-sincronizar sin correr ligas normales
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context()
            page = context.new_page()
            if login_to_osm(page, EMAIL):
                scrape_world_cup(page)
            else:
                logger.error("❌ Login fallido.")
            browser.close()
    else:
        scrape_osm(EMAIL)

import argparse
import json
import logging
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import dotenv
import httpx

from supabase_sync import cleanup_missing_clubs, sync_to_supabase

# Configuración de Logging
log_filename = "scraper.log"
error_filename = "errors.log"

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)

file_handler = logging.FileHandler(log_filename, encoding="utf-8")
file_handler.setLevel(logging.DEBUG)
file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))

console_handler = logging.StreamHandler()
console_handler.setLevel(logging.INFO)
console_handler.setFormatter(logging.Formatter("%(message)s"))

error_handler = logging.FileHandler(error_filename, encoding="utf-8")
error_handler.setLevel(logging.WARNING)
error_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] (%(filename)s:%(lineno)d) %(message)s"))

logger.addHandler(file_handler)
logger.addHandler(console_handler)
logger.addHandler(error_handler)

dotenv.load_dotenv()

OSM_API_BASE = "https://web-api.onlinesoccermanager.com/api/v1"
WORLD_CUP_NAME = "World 2026"
DEFAULT_WORKERS = 6

# Configuración para empezar desde una liga específica (None para empezar desde el principio)
START_FROM: Optional[str] = None

# Mapeo verificado contra los datos renderizados por OSM en osm_data.json
POSITION_MAP: Dict[int, str] = {
    1: "Forwards",
    2: "Midfielders",
    3: "Defenders",
    4: "Goalkeepers",
}

SPECIFIC_POSITION_MAP: Dict[int, str] = {
    1: "CAM",
    2: "CM",
    3: "CB",
    4: "ST",
    5: "CDM",
    6: "GK",
    7: "LM",
    8: "LW",
    9: "LB",
    10: "RM",
    11: "RW",
    12: "RB",
}


def is_special_league(league_name: str) -> bool:
    name_lower = league_name.lower()
    special_keywords = [
        "history", "champions", "tournament", "battle", "royale",
        "fantasy", "cup", "team of the season", "quarter-finals",
        "semi-finals", "final", "community", "stars", "boss", "winner",
    ]
    if any(keyword in name_lower for keyword in special_keywords):
        return True
    if re.search(r"\d{2}/\d{2}|\b(?:19|20)\d{2}\b", league_name):
        return True
    return False


def format_value_str(value_amount: int) -> str:
    if value_amount >= 1_000_000:
        return f"{value_amount / 1_000_000:.1f}M"
    if value_amount >= 1_000:
        return f"{round(value_amount / 1_000)}K"
    return str(value_amount)


def normalize_club_name(name: str) -> str:
    """Normaliza variantes de nombres de club para evitar duplicados en DB."""
    aliases: Dict[str, str] = {
        # Ejemplo: "NombreIncorrecto": "NombreCorrecto",
    }
    clean = name.strip()
    return aliases.get(clean, clean)


def build_http_client() -> httpx.Client:
    return httpx.Client(
        base_url=OSM_API_BASE,
        timeout=httpx.Timeout(20.0, connect=10.0),
        limits=httpx.Limits(max_connections=16, max_keepalive_connections=10),
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "application/json",
        },
        follow_redirects=True,
    )


def api_get_json(client: httpx.Client, path: str, max_retries: int = 4) -> Any:
    last_err: Optional[Exception] = None
    for attempt in range(1, max_retries + 1):
        try:
            resp = client.get(path)
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code in (429, 500, 502, 503, 504, 522, 524):
                wait = 1.5 * attempt
                logger.warning(f"  ⚠️ HTTP {resp.status_code} en {path} (intento {attempt}/{max_retries}), esperando {wait:.1f}s...")
                time.sleep(wait)
                continue
            resp.raise_for_status()
        except Exception as e:
            last_err = e
            if attempt < max_retries:
                wait = 1.5 * attempt
                logger.warning(f"  ⚠️ Error en {path} (intento {attempt}/{max_retries}): {e} — reintentando en {wait:.1f}s...")
                time.sleep(wait)
            else:
                raise
    if last_err:
        raise last_err
    raise RuntimeError(f"No se pudo obtener {path} tras {max_retries} intentos")


def transform_player(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    name = (raw.get("name") or raw.get("fullName") or "").strip()
    age = raw.get("age")
    if not name or not isinstance(age, int):
        return None

    pos_id = raw.get("position")
    spec_id = raw.get("specificPosition")
    category = POSITION_MAP.get(pos_id, "Unknown")
    pos_detail = SPECIFIC_POSITION_MAP.get(spec_id, "")

    att = int(raw.get("statAtt") or 0)
    defe = int(raw.get("statDef") or 0)
    ovr_stat = int(raw.get("statOvr") or 0)
    final_overall = att if pos_id == 1 else (ovr_stat if pos_id == 2 else defe)

    val_amount = int(raw.get("value") or 0)
    val_str = format_value_str(val_amount)

    nat_obj = raw.get("nationality")
    nationality = (nat_obj.get("name") if isinstance(nat_obj, dict) else None) or "N/A"
    nationality = nationality.strip()

    return {
        "name": name,
        "position": category,
        "detailed_position": pos_detail,
        "age": age,
        "nationality": nationality,
        "attack": att,
        "defense": defe,
        "overall": final_overall,
        "value_amount": val_amount,
        "value_str": val_str,
    }


def fetch_team_club_data(
    client: httpx.Client, league_id: int, team: Dict[str, Any]
) -> Tuple[Optional[Dict[str, Any]], bool]:
    team_id = team["id"]
    club_name = normalize_club_name(team.get("name") or "")
    if not club_name:
        return None, True

    try:
        raw_players = api_get_json(client, f"/leagueTypes/{league_id}/teams/{team_id}/players")
        if not isinstance(raw_players, list) or not raw_players:
            logger.warning(f"    ⚠️ Sin jugadores en API para {club_name} (team_id={team_id})")
            return None, True

        players: List[Dict[str, Any]] = []
        had_row_errors = False
        for rp in raw_players:
            p_obj = transform_player(rp)
            if p_obj is None:
                had_row_errors = True
                continue
            players.append(p_obj)

        if not players:
            return None, True

        squad_value = sum(p["value_amount"] for p in players)
        fixed_income = int(team.get("budget") or 0)
        objective = team.get("goal")

        club_data = {
            "name": club_name,
            "objective": objective,
            "squad_value": squad_value,
            "fixed_income": fixed_income,
            "players": players,
            "had_scrape_errors": had_row_errors,
        }
        return club_data, False
    except Exception as e:
        logger.error(f"    ❌ Error descargando {club_name} (league={league_id}, team={team_id}): {e}")
        return None, True


def scrape_league(
    client: httpx.Client,
    league: Dict[str, Any],
    workers: int = DEFAULT_WORKERS,
    is_world_cup: bool = False,
    dry_run: bool = False,
) -> Optional[Dict[str, Any]]:
    league_id = league["id"]
    league_name = (league.get("name") or "").strip()
    country = "World" if is_world_cup else league_name.split(" 1st")[0].split(" 2nd")[0].split(" Division")[0].strip()

    t0 = time.perf_counter()
    league_started_at = datetime.now(timezone.utc).isoformat()
    league_had_errors = False

    try:
        teams = api_get_json(client, f"/leagueTypes/{league_id}/teams")
    except Exception as e:
        logger.error(f"💥 Error obteniendo clubes de {league_name} (id={league_id}): {e}")
        return None

    if not isinstance(teams, list) or not teams:
        logger.warning(f"  ⚠️ Liga {league_name} sin clubes en API.")
        return None

    clubs_in_league: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(fetch_team_club_data, client, league_id, t): t for t in teams}
        for fut in as_completed(futures):
            club_data, had_err = fut.result()
            if had_err or club_data is None:
                league_had_errors = True
            else:
                clubs_in_league.append(club_data)

    fetch_dt = time.perf_counter() - t0
    total_players = sum(len(c["players"]) for c in clubs_in_league)
    logger.info(
        f"🏆 {league_name} ({country}) | {len(clubs_in_league)}/{len(teams)} clubes, "
        f"{total_players} jugadores descargados en {fetch_dt:.2f}s"
    )

    if not dry_run and clubs_in_league:
        t_sync = time.perf_counter()
        sync_to_supabase(
            [{"league_name": league_name, "country": country, "clubs": clubs_in_league}],
            is_world_cup=is_world_cup,
        )
        if not league_had_errors and not is_world_cup:
            cleanup_missing_clubs(league_name, league_started_at)
        logger.debug(f"  ⏱️ Supabase sync {league_name}: {time.perf_counter() - t_sync:.2f}s")

    return {"league_name": league_name, "clubs": clubs_in_league}


def scrape_osm(
    workers: int = DEFAULT_WORKERS,
    only_league: Optional[str] = None,
    only_world_cup: bool = False,
    dry_run: bool = False,
    start_from: Optional[str] = START_FROM,
):
    t_total = time.perf_counter()
    logger.info("🚀 Iniciando scrape vía API JSON de OSM (sin Playwright)...")

    with build_http_client() as client:
        api_leagues = api_get_json(client, "/leagueTypes")
        if not isinstance(api_leagues, list):
            logger.error("❌ Respuesta inválida de /leagueTypes")
            return

        logger.info(f"📋 {len(api_leagues)} ligas encontradas en OSM API.")

        if only_world_cup:
            wc = next((l for l in api_leagues if (l.get("name") or "").strip() == WORLD_CUP_NAME), None)
            if not wc:
                logger.error(f"❌ No se encontró '{WORLD_CUP_NAME}' en /leagueTypes.")
                return
            scrape_league(client, wc, workers=workers, is_world_cup=True, dry_run=dry_run)
            logger.info(f"✨ Mundial completado en {time.perf_counter() - t_total:.2f}s.")
            return

        if only_league:
            target = next(
                (l for l in api_leagues if (l.get("name") or "").strip().lower() == only_league.strip().lower()),
                None,
            )
            if not target:
                logger.error(f"❌ No se encontró la liga '{only_league}' en /leagueTypes.")
                return
            is_wc = (target.get("name") or "").strip() == WORLD_CUP_NAME
            scrape_league(client, target, workers=workers, is_world_cup=is_wc, dry_run=dry_run)
            logger.info(f"✨ Liga '{only_league}' completada en {time.perf_counter() - t_total:.2f}s.")
            return

        # Ligas regulares ordenadas alfabéticamente (igual que en la tabla de OSM)
        regular_leagues = [
            l for l in sorted(api_leagues, key=lambda x: (x.get("name") or "").strip().lower())
            if l.get("isScoutable", False) and not is_special_league((l.get("name") or "").strip())
        ]
        logger.info(f"⚽ {len(regular_leagues)} ligas regulares seleccionadas (workers={workers}, dry_run={dry_run}).")

        leagues_data_final: List[Dict[str, Any]] = []
        found_start = False if start_from else True

        for idx, league in enumerate(regular_leagues, start=1):
            lname = (league.get("name") or "").strip()
            if not found_start:
                if start_from and start_from.lower() in lname.lower():
                    found_start = True
                    logger.info(f"📍 Punto de inicio encontrado: {lname}")
                else:
                    continue

            logger.debug(f"[{idx}/{len(regular_leagues)}] Procesando {lname}...")
            res = scrape_league(client, league, workers=workers, is_world_cup=False, dry_run=dry_run)
            if res:
                leagues_data_final.append(res)

        if not dry_run:
            with open("osm_data.json", "w", encoding="utf-8") as f:
                json.dump(leagues_data_final, f, indent=2, ensure_ascii=False)

        # Scrape World 2026 al final (mismo comportamiento que antes)
        wc = next((l for l in api_leagues if (l.get("name") or "").strip() == WORLD_CUP_NAME), None)
        if wc:
            logger.info(f"\n🌍 Iniciando scrape de {WORLD_CUP_NAME}...")
            scrape_league(client, wc, workers=workers, is_world_cup=True, dry_run=dry_run)

    elapsed = time.perf_counter() - t_total
    logger.info(f"✨ Scrape completo finalizado en {elapsed / 60:.2f} min ({elapsed:.1f}s).")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="OSM Scout Scraper (API JSON)")
    parser.add_argument("--world-cup", action="store_true", help="Scrapear solo World 2026")
    parser.add_argument("--league", type=str, default=None, help="Scrapear solo una liga específica por nombre")
    parser.add_argument("--start-from", type=str, default=START_FROM, help="Empezar desde una liga específica")
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="Hilos paralelos por liga (default: 6)")
    parser.add_argument("--dry-run", action="store_true", help="Descargar y transformar sin escribir en Supabase")
    args = parser.parse_args()

    scrape_osm(
        workers=args.workers,
        only_league=args.league,
        only_world_cup=args.world_cup,
        dry_run=args.dry_run,
        start_from=args.start_from,
    )

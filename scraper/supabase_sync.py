import logging
import os
import re
import time
from datetime import datetime, timezone
from supabase import create_client, Client
from supabase.lib.client_options import ClientOptions

# Configuración de logger para cambios (Diff)
diff_logger = logging.getLogger("diff_logger")
diff_logger.setLevel(logging.INFO)
if not diff_logger.handlers:
    diff_handler = logging.FileHandler("changes.log", encoding="utf-8")
    diff_handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    diff_logger.addHandler(diff_handler)

_RETRYABLE_ERRORS = [
    "502", "503", "504",          # Bad gateway / unavailable
    "522", "524",                  # Cloudflare timeouts (origin timed out)
    "Connection timed out",
    "timed out",                   # Socket / HTTP read timeouts
    "Read operation timed out",
    "The read operation timed out",
    "ReadTimeout",
    "ConnectTimeout",
    "TimeoutException",
    "Bad gateway",
    "10060", "ECONNRESET", "ETIMEDOUT",
    "JSON could not be generated", # Supabase devuelve HTML de error en vez de JSON
]


def retry_supabase_call(func, max_retries=5, delay=3):
    def wrapper(*args, **kwargs):
        for i in range(max_retries):
            try:
                return func(*args, **kwargs)
            except Exception as e:
                err_msg = str(e).lower()
                is_retryable = any(msg.lower() in err_msg for msg in _RETRYABLE_ERRORS)

                if is_retryable and i < max_retries - 1:
                    wait_time = delay * (i + 1)
                    print(f"  🔌 Error transitorio Supabase ({e}) (intento {i+1}/{max_retries}): esperando {wait_time}s...")
                    time.sleep(wait_time)
                    continue
                raise e
    return wrapper


def parse_value_string(value_str):
    if isinstance(value_str, (int, float)):
        return int(value_str)
    if not value_str or not isinstance(value_str, str):
        return 0
    clean_str = value_str.upper().strip().replace(",", "")
    numeric_part = re.search(r"[\d\.]+", clean_str)
    if not numeric_part:
        return 0

    num = float(numeric_part.group())
    if "M" in clean_str:
        return int(num * 1_000_000)
    elif "K" in clean_str:
        return int(num * 1_000)
    elif "B" in clean_str:
        return int(num * 1_000_000_000)
    return int(num)


_supabase_client = None


def get_supabase_client():
    global _supabase_client
    if _supabase_client is not None:
        return _supabase_client

    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_KEY")
    if not url or not key:
        return None

    try:
        _supabase_client = create_client(
            url,
            key,
            options=ClientOptions(
                postgrest_client_timeout=60,
            ),
        )
        return _supabase_client
    except Exception as e:
        print(f"❌ Error al crear cliente Supabase: {e}")
        return None


def sync_to_supabase(data, is_world_cup=False):
    """
    Sincronización Atómica en lote por liga con tracking de cambios (Diff):
    1. Upsert de la liga (1 llamada).
    2. Upsert masivo de todos los clubes de la liga (1 llamada).
    3. Fetch de jugadores existentes de toda la liga (1 llamada paginada).
    4. Diff en memoria + registro en changes.log.
    5. Upsert masivo de jugadores en bloques de 500 + DELETE solo para clubes
       que realmente perdieron jugadores o tuvieron cumpleaños y no tuvieron errores.
    """
    supabase = get_supabase_client()
    if not supabase:
        print("⚠️ Cliente Supabase no disponible. Saltando sincronización.")
        return

    now = datetime.now(timezone.utc).isoformat()

    for league in data:
        clubs = league.get("clubs") or []
        if not clubs:
            continue

        # 1. UPSERT LEAGUE (1 llamada por liga)
        try:
            league_payload = {
                "name": league["league_name"],
                "country": league.get("country"),
                "is_world_cup": is_world_cup,
                "updated_at": now,
            }

            @retry_supabase_call
            def upsert_league():
                return supabase.table("leagues").upsert(league_payload, on_conflict="name").execute()

            l_res = upsert_league()
            if not l_res.data:
                print(f"  ⚠️ No hay respuesta para liga: {league['league_name']}")
                continue
            league_id = l_res.data[0]["id"]
        except Exception as e:
            print(f"  ❌ Error upsert liga {league['league_name']}: {e}")
            continue

        # 2. BULK UPSERT CLUBS (1 llamada para todos los clubes de la liga)
        clubs_payload = []
        seen_club_names = set()
        club_by_name = {}
        for club in clubs:
            cname = club["name"]
            if cname in seen_club_names:
                continue
            seen_club_names.add(cname)
            club_by_name[cname] = club
            obj_raw = club.get("objective")
            if isinstance(obj_raw, int):
                obj_val = obj_raw if obj_raw > 0 else None
            else:
                obj_val = int(re.sub(r"\D", "", str(obj_raw))) if any(c.isdigit() for c in str(obj_raw)) else None
            clubs_payload.append({
                "league_id": league_id,
                "name": cname,
                "objective": obj_val,
                "squad_value": parse_value_string(club.get("squad_value", 0)),
                "fixed_income": parse_value_string(club.get("fixed_income", 0)),
                "is_world_cup": is_world_cup,
                "updated_at": now,
            })

        try:
            # Conflict on name alone: promotion/relegation updates league_id in-place.
            @retry_supabase_call
            def upsert_clubs():
                return supabase.table("clubs").upsert(clubs_payload, on_conflict="name").execute()

            c_res = upsert_clubs()
            if not c_res.data:
                print(f"  ⚠️ No hay respuesta para clubes de {league['league_name']}")
                continue
            club_id_by_name = {row["name"]: row["id"] for row in c_res.data}
        except Exception as e:
            print(f"  ❌ Error upsert clubes en {league['league_name']}: {e}")
            continue

        all_club_ids = list(club_id_by_name.values())

        # 3. FETCH EXISTING PLAYERS FOR THE WHOLE LEAGUE (paginado de 1000)
        existing_by_club = {cid: {} for cid in all_club_ids}
        try:
            offset = 0
            page_size = 1000
            while True:
                @retry_supabase_call
                def fetch_existing_page(start=offset):
                    return (
                        supabase.table("players")
                        .select("club_id,name,nationality,age,overall,value_amount,value_str,detailed_position")
                        .in_("club_id", all_club_ids)
                        .range(start, start + page_size - 1)
                        .execute()
                    )

                res_page = fetch_existing_page()
                rows = res_page.data if res_page.data else []
                for p in rows:
                    cid = p["club_id"]
                    if cid in existing_by_club:
                        existing_by_club[cid][(p["name"], p["nationality"], p["age"])] = p
                if len(rows) < page_size:
                    break
                offset += page_size
        except Exception as e:
            print(f"  ⚠️ No se pudieron leer jugadores previos de {league['league_name']}: {e}")

        # 4. BUILD BULK PLAYERS PAYLOAD + DIFF TRACKING
        all_players_payload = []
        clubs_to_cleanup = []
        deleted_by_club = {}

        for cname, club in club_by_name.items():
            club_id = club_id_by_name.get(cname)
            if not club_id:
                continue

            existing_dict_for_diff = existing_by_club.get(club_id, {})
            seen_keys_db = set()
            club_has_diff = False
            had_birthday = False
            club_player_count = 0

            for p in club.get("players", []):
                db_key = (p["name"], p["age"], p["nationality"])
                if db_key in seen_keys_db:
                    continue
                seen_keys_db.add(db_key)
                club_player_count += 1

                all_players_payload.append({
                    "club_id": club_id,
                    "name": p["name"],
                    "position": p["position"],
                    "detailed_position": p["detailed_position"],
                    "age": p["age"],
                    "nationality": p["nationality"],
                    "attack": p["attack"],
                    "defense": p["defense"],
                    "overall": p["overall"],
                    "value_amount": p["value_amount"],
                    "value_str": p["value_str"],
                    "updated_at": now,
                })

                diff_key = (p["name"], p["nationality"], p["age"])
                birthday_key = (p["name"], p["nationality"], p["age"] - 1)
                matched_key = (
                    diff_key
                    if diff_key in existing_dict_for_diff
                    else (birthday_key if birthday_key in existing_dict_for_diff else None)
                )
                old = existing_dict_for_diff.get(matched_key) if matched_key else None

                if old:
                    diffs = []
                    if old.get("overall") != p["overall"]:
                        diffs.append(f"OVR: {old.get('overall')}->{p['overall']}")
                    if old.get("value_str") != p["value_str"]:
                        diffs.append(f"VAL: {old.get('value_str')}->{p['value_str']}")
                    if old.get("detailed_position") != p["detailed_position"]:
                        diffs.append(f"POS: {old.get('detailed_position')}->{p['detailed_position']}")
                    if old.get("age") != p["age"]:
                        diffs.append(f"EDAD: {old.get('age')}->{p['age']}")

                    if diffs:
                        if not club_has_diff:
                            diff_logger.info(f"\n--- CLUB: {cname} ({league['league_name']}) ---")
                            club_has_diff = True
                        diff_logger.info(f"  [*] {p['name']}: " + " | ".join(diffs))

                    if matched_key == birthday_key:
                        had_birthday = True
                    existing_dict_for_diff.pop(matched_key, None)
                else:
                    if not club_has_diff:
                        diff_logger.info(f"\n--- CLUB: {cname} ({league['league_name']}) ---")
                        club_has_diff = True
                    diff_logger.info(f"  [+] {p['name']} (NUEVO) | OVR: {p['overall']} | VAL: {p['value_str']}")

            if club_player_count > 0:
                if club.get("had_scrape_errors", False):
                    print(f"    ⚠️ Limpieza omitida para {cname}: el scraper reportó errores.")
                    diff_logger.info(f"  [!] Limpieza omitida para {cname} — scrape tuvo errores, datos en DB conservados")
                elif existing_dict_for_diff or had_birthday:
                    clubs_to_cleanup.append(club_id)
                    deleted_by_club[club_id] = (cname, club_has_diff, list(existing_dict_for_diff.values()))

        # 5. BULK UPSERT PLAYERS (bloques de 500 filas)
        if all_players_payload:
            try:
                synced_total = 0
                batch_size = 500
                for start in range(0, len(all_players_payload), batch_size):
                    chunk = all_players_payload[start:start + batch_size]

                    @retry_supabase_call
                    def upsert_players_chunk(rows=chunk):
                        return supabase.table("players").upsert(
                            rows,
                            on_conflict="club_id,name,age,nationality",
                        ).execute()

                    res = upsert_players_chunk()
                    if res.data:
                        synced_total += len(res.data)

                print(f"  ✅ {league['league_name']}: {len(club_id_by_name)} clubes, {synced_total} jugadores sincronizados.")

                # 6. CLEANUP STALE PLAYERS (solo si realmente hubo bajas o cumpleaños)
                if clubs_to_cleanup:
                    @retry_supabase_call
                    def cleanup_players_batch():
                        return (
                            supabase.table("players")
                            .delete()
                            .in_("club_id", clubs_to_cleanup)
                            .lt("updated_at", now)
                            .execute()
                        )

                    clean_res = cleanup_players_batch()
                    if clean_res.data and len(clean_res.data) > 0:
                        print(f"  🧹 {len(clean_res.data)} jugadores antiguos/transferidos eliminados en {league['league_name']}.")
                        for cid in clubs_to_cleanup:
                            cname, had_diff, deleted_list = deleted_by_club[cid]
                            for p_del in deleted_list:
                                if not had_diff:
                                    diff_logger.info(f"\n--- CLUB: {cname} ({league['league_name']}) ---")
                                    had_diff = True
                                diff_logger.info(f"  [-] {p_del['name']} (ELIMINADO/TRANSFERIDO)")
            except Exception as e:
                print(f"  ❌ Error procesando jugadores de {league['league_name']}: {e}")


def cleanup_missing_clubs(league_name, run_started_at):
    """
    Deletes clubs belonging to `league_name` that weren't touched since
    `run_started_at` — i.e. clubs that existed before this league's scrape
    began and never got upserted during it, meaning they're no longer part
    of its roster (relegated, merged, renamed). Cascades to their players
    via the players.club_id -> clubs.id FK.

    Guarded against a badly incomplete scrape: if this would delete more
    than 30% of the league's known clubs, it's skipped and logged for
    manual review instead of trusted.
    """
    supabase = get_supabase_client()
    if not supabase:
        return

    try:
        @retry_supabase_call
        def fetch_league():
            return supabase.table("leagues").select("id").eq("name", league_name).execute()

        l_res = fetch_league()
        if not l_res.data:
            return
        league_id = l_res.data[0]["id"]

        @retry_supabase_call
        def fetch_all_clubs():
            return supabase.table("clubs").select("id, name, updated_at").eq("league_id", league_id).execute()

        all_res = fetch_all_clubs()
        all_clubs = all_res.data if all_res.data else []
        if not all_clubs:
            return

        stale_clubs = [c for c in all_clubs if c["updated_at"] < run_started_at]
        if not stale_clubs:
            return

        previous_total = len(all_clubs)
        stale_fraction = len(stale_clubs) / previous_total
        suspicious = len(stale_clubs) > 1 and stale_fraction > 0.3

        stale_names = ", ".join(c["name"] for c in stale_clubs)

        if suspicious:
            print(f"  ⚠️ Limpieza de clubes omitida para {league_name}: se borrarían {len(stale_clubs)}/{previous_total} ({stale_fraction:.0%}) — parece un fallo de scraping, no una liga que perdió equipos. Revisar manualmente: {stale_names}")
            diff_logger.info(f"\n--- LIGA: {league_name} ---")
            diff_logger.info(f"  [!] Limpieza de clubes omitida — {len(stale_clubs)}/{previous_total} ({stale_fraction:.0%}) es demasiado para confiar en un solo scrape: {stale_names}")
            return

        stale_ids = [c["id"] for c in stale_clubs]

        @retry_supabase_call
        def delete_stale_clubs():
            return supabase.table("clubs").delete().in_("id", stale_ids).execute()

        delete_stale_clubs()
        print(f"  🧹 {len(stale_clubs)} club(es) eliminados de {league_name} (ya no están en la liga): {stale_names}")
        diff_logger.info(f"\n--- LIGA: {league_name} ---")
        for c in stale_clubs:
            diff_logger.info(f"  [-] {c['name']} (CLUB ELIMINADO — ya no aparece en la liga)")
    except Exception as e:
        print(f"  ❌ Error limpiando clubes obsoletos de {league_name}: {e}")

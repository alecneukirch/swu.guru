"""
scraper/melee.py
~~~~~~~~~~~~~~~~
Premier tournament data: event list from swu-competitivehub.com, everything
else from melee.gg.

  1. hub /tournaments-results/?category=premier  -- full event list, read from
     the page's embedded JSON (the HTML table shows only 50 rows); filtered to
     the wanted set(s) and HUB_LEVELS
  2. hub event page (once per event)              -- melee tournament ID
  3. melee /Tournament/View/{id}                  -- round IDs + completion state
  4. POST /Standing/GetRoundStandings             -- final standings
  5. POST /Match/GetRoundMatches/{round}          -- pairings (only when a round finished)
  6. GET  /Decklist/View/{uuid}                   -- cards (only lists not yet stored)

Events are marked `complete` (every round done, lists published and stored)
and never fetched again; see import_tournament().

Usage:
    python -m scraper.melee --cards                  # current set, last 5 days
    python -m scraper.melee --cards --set IC27 --days 0   # whole set
    python -m scraper.melee --melee-id 408083 --cards     # one tournament
    python -m scraper.melee --refresh-placements
    python -m scraper.melee --backfill-variants
"""

import argparse
import functools
import json
import logging
import re
import time
from typing import Optional

from bs4 import BeautifulSoup
from tenacity import retry, stop_after_attempt, wait_exponential

import db

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(__name__)

HUB_BASE = "https://www.swu-competitivehub.com"
MELEE    = "https://melee.gg"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept":                    "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language":           "en-US,en;q=0.9",
    "Accept-Encoding":           "gzip, deflate, br",
    "Referer":                   "https://melee.gg/",
    "Sec-Fetch-Dest":            "document",
    "Sec-Fetch-Mode":            "navigate",
    "Sec-Fetch-Site":            "same-origin",
    "Upgrade-Insecure-Requests": "1",
    "Cache-Control":             "no-cache",
    "Pragma":                    "no-cache",
}
SLEEP = 0.8

# DataTables column definitions for melee POST endpoints
STANDINGS_COLUMNS = [
    "Rank", "Player", "Decklists", "MatchRecord", "GameRecord",
    "Points", "OpponentMatchWinPercentage", "TeamGameWinPercentage",
    "OpponentGameWinPercentage", "FinalTiebreaker", "OpponentCount",
]
MATCHES_COLUMNS = [
    "TableNumber", "PodNumber", "Teams", "Decklists", "ResultString",
]


# ── HTTP ───────────────────────────────────────────────────────────────────

_session = None

def _get_session():
    global _session
    if _session is None:
        import requests as req
        _session = req.Session()
        _session.headers.update(HEADERS)
    return _session

@retry(stop=stop_after_attempt(3), wait=wait_exponential(min=4, max=15))
def get(url: str) -> BeautifulSoup:
    sess = _get_session()
    resp = sess.get(url, timeout=25, allow_redirects=True)
    if resp.status_code == 403:
        # Cloudflare or bot check — wait longer before retry
        time.sleep(5)
        resp = sess.get(url, timeout=25, allow_redirects=True)
    resp.raise_for_status()
    time.sleep(SLEEP)
    return BeautifulSoup(resp.text, "lxml")


@retry(stop=stop_after_attempt(3), wait=wait_exponential(min=4, max=15))
def post_json(url: str, data: dict) -> dict:
    sess = _get_session()
    resp = sess.post(
        url, data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "X-Requested-With": "XMLHttpRequest"},
        timeout=30,
    )
    resp.raise_for_status()
    time.sleep(SLEEP)
    return resp.json()


def _dt_params(columns: list, round_id: int, length: int = 500, start: int = 0) -> dict:
    """Build DataTables POST body that melee.gg expects."""
    p = {
        "draw": "1", "start": str(start), "length": str(length),
        "search[value]": "", "search[regex]": "false",
        "order[0][column]": "0", "order[0][dir]": "asc",
        "roundId": str(round_id),
    }
    for i, col in enumerate(columns):
        p[f"columns[{i}][data]"]          = col
        p[f"columns[{i}][name]"]          = col
        p[f"columns[{i}][searchable]"]    = "true"
        p[f"columns[{i}][orderable]"]     = "true"
        p[f"columns[{i}][search][value]"] = ""
        p[f"columns[{i}][search][regex]"] = "false"
    return p


# ── Table name helpers ─────────────────────────────────────────────────────

def _table_names(eternal: bool = False) -> dict:
    """DB table names. (`eternal` is accepted for old callers; the eternal_*
    tables were never created, so it is ignored.)"""
    return {"events": "events", "standings": "standings",
            "decklist_cards": "decklist_cards", "matches": "matches"}


# ── Hub: event list ────────────────────────────────────────────────────────
#
# The results page renders only the newest 50 rows as HTML, but embeds the
# full list as JSON in its Next.js flight data; the page's search box just
# filters that list client-side (its "recherche" field). We read the JSON.

# Premier levels we track. Everything else (Store Showdown, Minor/Special
# Tournament, Weekly Play, *Limited, *Eternal) is skipped.
HUB_LEVELS = {
    "Planetary Qualifier", "Sector Qualifier", "Sector Open",
    "Regional Qualifier", "Regional Championship", "Regional Open",
    "Galactic Championship", "Galactic Championship Q", "Galactic Open",
    "Open",
}
# ?range= values the hub accepts, with the days each covers (smallest first)
_HUB_RANGES = [("2w", 14), ("1", 31), ("3", 92), ("6", 183), ("12", 366)]


def _hub_range(since_days: int) -> str:
    for key, days in _HUB_RANGES:
        if since_days and since_days <= days:
            return key
    return "all"


def _flight_text(html: str) -> str:
    """Concatenate the Next.js flight chunks (self.__next_f.push([1,"..."]))."""
    parts = re.findall(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)', html)
    return "".join(json.loads(p) for p in parts)


def _hub_rows(html: str) -> list[dict]:
    """Every event object in the page's flight data (has date + href + niveau)."""
    text, dec, rows, seen = _flight_text(html), json.JSONDecoder(), [], set()
    for m in re.finditer(r'\{"id":\d+,"date":"', text):
        try:
            obj, _ = dec.raw_decode(text, m.start())
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("href") and "niveau" in obj and obj["href"] not in seen:
            seen.add(obj["href"])
            rows.append(obj)
    return rows


def hub_event_list(sets: list[str] = None, since_days: int = 0, limit: int = 0) -> list[dict]:
    """
    Finished Premier events from the hub, newest first, filtered to `sets`
    (hub set codes, e.g. ["IC27"]; None = any) and HUB_LEVELS.
    Returns stubs: name, date, hub_url, country, player_count, event_level, set_code.
    """
    from datetime import date as _date, timedelta
    url = f"{HUB_BASE}/tournaments-results/?range={_hub_range(since_days)}&category=premier"
    log.info(f"Fetching hub event list: {url}")
    resp = _get_session().get(url, timeout=30)
    resp.raise_for_status()
    rows = _hub_rows(resp.text)
    if not rows:
        raise RuntimeError("hub page parsed to 0 events: layout changed?")

    cutoff = (_date.today() - timedelta(days=since_days)).isoformat() if since_days else ""
    want   = {s.upper() for s in sets} if sets else None
    events = []
    for r in sorted(rows, key=lambda r: r.get("date") or "", reverse=True):
        level = (r.get("niveau") or {}).get("nom") or ""
        if level not in HUB_LEVELS:
            continue
        if want and (r.get("set") or "").upper() not in want:
            continue
        if cutoff and (r.get("date") or "") < cutoff:
            continue
        if r.get("live") or r.get("termine") is False:
            continue
        players = r.get("joueurs")
        events.append({
            "name":         r.get("nom") or "",
            "date":         r.get("date"),
            "hub_url":      HUB_BASE + r["href"] if r["href"].startswith("/") else r["href"],
            "country":      (r.get("pays") or {}).get("nom"),
            "player_count": players if isinstance(players, int) else None,
            "event_level":  level,
            "set_code":     (r.get("set") or "").upper() or None,
        })
        if limit and len(events) >= limit:
            break
    log.info(f"  {len(events)} events (of {len(rows)} on page) match sets={sets or 'any'} "
             f"since={cutoff or 'all'}")
    return events


def hub_event_page(hub_url: str) -> dict:
    """Melee tournament ID (+ venue) from a hub event detail page."""
    if hub_url.startswith("/"):
        hub_url = HUB_BASE + hub_url
    soup = get(hub_url)
    result = {"hub_url": hub_url, "melee_id": None, "melee_url": "", "venue": None, "city": None}
    a = soup.find("a", href=re.compile(r"melee\.gg/Tournament/View/(\d+)"))
    if a:
        result["melee_url"] = a["href"]
        result["melee_id"]  = re.search(r"/View/(\d+)", a["href"]).group(1)
    # Info line: "Location Tabletop Gaming Center · Newington - CT, USA · View on Melee"
    text = soup.get_text(" ", strip=True)
    m = re.search(r"Location\s+([^·]{2,80}?)\s+·\s+([^·]{2,80}?)\s+·\s+View on Melee", text)
    if m:
        result["venue"] = m.group(1).strip()
        result["city"]  = re.split(r"\s+-\s+|,", m.group(2))[0].strip() or None
    return result


# ── Melee: tournament page → round IDs ────────────────────────────────────

def melee_tournament_rounds(melee_id: str) -> dict:
    """
    GET the tournament HTML page.
    The standings/matches rows are loaded by AJAX -- not in the HTML.
    But the round button IDs ARE in the HTML (data-id attributes).
    Returns: {meta, standings_rounds, pairings_rounds}
    """
    url = f"{MELEE}/Tournament/View/{melee_id}"
    log.info(f"  Melee page: {url}")
    soup = get(url)
    text = soup.get_text(" ", strip=True)

    # Player count
    m = re.search(r"(\d+)\s+of\s+\d+\s+Enrolled Players", text)
    player_count = int(m.group(1)) if m else None

    m = re.search(r"Format:\s*(\w+)", text)
    fmt = m.group(1) if m else "Premier"

    # Event date from the first <span data-value="YYYY-MM-DDT...Z"> element
    date_str = None
    dt_el = soup.find(attrs={"data-value": re.compile(r"\d{4}-\d{2}-\d{2}T")})
    if dt_el:
        date_str = dt_el["data-value"][:10]  # "YYYY-MM-DD"

    def parse_round_btns(container) -> list[dict]:
        if not container:
            return []
        rounds = []
        for btn in container.find_all("button", attrs={"data-id": True}):
            rounds.append({
                "id":        int(btn["data-id"]),
                "name":      btn.get("data-name", btn.get_text(strip=True)),
                "completed": btn.get("data-is-completed", "").lower() == "true",
                "started":   btn.get("data-is-started",  "").lower() == "true",
            })
        return rounds

    standings_rounds = parse_round_btns(
        soup.find(id="standings-round-selector-container")
    )
    pairings_rounds = parse_round_btns(
        soup.find(id="pairings-round-selector-container")
    )

    log.info(f"  Standings rounds: {[r['name'] for r in standings_rounds]}")
    log.info(f"  Pairings rounds:  {[r['name'] for r in pairings_rounds]}")

    return {
        "meta": {"player_count": player_count, "format": fmt, "date": date_str},
        "standings_rounds": standings_rounds,
        "pairings_rounds":  pairings_rounds,
    }


# ── Melee: standings ───────────────────────────────────────────────────────

def melee_round_standings(round_id: int) -> list[dict]:
    """POST GetRoundStandings → full paginated row list."""
    url     = f"{MELEE}/Standing/GetRoundStandings"
    page_sz = 500
    all_rows: list = []
    start   = 0
    while True:
        data = _dt_params(STANDINGS_COLUMNS, round_id, length=page_sz, start=start)
        resp = post_json(url, data)
        rows  = resp.get("data", [])
        total = resp.get("recordsTotal", 0)
        all_rows.extend(rows)
        start += len(rows)
        if len(rows) < page_sz or start >= total:
            break
    return all_rows


def parse_standing_row(row: dict) -> dict:
    """Normalise a raw GetRoundStandings row."""
    players  = row.get("Team", {}).get("Players", [])
    p0       = players[0] if players else {}
    decklists = row.get("Decklists", [])
    dl        = decklists[0] if decklists else {}
    deck_id   = dl.get("DecklistId", "")
    leader, base = _parse_deck_name(dl.get("DecklistName", ""))
    return {
        "place":           row.get("Rank"),
        "player_name":     p0.get("DisplayName") or p0.get("Username", ""),
        "melee_username":  p0.get("UserSlug") or p0.get("Username", ""),
        "melee_player_id": str(p0.get("ID", "")),
        "melee_deck_id":   deck_id,
        "deck_name":       dl.get("DecklistName", ""),
        "leader":          leader,
        "base":            base,
        "melee_deck_url":  f"{MELEE}/Decklist/View/{deck_id}" if deck_id else "",
        "swiss_record":    row.get("MatchRecord", ""),
        "game_record":     row.get("GameRecord", ""),
        "swiss_points":    row.get("Points"),
        "omw_pct":         row.get("OpponentMatchWinPercentage"),
        "tgw_pct":         row.get("TeamGameWinPercentage"),
        "ogw_pct":         row.get("OpponentGameWinPercentage"),
    }


# ── Melee: matches ─────────────────────────────────────────────────────────

def melee_round_matches(round_id: int, include_byes: bool = False) -> list[dict]:
    """POST GetRoundMatches → full paginated parsed match list."""
    url     = f"{MELEE}/Match/GetRoundMatches/{round_id}"
    page_sz = 500
    all_raw: list = []
    start   = 0
    try:
        while True:
            data = _dt_params(MATCHES_COLUMNS, round_id, length=page_sz, start=start)
            resp = post_json(url, data)
            rows  = resp.get("data", [])
            total = resp.get("recordsTotal", 0)
            all_raw.extend(rows)
            start += len(rows)
            if len(rows) < page_sz or start >= total:
                break
        return _parse_matches(all_raw, include_byes=include_byes)
    except Exception as e:
        log.warning(f"    Matches failed for round {round_id}: {e}")
        return []


def _parse_matches(raw: list, include_byes: bool = False) -> list[dict]:
    matches = []
    for m in raw:
        competitors = m.get("Competitors", [])
        is_bye = m.get("ByeReason") not in (None, 0, "0") or len(competitors) < 2

        if is_bye:
            if include_byes and competitors:
                players = competitors[0].get("Team", {}).get("Players", [])
                p = players[0] if players else {}
                name = p.get("DisplayName") or p.get("Username", "")
                if name:
                    matches.append({
                        "p1_name": name, "p1_melee_id": str(p.get("ID", "")),
                        "p1_deck_id": "", "p1_deck_name": "", "p1_game_wins": 2,
                        "p2_name": "BYE", "p2_melee_id": "",
                        "p2_deck_id": "", "p2_deck_name": "", "p2_game_wins": 0,
                        "game_draws": 0, "winner": "p1",
                        "result_str": m.get("ResultString", "BYE"),
                        "match_guid": m.get("Guid", ""), "phase_id": m.get("PhaseId"),
                    })
            continue

        if not m.get("HasResult"):
            continue

        def extract(c):
            players = c.get("Team", {}).get("Players", [])
            p  = players[0] if players else {}
            dls = c.get("Decklists", [])
            dl  = dls[0] if dls else {}
            return {
                "player_name":  p.get("DisplayName") or p.get("Username", ""),
                "melee_id":     str(p.get("ID", "")),
                "deck_id":      dl.get("DecklistId", ""),
                "deck_name":    dl.get("DecklistName", ""),
                "game_wins":    (c.get("GameWins") or 0) + (c.get("GameByes") or 0),
            }

        c1 = extract(competitors[0])
        c2 = extract(competitors[1])

        if   c1["game_wins"] > c2["game_wins"]: winner = "p1"
        elif c2["game_wins"] > c1["game_wins"]: winner = "p2"
        else:                                   winner = "draw"

        matches.append({
            "p1_name":      c1["player_name"],
            "p1_melee_id":  c1["melee_id"],
            "p1_deck_id":   c1["deck_id"],
            "p1_deck_name": c1["deck_name"],
            "p1_game_wins": c1["game_wins"],
            "p2_name":      c2["player_name"],
            "p2_melee_id":  c2["melee_id"],
            "p2_deck_id":   c2["deck_id"],
            "p2_deck_name": c2["deck_name"],
            "p2_game_wins": c2["game_wins"],
            "game_draws":   m.get("GameDraws") or 0,
            "winner":       winner,
            "result_str":   m.get("ResultString", ""),
            "match_guid":   m.get("Guid", ""),
            "phase_id":     m.get("PhaseId"),
        })
    return matches


# ── Melee: decklists ───────────────────────────────────────────────────────

def melee_player_decklist(player_id: str) -> Optional[dict]:
    """
    GET /Player/GetPlayerDetails?id={player_id} → first decklist {id, name}.
    Fallback for tournaments where the standings API returns no DecklistId but
    the deck is visible via the player hover card (e.g. private-decklist events).
    """
    url = f"{MELEE}/Player/GetPlayerDetails?id={player_id}"
    try:
        sess = _get_session()
        resp = sess.get(url, timeout=15)
        resp.raise_for_status()
        time.sleep(SLEEP)
        data = resp.json()
        decklists = data.get("decklists") or []
        if decklists:
            return {"id": decklists[0]["id"], "name": decklists[0]["name"]}
    except Exception as e:
        log.debug(f"    melee_player_decklist({player_id}): {e}")
    return None


def melee_decklist_cards(deck_id: str) -> Optional[list[dict]]:
    """
    GET /Decklist/View/{uuid} → parse card list.
    Returns [{card_name, quantity, is_sideboard}]; [] when the page loads but
    the list is empty (player registered leader/base only); None when the
    fetch failed (worth retrying).
    """
    url = f"{MELEE}/Decklist/View/{deck_id}"
    log.debug(f"    Decklist: {url}")
    try:
        soup = get(url)
    except Exception as e:
        log.warning(f"    Could not fetch decklist {deck_id}: {e}")
        return None

    # Try <pre> text export first
    pre = soup.find("pre")
    if pre:
        return _parse_text_decklist(pre.get_text())

    # Structured card rows
    cards    = []
    sideboard = False
    for el in soup.find_all(["div", "li", "tr"],
                             class_=re.compile(r"card|deck", re.I)):
        text = el.get_text(" ", strip=True)
        if "sideboard" in text.lower():
            sideboard = True
            continue
        m = re.match(r"^(\d+)\s*[xX]?\s*(.+)$", text)
        if m:
            cards.append({
                "card_name":   m.group(2).strip(),
                "quantity":    int(m.group(1)),
                "is_sideboard": sideboard,
            })
    return cards


def _parse_text_decklist(text: str) -> list[dict]:
    cards    = []
    sideboard = False
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.lower().startswith("sideboard"):
            sideboard = True
            continue
        m = re.match(r"^(\d+)\s*[xX]?\s*(.+)$", line)
        if m:
            cards.append({
                "card_name":   m.group(2).strip(),
                "quantity":    int(m.group(1)),
                "is_sideboard": sideboard,
            })
    return cards


# ── DB helpers ─────────────────────────────────────────────────────────────

def upsert_event(ev: dict, tbl: str = "events") -> int:
    """Insert or update by melee_id. Incoming NULLs never overwrite stored values."""
    set_code = ev.get("set_code") or None  # "" would violate the sets FK
    cols = ("name", "date", "player_count", "set_code", "melee_url", "venue", "city", "country",
            "event_level", "hub_url")
    vals = [ev.get(c) if c != "set_code" else set_code for c in cols]
    row = db.fetchone(f"SELECT id FROM {tbl} WHERE melee_id = %s", (ev["melee_id"],))
    if row:
        db.execute(f"UPDATE {tbl} SET " + ", ".join(f"{c} = COALESCE(%s, {c})" for c in cols) + " WHERE id = %s",
                   vals + [row["id"]])
        return row["id"]
    return db.fetchone(
        f"INSERT INTO {tbl} (melee_id, {', '.join(cols)}) VALUES (%s{', %s' * len(cols)}) RETURNING id",
        [ev["melee_id"]] + vals)["id"]


def upsert_standing(event_id: int, st: dict, tbl: str = "standings") -> int:
    melee_player_id = st.get("melee_player_id") or st.get("melee_deck_id") or str(st["place"])

    # Parse match/game records like "7-0-0"
    mw, ml, md = _parse_record(st.get("swiss_record", ""))
    gw, gl, _  = _parse_record(st.get("game_record", ""))
    mwr = round(mw / (mw + ml + md), 4) if (mw + ml + md) > 0 else None
    gwr = round(gw / (gw + gl),      4) if (gw + gl) > 0 else None

    row = db.fetchone(
        f"SELECT id FROM {tbl} WHERE event_id=%s AND melee_player_id=%s",
        (event_id, melee_player_id)
    )

    username = st.get("melee_username") or ""
    fields = dict(
        player_name      = st.get("player_name"),
        placement        = st.get("place"),
        leader           = st.get("leader"),
        base             = st.get("base"),
        decklist_url     = st.get("melee_deck_url"),
        has_decklist     = bool(st.get("melee_deck_id")),
        match_wins       = mw or None,
        match_losses     = ml or None,
        match_draws      = md or None,
        match_win_rate   = mwr,
        game_wins        = gw or None,
        game_losses      = gl or None,
        game_win_rate    = gwr,
        points           = st.get("swiss_points"),
        omwp             = st.get("omw_pct"),
        tgwp             = st.get("tgw_pct"),
        ogwp             = st.get("ogw_pct"),
        melee_profile_url = f"https://melee.gg/Profile/Index/{username}" if username else None,
    )

    if row:
        set_clause = ", ".join(f"{k}=%s" for k in fields)
        db.execute(
            f"UPDATE {tbl} SET {set_clause} WHERE id=%s",
            list(fields.values()) + [row["id"]]
        )
        return row["id"]
    else:
        cols  = ", ".join(["event_id", "melee_player_id"] + list(fields.keys()))
        phs   = ", ".join(["%s"] * (2 + len(fields)))
        r = db.fetchone(
            f"INSERT INTO {tbl} ({cols}) VALUES ({phs}) RETURNING id",
            [event_id, melee_player_id] + list(fields.values())
        )
        return r["id"]


def save_match(event_id: int, round_id: int, round_name: str,
               round_num: int, match: dict, tbls: dict = None):
    """Upsert a match row. Requires a matches table — see schema note."""
    if tbls is None:
        tbls = _table_names(eternal=False)
    if not _matches_table_exists(tbls["matches"]):
        return
    p1_standing = db.fetchone(
        f"SELECT id, leader, base FROM {tbls['standings']} WHERE event_id=%s AND melee_player_id=%s",
        (event_id, match["p1_melee_id"])
    )
    p2_standing = db.fetchone(
        f"SELECT id, leader, base FROM {tbls['standings']} WHERE event_id=%s AND melee_player_id=%s",
        (event_id, match["p2_melee_id"])
    )
    guid = match.get("match_guid")

    # Parse leader/base from deck names directly — most reliable source
    # Falls back to standings lookup if deck name is missing
    _p1l, _p1b = _parse_deck_name(match.get("p1_deck_name", ""))
    _p2l, _p2b = _parse_deck_name(match.get("p2_deck_name", ""))
    p1_leader = _p1l or (p1_standing.get("leader") if p1_standing else None)
    p1_base   = _p1b or (p1_standing.get("base")   if p1_standing else None)
    p2_leader = _p2l or (p2_standing.get("leader") if p2_standing else None)
    p2_base   = _p2b or (p2_standing.get("base")   if p2_standing else None)

    if not p1_leader or not p2_leader:
        log.debug(f"  Match missing leader: p1_deck={match.get('p1_deck_name')!r} "
                  f"p2_deck={match.get('p2_deck_name')!r} "
                  f"p1_standing={'found' if p1_standing else 'missing'} "
                  f"p2_standing={'found' if p2_standing else 'missing'}")

    db.execute(
        f"""INSERT INTO {tbls['matches']}
           (event_id, melee_round_id, round_num, round_name, round_type,
            p1_standing_id, p2_standing_id,
            p1_leader, p1_base, p2_leader, p2_base,
            p1_name, p1_melee_id, p1_deck_id, p1_deck_name, p1_game_wins,
            p2_name, p2_melee_id, p2_deck_id, p2_deck_name, p2_game_wins,
            game_draws, winner, result_str, match_guid, phase_id)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (match_guid) DO UPDATE SET
           p1_leader = COALESCE(EXCLUDED.p1_leader, {tbls['matches']}.p1_leader),
           p1_base   = COALESCE(EXCLUDED.p1_base,   {tbls['matches']}.p1_base),
           p2_leader = COALESCE(EXCLUDED.p2_leader, {tbls['matches']}.p2_leader),
           p2_base   = COALESCE(EXCLUDED.p2_base,   {tbls['matches']}.p2_base),
           p1_deck_name = COALESCE(NULLIF(EXCLUDED.p1_deck_name,''), {tbls['matches']}.p1_deck_name),
           p2_deck_name = COALESCE(NULLIF(EXCLUDED.p2_deck_name,''), {tbls['matches']}.p2_deck_name)""",
        (event_id, round_id, round_num, round_name, _round_type(round_name),
         p1_standing["id"] if p1_standing else None,
         p2_standing["id"] if p2_standing else None,
         p1_leader, p1_base, p2_leader, p2_base,
         match["p1_name"], match["p1_melee_id"], match["p1_deck_id"],
         match["p1_deck_name"], match["p1_game_wins"],
         match["p2_name"], match["p2_melee_id"], match["p2_deck_id"],
         match["p2_deck_name"], match["p2_game_wins"],
         match["game_draws"], match["winner"], match["result_str"],
         match.get("match_guid"), match.get("phase_id"))
    )


def _deck_variant(standing_id: int, leader: str) -> Optional[str]:
    """Variant label (e.g. "Heroic") for a variant-leader decklist, or None if
    mixed. Rule lives in deck_insights.variant_for_copies."""
    from scraper.deck_insights import VARIANT_LEADERS, variant_for_copies
    if leader not in VARIANT_LEADERS:
        return None
    rows = db.fetchall("""
        SELECT dc.quantity, c.aspects FROM decklist_cards dc
        JOIN LATERAL (
            SELECT c.aspects FROM cards c
            WHERE c.variant_type = 'Standard' AND c.is_leader = FALSE AND c.is_base = FALSE
              AND (c.name = dc.card_name
                   OR dc.card_name = c.name || ' | ' || c.subtitle
                   OR dc.card_name = c.name || ' - ' || c.subtitle)
            LIMIT 1
        ) c ON TRUE
        WHERE dc.standing_id = %s AND dc.is_sideboard = FALSE AND dc.quantity > 0
    """, [standing_id])
    return variant_for_copies((r["quantity"], r["aspects"]) for r in rows)


def _default_world(standing_id: int) -> Optional[str]:
    """World for a premier decklist: the one world whose indicator cards are in
    the main deck; if none (or several), the world of the base itself."""
    rows = db.fetchall("""
        SELECT DISTINCT wbi.world FROM decklist_cards dc
        JOIN world_base_indicators wbi ON LOWER(wbi.card_name) = LOWER(dc.card_name)
        WHERE dc.standing_id = %s AND NOT dc.is_sideboard AND dc.quantity > 0
    """, [standing_id])
    if len(rows) == 1:
        return rows[0]["world"]
    base_row = db.fetchone(
        "SELECT br.group_key FROM base_reference br "
        "JOIN standings s ON s.base = br.name WHERE s.id = %s",
        [standing_id],
    )
    m = re.match(r'^[a-z]+__(naboo|endor|kashyyyk|tatooine)$', (base_row or {}).get("group_key") or "")
    return m.group(1).title() if m else None


def _variant_world(standing_id: int) -> Optional[str]:
    """World for a variant-leader deck: the one world whose indicator cards it
    plays in the main deck OR sideboard (e.g. Sando Aqua Monster sided in a
    Heroic Lando list). No fallback to the base's world, so a world base played
    without its cards groups with the plain-aspect 30-HP builds."""
    rows = db.fetchall("""
        SELECT DISTINCT wbi.world FROM decklist_cards dc
        JOIN world_base_indicators wbi ON LOWER(wbi.card_name) = LOWER(dc.card_name)
        WHERE dc.standing_id = %s AND dc.quantity > 0
    """, [standing_id])
    return rows[0]["world"] if len(rows) == 1 else None


def _tag_variant(standing_id: int, leader: str) -> bool:
    """(Re)label a variant-leader deck: leader = base leader + variant suffix (or
    the bare leader if mixed), in standings and matches, and set its world.
    `leader` may already carry a suffix. Returns True if the deck is a variant."""
    from scraper.deck_insights import VARIANT_SUFFIXES, VARIANT_NO_WORLD
    base_leader = next((leader[:-len(s)] for s in VARIANT_SUFFIXES if leader.endswith(s)), leader)
    variant = _deck_variant(standing_id, base_leader)
    new_leader = f"{base_leader} {variant}" if variant else base_leader
    if variant in VARIANT_NO_WORLD:
        world = None
    else:
        world = _variant_world(standing_id) if variant else _default_world(standing_id)
    if new_leader != leader:
        db.execute("UPDATE matches SET p1_leader = %s WHERE p1_standing_id = %s AND p1_leader = %s",
                   [new_leader, standing_id, leader])
        db.execute("UPDATE matches SET p2_leader = %s WHERE p2_standing_id = %s AND p2_leader = %s",
                   [new_leader, standing_id, leader])
    db.execute("UPDATE standings SET leader = %s, world = %s WHERE id = %s", [new_leader, world, standing_id])
    return bool(variant)


def save_decklist(standing_id: int, cards: list[dict], tbl: str = "decklist_cards"):
    db.execute(f"DELETE FROM {tbl} WHERE standing_id=%s", (standing_id,))
    for c in cards:
        db.execute(
            f"""INSERT INTO {tbl} (standing_id, card_name, quantity, is_sideboard)
               VALUES (%s,%s,%s,%s)""",
            (standing_id, c["card_name"], c["quantity"], c["is_sideboard"])
        )
    # Tag world on standings.world for premier decklists (not eternal)
    if tbl == "decklist_cards":
        db.execute("UPDATE standings SET world = %s WHERE id = %s", [_default_world(standing_id), standing_id])

        # Tag deck variant (e.g. Lando Full Sabacc Heroic / Vigilance / Cunning)
        from scraper.deck_insights import VARIANT_LEADERS
        standing_row = db.fetchone("SELECT leader FROM standings WHERE id = %s", [standing_id])
        if standing_row and any((standing_row.get("leader") or "").startswith(l) for l in VARIANT_LEADERS):
            _tag_variant(standing_id, standing_row["leader"])

        # Keep standing_world_tag populated for other API endpoints
        card_names = [c["card_name"] for c in cards if c.get("quantity", 0) > 0]
        if card_names:
            db.execute("""
                INSERT INTO standing_world_tag (standing_id, world)
                SELECT %s, wbi.world
                FROM world_base_indicators wbi
                WHERE wbi.card_name = ANY(%s::text[])
                LIMIT 1
                ON CONFLICT (standing_id) DO NOTHING
            """, (standing_id, card_names))
            db.execute("""
                INSERT INTO standing_world_tag (standing_id, world)
                VALUES (%s, NULL)
                ON CONFLICT (standing_id) DO NOTHING
            """, (standing_id,))


# ── Full tournament import ─────────────────────────────────────────────────
#
# An event is `complete` once melee shows every round finished, decklists are
# published, and every published list's cards are stored (empty lists on melee
# count as done). After DECKS_GIVE_UP_DAYS it is complete regardless: lists
# never published / rounds never closed. Complete events are never fetched
# again. Incomplete ones are re-checked each run, but only re-pull matches when
# melee reports a newly finished round, and only fetch decks not yet stored.

DECKS_GIVE_UP_DAYS = 10

_ELIM = {"final": 3, "semifinal": 2, "quarterfinal": 1, "top ": 0}


def _elim_priority(name: str) -> int:
    n = name.lower()
    return max((v for k, v in _ELIM.items() if n.startswith(k)), default=-1)


def _final_standings(standings_rounds: list[dict]) -> tuple[Optional[dict], list[dict]]:
    """Standings from the most final round that returns rows: completed elim
    rounds (Finals first), then completed Swiss rounds (latest first)."""
    completed = [r for r in standings_rounds if r["completed"]]
    elim  = sorted((r for r in completed if _elim_priority(r["name"]) >= 0),
                   key=lambda r: _elim_priority(r["name"]), reverse=True)
    swiss = [r for r in completed if _elim_priority(r["name"]) < 0]
    for rnd in elim + swiss[::-1] or standings_rounds[::-1]:
        rows = [parse_standing_row(r) for r in melee_round_standings(rnd["id"])]
        if rows:
            return rnd, rows
        log.info(f"  {rnd['name']} returned 0 standings, trying next round")
    return None, []


def _bracket_fix(ev_id: int, final_round: dict, tbls: dict) -> None:
    """Melee's Finals standings are often empty: then place 1st/2nd from the Finals match."""
    if not final_round or final_round["name"].lower() == "finals":
        return
    fm = db.fetchone(
        f"""SELECT p1_standing_id, p2_standing_id, winner FROM {tbls['matches']}
            WHERE event_id = %s AND round_name ILIKE 'Finals' ORDER BY id DESC LIMIT 1""", (ev_id,))
    if not fm or fm["winner"] not in ("p1", "p2"):
        return
    win, lose = ((fm["p1_standing_id"], fm["p2_standing_id"]) if fm["winner"] == "p1"
                 else (fm["p2_standing_id"], fm["p1_standing_id"]))
    for sid, place in ((win, 1), (lose, 2)):
        if sid:
            db.execute(f"UPDATE {tbls['standings']} SET placement = %s WHERE id = %s", (place, sid))
    log.info(f"  Bracket fix: standing {win} → 1st, {lose} → 2nd (from Finals match)")


def import_tournament(
    melee_id:    str,
    event_meta:  dict = None,
    fetch_cards: bool = False,
    eternal:     bool = False,   # kept for callers; eternal tables are gone
    force:       bool = False,
) -> Optional[dict]:
    """
    Import or refresh one melee tournament. Costs 2 requests when nothing
    changed since the last run (page + final standings); otherwise also one per
    round for matches and one per new decklist. `force` re-pulls all matches.
    Returns {event_id, standings, matches, complete, changed} or None.
    """
    from datetime import date as _date
    tbls = _table_names()
    meta = dict(event_meta or {})

    page = melee_tournament_rounds(melee_id)
    standings_rounds, pairings_rounds = page["standings_rounds"], page["pairings_rounds"]
    if not standings_rounds:
        log.warning("  No rounds found: tournament private or not started")
        return None
    rounds_done = sum(r["completed"] for r in standings_rounds)
    all_done    = rounds_done == len(standings_rounds)

    prev = db.fetchone(f"SELECT id, rounds_done FROM {tbls['events']} WHERE melee_id = %s", (melee_id,))
    ev_id = upsert_event({
        "melee_id":     melee_id,
        "name":         meta.get("name") or (None if prev else f"Melee {melee_id}"),
        "date":         meta.get("date") or page["meta"].get("date"),
        "player_count": meta.get("player_count") or page["meta"].get("player_count"),
        "set_code":     meta.get("set_code"),
        "melee_url":    f"{MELEE}/Tournament/View/{melee_id}",
        "venue":        meta.get("venue"),
        "city":         meta.get("city"),
        "country":      meta.get("country"),
        "event_level":  meta.get("event_level"),
        "hub_url":      meta.get("hub_url"),
    }, tbl=tbls["events"])

    final_round, standings = _final_standings(standings_rounds)
    if not standings:
        log.warning("  No standings returned")
        return None

    # What we stored last time, keyed by melee player id
    before = {r["melee_player_id"]: r for r in db.fetchall(
        f"""SELECT s.id, s.melee_player_id, s.leader, s.decklist_url,
                   EXISTS (SELECT 1 FROM {tbls['decklist_cards']} dc WHERE dc.standing_id = s.id) AS has_cards
            FROM {tbls['standings']} s WHERE s.event_id = %s""", (ev_id,))}
    named_now    = sum(1 for s in standings if s.get("leader"))
    named_before = sum(1 for r in before.values() if r["leader"])
    rounds_changed = force or not prev or (prev["rounds_done"] or 0) != rounds_done
    decks_changed  = named_now != named_before

    # Standings are cheap (no extra requests): always refresh placements/records
    sid = {}
    for st in standings:
        sid[st.get("melee_player_id", "")] = upsert_standing(ev_id, st, tbl=tbls["standings"])

    # Matches only when a round finished or deck names appeared (they carry leaders)
    total_matches = 0
    if rounds_changed or decks_changed:
        for i, rnd in enumerate(pairings_rounds):
            if not (rnd.get("started") or rnd.get("completed")):
                continue
            matches = melee_round_matches(rnd["id"])
            for m in matches:
                save_match(ev_id, rnd["id"], rnd["name"], i + 1, m, tbls=tbls)
            total_matches += len(matches)
        log.info(f"  {len(standings)} standings, {total_matches} matches "
                 f"({rounds_done}/{len(standings_rounds)} rounds done)")
        _bracket_fix(ev_id, final_round, tbls)
    else:
        log.info(f"  Unchanged: {rounds_done}/{len(standings_rounds)} rounds, {named_now} named decks")

    db.execute(f"UPDATE {tbls['events']} SET player_count = %s WHERE id = %s AND (player_count IS NULL OR player_count < %s)",
               (len(standings), ev_id, len(standings)))

    # Decklists: only lists we don't have yet (or whose URL changed)
    cards_pending = 0
    if fetch_cards:
        missing_id = [s for s in standings if not s.get("melee_deck_id") and s.get("melee_player_id")]
        # Player hover cards sometimes expose a list the standings omit, but only
        # once the event is over and others are public: never probe a private
        # event, and only when something changed (else we already tried).
        if all_done and named_now and missing_id and (rounds_changed or decks_changed):
            log.info(f"  Resolving {len(missing_id)} missing decklists via player details...")
            for s in missing_id:
                dl = melee_player_decklist(s["melee_player_id"])
                if not dl:
                    continue
                leader, base = _parse_deck_name(dl["name"])
                s.update(melee_deck_id=dl["id"], melee_deck_url=f"{MELEE}/Decklist/View/{dl['id']}",
                         deck_name=dl["name"], leader=leader or s.get("leader"), base=base or s.get("base"))
                db.execute(f"UPDATE {tbls['standings']} SET leader=%s, base=%s, decklist_url=%s, has_decklist=TRUE WHERE id=%s",
                           (s["leader"], s["base"], s["melee_deck_url"], sid[s["melee_player_id"]]))
        todo = []
        for s in standings:
            if not s.get("melee_deck_id"):
                continue
            old = before.get(s.get("melee_player_id"))
            if old and old["has_cards"] and old["decklist_url"] == s["melee_deck_url"]:
                continue
            todo.append(s)
        if todo:
            log.info(f"  Fetching {len(todo)} decklists...")
        for s in todo:
            cards = melee_decklist_cards(s["melee_deck_id"])
            if cards:
                save_decklist(sid[s["melee_player_id"]], cards, tbl=tbls["decklist_cards"])
            elif cards is None:      # fetch failed: retry next run
                cards_pending += 1   # ([] = empty list on melee: nothing to wait for)

    # upsert_standing/save_match just reset leaders to melee's bare name, and
    # stored lists aren't re-saved, so re-apply variant tags (Lando Heroic etc.)
    if tbls["decklist_cards"] == "decklist_cards":
        from scraper.deck_insights import VARIANT_LEADERS
        for r in db.fetchall(
                f"""SELECT s.id, s.leader FROM {tbls['standings']} s
                    WHERE s.event_id = %s AND s.leader = ANY(%s)
                      AND EXISTS (SELECT 1 FROM decklist_cards dc WHERE dc.standing_id = s.id)""",
                (ev_id, list(VARIANT_LEADERS))):
            _tag_variant(r["id"], r["leader"])

    ev_date = meta.get("date") or page["meta"].get("date")
    try:
        age = (_date.today() - _date.fromisoformat(str(ev_date)[:10])).days
    except ValueError:
        age = 0
    # Without cards we can't know the lists are stored, so never mark complete.
    # After DECKS_GIVE_UP_DAYS stop waiting on unpublished lists or rounds the
    # organizer never closed (abandoned events).
    complete = (fetch_cards and cards_pending == 0
                and ((all_done and named_now > 0) or age >= DECKS_GIVE_UP_DAYS))
    db.execute(f"UPDATE {tbls['events']} SET rounds_done = %s, complete = %s, scraped_at = now() WHERE id = %s",
               (rounds_done, complete, ev_id))
    return {"event_id": ev_id, "standings": len(standings), "matches": total_matches,
            "complete": complete, "changed": rounds_changed or decks_changed}


# ── Sync from hub ──────────────────────────────────────────────────────────

def _current_set() -> str:
    row = db.fetchone("SELECT set_code FROM metas WHERE is_current = TRUE AND format = 'premiere' LIMIT 1")
    return row["set_code"] if row else None


def sync_from_hub(
    sets:        list[str] = None,
    limit:       int  = 0,
    fetch_cards: bool = False,
    since_days:  int  = 0,
    eternal:     bool = False,   # unused; kept for callers
):
    """
    Hub list → for each finished event: skip if complete, else resolve its melee
    ID (hub detail page, once; remembered via events.hub_url) and import/refresh.
    """
    sets = sets or [_current_set() or "IC27"]
    tbls  = _table_names()
    stubs = hub_event_list(sets=sets, since_days=since_days, limit=limit)
    if not stubs:
        log.info("No events in window.")
        return

    known = {r["hub_url"]: r for r in db.fetchall(
        f"SELECT melee_id, hub_url, complete FROM {tbls['events']} WHERE hub_url = ANY(%s)",
        ([s["hub_url"] for s in stubs],))}

    ok = done = fail = nolink = 0
    for i, stub in enumerate(stubs, 1):
        k = known.get(stub["hub_url"])
        if k and k["complete"]:
            done += 1
            continue
        log.info(f"[{i}/{len(stubs)}] {stub['name']} ({stub['date']}, {stub['player_count']}p, {stub['event_level']})")
        try:
            melee_id, place = (k["melee_id"], {}) if k else (None, {})
            if not melee_id:
                hp = hub_event_page(stub["hub_url"])
                melee_id, place = hp["melee_id"], {"venue": hp["venue"], "city": hp["city"]}
            if not melee_id:
                log.warning("  No melee link on hub page: skipping")
                nolink += 1
                continue
            res = import_tournament(melee_id, {**stub, **place}, fetch_cards)
            if res is None:
                fail += 1
            else:
                ok += 1
                if res["complete"]:
                    log.info("  Complete")
        except Exception as e:
            log.error(f"  Failed: {e}", exc_info=True)
            fail += 1

    log.info(f"Sync: {len(stubs)} events, {done} already complete, {ok} checked, "
             f"{fail} failed, {nolink} without melee link")
    _refresh_player_identities()


# ── Refresh placements ─────────────────────────────────────────────────────

def refresh_placements(set_code: str = None, eternal: bool = False, limit: int = 0):
    """Re-fetch final standings for stored events and update placements only."""
    tbls  = _table_names()
    where = "AND e.set_code = %s" if set_code else ""
    lim   = f"LIMIT {int(limit)}" if limit else ""
    events = db.fetchall(
        f"""SELECT e.id, e.melee_id, e.name, e.date FROM {tbls['events']} e
            WHERE e.melee_id IS NOT NULL {where} ORDER BY e.date DESC NULLS LAST {lim}""",
        [set_code] if set_code else None)
    log.info(f"refresh_placements: {len(events)} events")
    fail = 0
    for i, ev in enumerate(events, 1):
        log.info(f"[{i}/{len(events)}] {ev['name']} ({ev['date']})")
        try:
            page = melee_tournament_rounds(ev["melee_id"])
            final_round, standings = _final_standings(page["standings_rounds"])
            for st in standings:
                if st.get("melee_player_id") and st.get("place") is not None:
                    db.execute(
                        f"""UPDATE {tbls['standings']} SET placement = %s
                            WHERE event_id = %s AND melee_player_id = %s AND placement IS DISTINCT FROM %s""",
                        (st["place"], ev["id"], st["melee_player_id"], st["place"]))
            _bracket_fix(ev["id"], final_round, tbls)
        except Exception as e:
            log.error(f"  Failed: {e}")
            fail += 1
    log.info(f"refresh_placements done, {fail} failed")


# ── Helpers ────────────────────────────────────────────────────────────────

def _refresh_player_identities():
    """
    Assign stable identities to any melee_player_ids not yet in player_id_map.
    - New ID, name not seen before → create new identity (confirmed)
    - New ID, name matches existing confirmed identity, no tournament overlap → merge (confirmed)
    - New ID, name matches but tournament overlap → create new identity, flag for review
    """
    try:
        # Find melee_player_ids not yet mapped
        unmapped = db.fetchall("""
            SELECT
                s.melee_player_id,
                s.player_name,
                e.event_ids
            FROM (
                SELECT DISTINCT ON (melee_player_id)
                    melee_player_id,
                    player_name
                FROM standings
                WHERE melee_player_id IS NOT NULL
                  AND player_name IS NOT NULL AND player_name != ''
                  AND NOT EXISTS (
                      SELECT 1 FROM player_id_map m WHERE m.melee_player_id = standings.melee_player_id
                  )
                ORDER BY melee_player_id
            ) s
            JOIN (
                SELECT melee_player_id,
                       ARRAY_AGG(DISTINCT event_id) AS event_ids
                FROM standings
                WHERE melee_player_id IS NOT NULL
                GROUP BY melee_player_id
            ) e ON e.melee_player_id = s.melee_player_id
        """)
        if not unmapped:
            return

        log.info(f"Assigning identities to {len(unmapped)} new melee player IDs...")

        for row in unmapped:
            pid   = row['melee_player_id']
            name  = row['player_name'].strip()
            evts  = set(row['event_ids'] or [])

            identity_id = None
            confidence  = 'manual'
            status      = 'confirmed'

            # ── Pass 1: match by stable melee account UUID (definitive) ──────
            # Check if this standing has a profile URL and we can resolve a UUID
            profile_url = db.fetchone(
                "SELECT melee_profile_url FROM standings WHERE melee_player_id=%s AND melee_profile_url IS NOT NULL LIMIT 1",
                (pid,)
            )
            if profile_url:
                import re as _re, time as _time
                try:
                    sess2 = _get_session()
                    html = sess2.get(profile_url['melee_profile_url'], timeout=15).text
                    m = _re.search(
                        r'userphotos/userprofiles/([a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})',
                        html
                    )
                    if m:
                        uuid_val = m.group(1)
                        username = profile_url['melee_profile_url'].rstrip('/').split('/')[-1]
                        # Check if this UUID already maps to an existing identity
                        existing_uuid = db.fetchone(
                            "SELECT id FROM player_identities WHERE melee_account_id = %s::uuid",
                            (uuid_val,)
                        )
                        if existing_uuid:
                            identity_id = str(existing_uuid['id'])
                            confidence  = 'auto_high'
                            status      = 'confirmed'
                        else:
                            # New identity — create with UUID
                            new_id = db.fetchone(
                                """INSERT INTO player_identities (display_name, melee_account_id, melee_username)
                                   VALUES (%s, %s::uuid, %s) RETURNING id""",
                                (name, uuid_val, username)
                            )
                            identity_id = str(new_id['id'])
                            confidence  = 'auto_high'
                            status      = 'confirmed'
                        _time.sleep(0.2)
                except Exception as e:
                    log.debug(f"UUID fetch failed for {pid}: {e}")

            # ── Pass 2: fall back to name matching if no UUID found ───────────
            if not identity_id:
                existing = db.fetchall("""
                    SELECT pi.id, pi.display_name,
                           ARRAY_AGG(DISTINCT s.event_id) AS event_ids
                    FROM player_id_map m
                    JOIN player_identities pi ON pi.id = m.identity_id
                    JOIN standings s ON s.melee_player_id = m.melee_player_id
                    WHERE LOWER(TRIM(pi.display_name)) = LOWER(TRIM(%s))
                      AND m.status = 'confirmed'
                    GROUP BY pi.id, pi.display_name
                """, (name,))

                for ex in existing:
                    ex_evts = set(ex['event_ids'] or [])
                    if not (evts & ex_evts):
                        # No event overlap — safe to assume same person
                        identity_id = str(ex['id'])
                        confidence  = 'auto_high'
                        status      = 'confirmed'
                        break
                    else:
                        # Same name, overlapping events — could be two different players;
                        # flag both for manual review rather than silently merging
                        confidence = 'auto_low'
                        status     = 'review'

                if not identity_id:
                    new_id = db.fetchone(
                        "INSERT INTO player_identities (display_name) VALUES (%s) RETURNING id",
                        (name,)
                    )
                    identity_id = str(new_id['id'])
                    if confidence == 'auto_low':
                        for ex in existing:
                            db.execute(
                                "UPDATE player_id_map SET status='review' WHERE identity_id=%s",
                                (str(ex['id']),)
                            )

            db.execute("""
                INSERT INTO player_id_map (melee_player_id, identity_id, display_name, confidence, status)
                VALUES (%s, %s::uuid, %s, %s, %s)
                ON CONFLICT (melee_player_id) DO NOTHING
            """, (pid, identity_id, name, confidence, status))

        log.info("Player identity assignment complete.")
        # Opportunistically fetch melee account UUIDs for any identities that
        # have a profile URL in standings but no UUID yet
        _fetch_missing_uuids()
    except Exception as e:
        log.warning(f"Could not refresh player identities: {e}")

def _fetch_missing_uuids():
    """
    For identities that have a melee profile URL in standings but no account UUID yet,
    fetch the UUID from the profile image src.
    Runs after identity assignment so we only fetch for confirmed/new identities.
    Rate-limited to avoid hammering melee.gg.
    """
    import re as _re, time as _time
    try:
        rows = db.fetchall("""
            SELECT DISTINCT
                pi.id            AS identity_id,
                s.melee_profile_url
            FROM player_identities pi
            JOIN player_id_map m ON m.identity_id = pi.id
            JOIN standings s ON s.melee_player_id = m.melee_player_id
            WHERE pi.melee_account_id IS NULL
              AND s.melee_profile_url IS NOT NULL
              AND s.melee_profile_url != ''
            LIMIT 50
        """)
        if not rows:
            return
        log.info(f"Fetching melee UUIDs for {len(rows)} identities...")
        fetched = 0
        for row in rows:
            try:
                html = _get_session().get(row['melee_profile_url'], timeout=15).text
                m = _re.search(
                    r'userphotos/userprofiles/([a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})',
                    html
                )
                if m:
                    uuid_val = m.group(1)
                    # Also grab username from URL
                    username = row['melee_profile_url'].rstrip('/').split('/')[-1]
                    db.execute("""
                        UPDATE player_identities
                        SET melee_account_id = %s::uuid,
                            melee_username   = %s,
                            updated_at       = NOW()
                        WHERE id = %s
                    """, (uuid_val, username, row['identity_id']))
                    fetched += 1
                _time.sleep(0.3)  # be polite
            except Exception as e:
                log.debug(f"UUID fetch failed for {row['melee_profile_url']}: {e}")
        log.info(f"Fetched {fetched} new melee account UUIDs.")
    except Exception as e:
        log.warning(f"_fetch_missing_uuids error: {e}")


def _resolve_uuids_from_decklists():
    """
    For each player identity without a melee_account_id, fetch
    https://melee.gg/Profile/Index/{display_name} and extract the UUID
    from the profile photo src:
      <img src="https://cdn.melee.gg/userphotos/userprofiles/{UUID}.jpg">

    Run manually: python -m scraper.melee --resolve-uuids
    """
    import re as _re, time as _time

    rows = db.fetchall("""
        SELECT id AS identity_id, display_name
        FROM player_identities
        WHERE melee_account_id IS NULL
          AND display_name IS NOT NULL
          AND display_name != ''
        ORDER BY updated_at DESC
        LIMIT 3000
    """)

    if not rows:
        log.info("No identities need UUID resolution.")
        return

    log.info(f"Resolving UUIDs for {len(rows)} identities via profile pages...")
    resolved = skipped = 0
    for row in rows:
        name = row['display_name']
        try:
            sess = _get_session()
            resp = sess.get(f"https://melee.gg/Profile/Index/{name}", timeout=15, allow_redirects=True)
            if resp.status_code != 200:
                log.info(f"  {name}: HTTP {resp.status_code}")
                skipped += 1
                _time.sleep(0.2)
                continue
            html = resp.text
            m = _re.search(
                r'userphotos/userprofiles/([a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})',
                html
            )
            if not m:
                # Profile exists but uses default avatar — no UUID in page
                log.debug(f"  {name}: profile found but no UUID (default avatar)")
                skipped += 1
                _time.sleep(0.2)
                continue

            uuid_val = m.group(1)

            # Check if this UUID already belongs to a different identity (merge case)
            existing = db.fetchone(
                "SELECT id FROM player_identities WHERE melee_account_id = %s::uuid",
                (uuid_val,)
            )
            if existing and str(existing['id']) != str(row['identity_id']):
                log.info(f"  Merging {name} into existing identity {existing['id']}")
                db.execute(
                    "UPDATE player_id_map SET identity_id = %s WHERE identity_id = %s",
                    (existing['id'], row['identity_id'])
                )
                db.execute("DELETE FROM player_identities WHERE id = %s", (row['identity_id'],))
                resolved += 1
            else:
                db.execute("""
                    UPDATE player_identities
                    SET melee_account_id = %s::uuid,
                        melee_username   = %s,
                        updated_at       = NOW()
                    WHERE id = %s
                """, (uuid_val, name, row['identity_id']))
                log.info(f"  ✓ {name} → {uuid_val[:8]}...")
                resolved += 1

            _time.sleep(0.3)
        except Exception as e:
            log.debug(f"  Failed for {name}: {e}")
            _time.sleep(0.2)

    log.info(f"Resolved {resolved}/{len(rows)} UUIDs. ({skipped} skipped — no profile or default avatar)")


def _parse_deck_name(deck_name: str) -> tuple[Optional[str], Optional[str]]:
    """
    'Tobias Beckett, People are Predictable - Naval Intelligence HQ'
    -> ('Tobias Beckett, People are Predictable', 'Naval Intelligence HQ')
    """
    if not deck_name:
        return None, None
    idx = deck_name.rfind(" - ")
    if idx == -1:
        return deck_name.strip(), None
    return deck_name[:idx].strip(), deck_name[idx+3:].strip()


def _parse_record(record: str) -> tuple[int, int, int]:
    """'7-0-0' -> (7, 0, 0)  wins, losses, draws"""
    m = re.match(r"(\d+)-(\d+)-(\d+)", record or "")
    if m:
        return int(m.group(1)), int(m.group(2)), int(m.group(3))
    return 0, 0, 0


def _round_type(name: str) -> str:
    n = name.lower()
    if "final"    in n: return "Finals"
    if "semi"     in n: return "Semifinals"
    if "quarter"  in n: return "Quarterfinals"
    if "top"      in n: return "Top Cut"
    return "Swiss"


@functools.lru_cache(maxsize=None)
def _matches_table_exists(tbl: str = "matches") -> bool:
    try:
        db.fetchone(f"SELECT 1 FROM {tbl} LIMIT 1")
        return True
    except Exception:
        return False


def backfill_deck_variants():
    """Re-apply the variant rule to every variant-leader decklist (tagged or not)."""
    from scraper.deck_insights import VARIANT_LEADERS
    rows = db.fetchall("""
        SELECT DISTINCT s.id, s.leader FROM standings s
        JOIN decklist_cards dc ON dc.standing_id = s.id
        WHERE s.leader LIKE ANY(%s)
    """, [[l + "%" for l in VARIANT_LEADERS]])
    tagged = sum(_tag_variant(row["id"], row["leader"]) for row in rows)
    log.info(f"backfill_deck_variants: {tagged}/{len(rows)} decklists are variants")


# ── CLI ────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Scrape SWU Premier tournaments (hub list → melee.gg)")
    parser.add_argument("--set",   default=None,
                        help="Hub set code(s), comma-separated, e.g. IC27 (default: current meta's set)")
    parser.add_argument("--days",  type=int, default=5, help="Only events from the last N days (0 = all)")
    parser.add_argument("--limit", type=int, default=0, help="Max events (0 = all)")
    parser.add_argument("--melee-id", default=None, help="Import one tournament by melee ID")
    parser.add_argument("--cards", action="store_true", help="Fetch decklists (needed to mark events complete)")
    parser.add_argument("--force", action="store_true", help="With --melee-id: re-pull all matches")
    parser.add_argument("--backfill-variants",  action="store_true", help="Re-tag variant-leader decklists")
    parser.add_argument("--refresh-placements", action="store_true", help="Re-fetch placements for stored events")
    parser.add_argument("--resolve-uuids",      action="store_true", help="Resolve melee account UUIDs")
    args = parser.parse_args()
    sets = [x.strip().upper() for x in args.set.split(",")] if args.set else None

    if args.backfill_variants:
        backfill_deck_variants()
    elif args.resolve_uuids:
        _resolve_uuids_from_decklists()
    elif args.refresh_placements:
        refresh_placements(set_code=sets[0] if sets else None, limit=args.limit)
    elif args.melee_id:
        import_tournament(args.melee_id, fetch_cards=args.cards, force=args.force)
    else:
        sync_from_hub(sets=sets, limit=args.limit, fetch_cards=args.cards, since_days=args.days)
    log.info("Done.")

"""
api/main.py
~~~~~~~~~~~
FastAPI app — serves both the API and the static frontend.

Run with:
    uvicorn api.main:app --reload --host 0.0.0.0 --port 8000
"""

from __future__ import annotations


import asyncio
import json
import csv as _csv
import io
import os
import re
import secrets
import time as _time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple, Optional


import httpx

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

import db

app = FastAPI(title="SWU Cards", version="1.0.0")


# ── Meta / date-range filter helper ───────────────────────────────────────────
# When a meta_id is provided (e.g. "JTL-post-ban", "SOR") we translate it into
# a date range filter on events.date rather than a simple set_code match.
# This means a query for "JTL-post-ban" only includes events that took place
# between 2025-04-11 and 2025-07-11, not all JTL events.

# Step time-decay by event week: the last two weekends that had events at 100%
# (plus the weekend in progress, until Monday), then 75%, 50%, 25%,
# older ones ~0 (a tiny weight, not 0, so leaders seen only in old events don't
# divide by zero). Weeks without events are skipped.
_DECAY_STEPS = (1.0, 1.0, 0.75, 0.5, 0.25)
_DECAY_OLD   = 1e-6

PQ_TIERS = ('Planetary Qualifier', 'Sector Qualifier', 'Regional Championship', 'Galactic Championship')


class StatScope(NamedTuple):
    """Event scope + time-decay weight shared by every stat endpoint.

    sql    — "AND …" fragment on the events alias: not in the future, inside the
             meta/day window (if any), and the event tier filter (PQ+ default).
    params — bind params for sql.
    w      — SQL weight expression per row (step decay by event week, see
             _DECAY_STEPS) or "1.0" when decay is off.

    Weeks (Mon–Sun) without events are skipped, so a holiday break doesn't age
    the data. Decay is anchored at the window's end: min(today, meta end_date − 1 day), so a
    closed meta keeps sensible weights (its last weekend ≈ 1.0) rather than
    shrinking toward zero. Convention: displayed counts (decks, matches) stay raw;
    rates and shares (meta share, T8 rate, conversion, win rate, inclusion) use w.
    """
    sql: str
    params: list
    w: str


def stat_scope(meta_id: Optional[str] = None, days: Optional[int] = None,
               event_level: Optional[str] = None, decay: bool = True,
               alias: str = "e", min_players: int = 0) -> StatScope:
    import datetime as _dt
    parts, params = [f"{alias}.date <= CURRENT_DATE"], []
    anchor: Optional[_dt.date] = None
    if days:
        parts.append(f"{alias}.date >= CURRENT_DATE - %s * INTERVAL '1 day'")
        params.append(int(days))
    if meta_id:
        row = db.fetchone("SELECT start_date, end_date FROM metas WHERE id = %s", (meta_id,))
        if not row:
            parts.append(f"{alias}.set_code = %s")
            params.append(meta_id.split("-")[0])
        else:
            if row.get("start_date"):
                parts.append(f"{alias}.date >= %s")
                params.append(row["start_date"])
            if row.get("end_date"):
                parts.append(f"{alias}.date < %s")
                params.append(row["end_date"])
                anchor = min(_dt.date.today(), row["end_date"] - _dt.timedelta(days=1))
    tsql, tparams = tier_filter_sql(event_level)
    parts.append(tsql[4:].replace("e.", f"{alias}."))
    params.extend(tparams)
    if min_players and min_players > 0:
        # Same rule as the Leaders grid: events with more than N players
        # (unknown player counts kept).
        parts.append(f"({alias}.player_count IS NULL OR {alias}.player_count > %s)")
        params.append(int(min_players))
    if decay:
        anchor_d = anchor or _dt.date.today()
        weeks, dates = _event_calendar()
        cases = " ".join(f"WHEN DATE '{d.isoformat()}' THEN {_event_weight(d, anchor_d, weeks)}"
                         for d in dates if d <= anchor_d)
        # ELSE: an event newer than the cached calendar → current week, full weight.
        w = f"(CASE {alias}.date {cases} ELSE 1.0 END)::FLOAT" if cases else "1.0::FLOAT"
    else:
        w = "1.0::FLOAT"
    return StatScope("AND " + " AND ".join(parts), params, w)

_EVENT_CAL: dict = {"t": 0.0, "weeks": frozenset(), "dates": ()}

def _event_calendar() -> tuple[frozenset, tuple]:
    """(Mondays of weeks that had any event, distinct event dates), cached 5 min."""
    import datetime as _dt, time as _time
    if _time.time() - _EVENT_CAL["t"] > _LEADERS_TTL:
        rows = db.fetchall("SELECT DISTINCT date FROM events WHERE date <= CURRENT_DATE ORDER BY date")
        dates = tuple(r["date"] for r in rows)
        _EVENT_CAL.update(t=_time.time(), dates=dates,
                          weeks=frozenset(d - _dt.timedelta(days=d.weekday()) for d in dates))
    return _EVENT_CAL["weeks"], _EVENT_CAL["dates"]

def _event_weight(d, anchor, weeks: frozenset) -> float:
    """Decay weight for an event on date d: rank = past weeks (before the anchor's
    week) that had events and are newer than d's week, looked up in _DECAY_STEPS.
    The anchor's own week doesn't count, so on Fri–Sun the weekend in progress and
    the previous two are all 100%; the steps shift on Monday."""
    import datetime as _dt
    wk = lambda x: x - _dt.timedelta(days=x.weekday())
    rank = sum(1 for m in weeks if wk(d) < m < wk(anchor))
    return _DECAY_STEPS[rank] if rank < len(_DECAY_STEPS) else _DECAY_OLD

def tier_filter_sql(event_level: Optional[str] = None) -> tuple[str, list]:
    """SQL fragment + params to filter events by tier.
    Default (None/empty): PQ and above. NULL event_level rows are treated as PQ+.
    """
    if event_level == "showdown":
        return "AND e.event_level = %s", ["Store Showdown"]
    if event_level == "planetary":
        return "AND e.event_level = %s", ["Planetary Qualifier"]
    if event_level == "galactic":
        return "AND e.event_level IN (%s, %s)", ["Galactic Championship", "Regional Championship"]
    phs = ", ".join(["%s"] * len(PQ_TIERS))
    return f"AND (e.event_level IS NULL OR e.event_level IN ({phs}))", list(PQ_TIERS)


def meta_date_filter(meta_id: Optional[str], days: Optional[int] = None,
                     event_level: Optional[str] = None) -> tuple[str, list]:
    """
    Returns (sql_fragment, params) for filtering events by meta era and/or
    a rolling window of the last N days.
    Returns ('', []) when neither meta_id nor days is set (callers use
    materialized views / decay path; tier filter is baked into those).
    When filters are active, always appends a tier filter (PQ+ by default).
    """
    if not meta_id and not days:
        return "", []

    parts, params = ["e.date <= CURRENT_DATE"], []

    if days:
        parts.append("e.date >= CURRENT_DATE - INTERVAL '%s days'")
        params.append(days)

    if meta_id:
        row = db.fetchone(
            "SELECT start_date, end_date FROM metas WHERE id = %s",
            (meta_id,)
        )
        if not row:
            set_code = meta_id.split("-")[0]
            parts.append("e.set_code = %s")
            params.append(set_code)
        else:
            if row.get("start_date"):
                parts.append("e.date >= %s")
                params.append(row["start_date"])
            if row.get("end_date"):
                parts.append("e.date < %s")
                params.append(row["end_date"])

    tsql, tparams = tier_filter_sql(event_level)
    parts.append(tsql[4:])  # strip leading "AND "
    params.extend(tparams)

    return "AND " + " AND ".join(parts), params

def _tnames(format: str) -> dict:
    """Return DB table names for the standard format."""
    return {
        "events":         "events",
        "standings":      "standings",
        "decklist_cards": "decklist_cards",
        "matches":        "matches",
    }

# ── Deck variant helpers ───────────────────────────────────────────────────────
# Some leaders have mono-aspect variant builds (Lando Full Sabacc: "... Vigilance",
# "... Heroic", "... Cunning", ...; rule in scraper/deck_insights.variant_for_copies).
# The variant label is appended to standings.leader at scrape time. Strip it for card lookups.
_DECK_VARIANTS = ('Vigilance', 'Heroic', 'Cunning', 'Command', 'Aggression', 'Villainous')
_DECK_VARIANT_RE = "' (" + '|'.join(_DECK_VARIANTS) + ")$'"

def _canonical_leader(ldr: str) -> str:
    """Return the base leader string without any appended deck variant label."""
    for v in _DECK_VARIANTS:
        if ldr.endswith(' ' + v) and ', ' in ldr:
            return ldr[:-(len(v) + 1)]
    return ldr


# ── World-aware base group helpers ─────────────────────────────────────────────
# A world-specific group_key (e.g. 'vigilance__naboo') is only used when the
# standing's world column matches the world in the key; otherwise the deck falls
# back to the plain aspect bucket (keyed by aspect, e.g. 'Vigilance'). This separates
# "plays Naboo indicator cards" from "just uses a Naboo base for resources".
_BG  = ("CASE"
        " WHEN br.group_key ~ '^[a-z]+__(naboo|endor|kashyyyk|tatooine)$'"
        "      AND LOWER({w}) = split_part(br.group_key, '__', 2)"
        "   THEN COALESCE(br.label, br.group_key, {b})"
        " WHEN br.group_key ~ '^[a-z]+__(naboo|endor|kashyyyk|tatooine)$'"
        "   THEN COALESCE(br.aspect, {b})"
        " ELSE COALESCE(br.label, br.group_key, {b}) END")
_BK  = ("CASE"
        " WHEN br.group_key ~ '^[a-z]+__(naboo|endor|kashyyyk|tatooine)$'"
        "      AND LOWER({w}) = split_part(br.group_key, '__', 2)"
        "   THEN br.group_key"
        # A world base without its world's cards joins the plain-aspect bucket,
        # keyed by aspect exactly like the plain bases themselves.
        " WHEN br.group_key ~ '^[a-z]+__(naboo|endor|kashyyyk|tatooine)$'"
        "   THEN COALESCE(br.aspect, {b})"
        " WHEN br.group_key ~ '__plain$'"
        "   THEN COALESCE(br.aspect, {b})"
        " ELSE COALESCE(br.group_key, {b}) END")

def _bg(w: str, b: str, sid: str = "NULL") -> str: return _BG.format(w=w, b=b)
def _bk(w: str, b: str, sid: str = "NULL") -> str: return _BK.format(w=w, b=b)

SWT_JOIN = "LEFT JOIN standing_world_tag swt ON swt.standing_id = s.id"

_WORLD_GK = re.compile(r'^[a-z]+__(naboo|endor|kashyyyk|tatooine)$')

def _world_filter_for_bases(base_names: list[str]) -> tuple[str, list]:
    """SQL fragment + params restricting standings (alias s) to the world implied
    by a base group, mirroring how the leader grid buckets decks (_BG/_BK).

    • World group (every base maps to one world, e.g. "Aggression Kashyyyk"):
      require s.world = that world, i.e. only decks playing the world cards.
    • Plain group (bases set, no single world): require s.world IS NULL so
      world-trait builds don't bleed into the plain aspect bucket.
    • No base group: no filter.
    """
    if not base_names:
        return "", []
    rows = db.fetchall(
        "SELECT group_key FROM base_reference WHERE name = ANY(%s::text[])",
        [base_names],
    )
    worlds = {m.group(1) for r in rows if (m := _WORLD_GK.match(r.get('group_key') or ''))}
    if len(worlds) == 1:
        return "AND LOWER(s.world) = %s", [worlds.pop()]
    return "AND s.world IS NULL", []


def _parse_base_group(base_group: Optional[str]) -> list[str]:
    return [b.strip() for b in base_group.split('|') if b.strip()] if base_group else []


def _base_group_filter(base_names: list[str], base_label: Optional[str] = None,
                       alias: str = "s") -> tuple[str, list]:
    """Base-group restriction on a standings alias: base in the group AND the
    deck falls in the same world-aware bucket the leader grid shows.

    With base_label (the grid's group label, e.g. "Aggression Kashyyyk" vs
    "Aggression"), match the grid's _BG expression exactly — this is the only
    unambiguous form, since a world base played without its world cards lands
    in the plain bucket with the same base list. Without a label, fall back to
    inferring the world from the base names. ('', []) when no group."""
    if not base_names:
        return "", []
    if base_label and base_label != "All bases":
        # Resolve the label per base in Python (mirrors _BG), so the SQL is a
        # plain OR of (base, world-condition) pairs rather than a correlated subquery.
        refs = {r["name"]: r for r in db.fetchall(
            "SELECT name, label, group_key, aspect FROM base_reference WHERE name = ANY(%s::text[])",
            [base_names])}
        clauses, params = [], []
        for b in base_names:
            r = refs.get(b)
            m = _WORLD_GK.match((r or {}).get("group_key") or "")
            if m:
                world = m.group(1)
                if (r.get("label") or r.get("group_key") or b) == base_label:
                    clauses.append(f"({alias}.base = %s AND LOWER({alias}.world) = %s)")
                    params += [b, world]
                elif (r.get("aspect") or b) == base_label:
                    clauses.append(f"({alias}.base = %s AND LOWER(COALESCE({alias}.world, '')) <> %s)")
                    params += [b, world]
            elif ((r or {}).get("label") or (r or {}).get("group_key") or b) == base_label:
                clauses.append(f"{alias}.base = %s")
                params.append(b)
        if not clauses:
            return "AND FALSE", []
        return "AND (" + " OR ".join(clauses) + ")", params
    if base_label == "All bases":
        return f"AND {alias}.base = ANY(%s::text[])", [base_names]
    wsql, wparams = _world_filter_for_bases(base_names)
    if alias != "s":
        wsql = wsql.replace("s.world", f"{alias}.world")
    return f"AND {alias}.base = ANY(%s::text[]) {wsql}", [base_names, *wparams]

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

FRONTEND_DIR = Path(__file__).parent.parent / "frontend"
LOAN_DIR     = Path(__file__).parent.parent / "loan"

# ── Static frontend ────────────────────────────────────────────────────────
app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


@app.get("/", include_in_schema=False)
def index(request: Request):
    host = request.headers.get("host", "")
    if host.startswith("loan."):
        # Same URL for everyone; phones get the mobile-optimized build.
        ua = request.headers.get("user-agent", "")
        view = request.cookies.get("loan_view")  # manual override: "desktop" | "mobile"
        mobile = view == "mobile" or (view != "desktop" and _MOBILE_UA.search(ua))
        return FileResponse(
            str(LOAN_DIR / ("mobile.html" if mobile else "index.html")),
            headers={"Cache-Control": "no-cache, no-store, must-revalidate", "Vary": "User-Agent, Cookie"},
        )
    return FileResponse(
        str(FRONTEND_DIR / "index.html"),
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


_MOBILE_UA = re.compile(r"Mobi|Android|iPhone|iPod", re.I)

@app.get("/favicon.svg", include_in_schema=False)
def favicon_svg():
    return FileResponse(str(FRONTEND_DIR / "favicon.svg"), media_type="image/svg+xml")

@app.get("/favicon.ico", include_in_schema=False)
def favicon_ico():
    return FileResponse(str(FRONTEND_DIR / "favicon.svg"), media_type="image/svg+xml")

# =============================================================================
#  HEALTH
# =============================================================================

@app.get("/health")
def health():
    return {"status": "ok"}


# =============================================================================
#  SUMMARY
# =============================================================================

@app.get("/api/summary")
def summary(format: str = Query("standard"), meta_id: Optional[str] = Query(None), days: Optional[int] = Query(None), min_players: int = Query(0)):
    """Counts for the home stats bar, over the same event scope as the stats
    (meta/day window + PQ+ tier filter)."""
    t  = _tnames(format)
    sc = stat_scope(meta_id, days, decay=False)
    ev = stat_scope(meta_id, days, decay=False, alias="ev")
    mp_sql    = f"AND (e.player_count IS NULL OR e.player_count > %s)"  if min_players > 0 else ""
    mp_sql_ev = f"AND (ev.player_count IS NULL OR ev.player_count > %s)" if min_players > 0 else ""
    mp_p = [min_players] if min_players > 0 else []

    row = db.fetchone(f"""
        SELECT
            (SELECT COUNT(*) FROM {t['events']} ev
             WHERE 1=1 {ev.sql} {mp_sql_ev})                       AS total_events,
            COUNT(DISTINCT s.id)                                    AS total_standings,
            COUNT(DISTINCT s.leader) FILTER (WHERE s.leader IS NOT NULL)
                                                                    AS unique_leaders,
            COUNT(DISTINCT s.id) FILTER (WHERE s.has_decklist)     AS decklists_with_cards,
            MAX(e.date)                                             AS last_event_date,
            (SELECT COUNT(*) FROM {t['matches']} m
             JOIN {t['events']} e ON e.id = m.event_id
             WHERE 1=1 {sc.sql} {mp_sql})            AS total_matches
        FROM {t['events']} e
        LEFT JOIN {t['standings']} s ON s.event_id = e.id
        WHERE 1=1 {sc.sql} {mp_sql}
    """, ev.params + mp_p + sc.params + mp_p + sc.params + mp_p)
    return row or {}


# =============================================================================
#  LEADERS  —  Home page grid + meta overview
# =============================================================================

_leaders_cache: dict = {}       # key: param tuple → {"ts": float, "data": list}
_meta_call_cache: dict = {}     # key: param tuple → {"ts": float, "data": dict}
_by_base_cache: dict = {}       # key: param tuple → {"ts": float, "data": list}
_players_cache: dict = {}       # key: param tuple → {"ts": float, "data": dict}
_karabast_cache: dict = {}      # key: min_matches → {"ts": float, "data": list}
_LEADERS_TTL = 300              # 5 minutes


def _leader_match_rates(t: dict, sc: StatScope, by_base: bool = False) -> dict:
    """Decay-weighted match win rate per leader (or (leader, base) when by_base).
    Returns {key: {match_win_rate (weighted), match_wins, match_games (raw)}}."""
    b1, b2, bk = (", p1_base", ", p2_base", ", base") if by_base else ("", "", "")
    rows = db.fetchall(f"""
        SELECT leader{bk},
            SUM({sc.w} * mw)::FLOAT / NULLIF(SUM({sc.w} * mg), 0) AS match_win_rate,
            SUM({sc.w} * mw)::FLOAT AS w_wins,
            SUM({sc.w} * mg)::FLOAT AS w_games,
            SUM(mw)::INT AS match_wins,
            SUM(mg)::INT AS match_games
        FROM (
            SELECT event_id, p1_leader AS leader{b1 and ', p1_base AS base'},
                COUNT(*) FILTER (WHERE winner = 'p1') AS mw,
                COUNT(*)                              AS mg
            FROM {t['matches']}
            WHERE p1_leader IS NOT NULL {'AND p1_base IS NOT NULL' if by_base else ''}
              AND winner IN ('p1','p2')
            GROUP BY event_id, p1_leader{b1}
            UNION ALL
            SELECT event_id, p2_leader{b2},
                COUNT(*) FILTER (WHERE winner = 'p2'),
                COUNT(*)
            FROM {t['matches']}
            WHERE p2_leader IS NOT NULL {'AND p2_base IS NOT NULL' if by_base else ''}
              AND winner IN ('p1','p2')
            GROUP BY event_id, p2_leader{b2}
        ) ml
        JOIN {t['events']} e ON e.id = ml.event_id
        WHERE 1=1 {sc.sql}
        GROUP BY leader{bk}
    """, sc.params)
    return {((r['leader'], r['base']) if by_base else r['leader']): r for r in rows}


def _hri_avgs(t: dict, sc: StatScope, group_cols: tuple, t8_only: bool = False,
              extra_sql: str = "", extra_params: Optional[list] = None) -> list[dict]:
    """Decay-weighted average HRI rating of pilots, grouped by group_cols
    (e.g. ("s.leader",) or ("s.leader", "s.base"); () for a global average).
    Each row: group columns + avg_hri_rating + rated_count (raw)."""
    sel = "".join(f"{c}, " for c in group_cols)
    grp = ("GROUP BY " + ", ".join(group_cols)) if group_cols else ""
    return db.fetchall(f"""
        SELECT {sel}
            ROUND(SUM({sc.w} * pi.hri_rating) / NULLIF(SUM({sc.w}), 0))::INT AS avg_hri_rating,
            COUNT(*)::INT AS rated_count
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        JOIN player_id_map m ON m.melee_player_id = s.melee_player_id
            AND m.status != 'rejected'
        JOIN player_identities pi ON pi.id = m.identity_id
        WHERE s.leader IS NOT NULL
          AND s.placement IS NOT NULL
          AND pi.hri_rating IS NOT NULL
          {'AND s.placement <= 8' if t8_only else ''}
          {sc.sql} {extra_sql}
        {grp}
    """, sc.params + (extra_params or []))

@app.get("/api/leaders")
def leaders(
    meta_id:   Optional[str] = Query(None),
    min_decks: int            = Query(1),
    or_has_t8: bool           = Query(False, description="Also include leaders with any top-8 finish regardless of deck count"),
    format:       str            = Query("standard"),
    days:         Optional[int]  = Query(None),
    decay:        bool           = Query(True),
    event_level:  Optional[str]  = Query(None),
):
    """
    Returns aggregated leader stats (summed across all bases).
    Includes conversion vs expected (T8 rate / meta-average T8 rate).
    meta_id filters by date range derived from the metas table
    (e.g. 'JTL-post-ban', 'SOR', 'LAW').
    """
    _ck = (meta_id, min_decks, or_has_t8, format, days, decay, event_level)
    _ce = _leaders_cache.get(_ck)
    if _ce and _time.time() < _ce["ts"] + _LEADERS_TTL:
        return _ce["data"]

    t  = _tnames(format)
    sc = stat_scope(meta_id, days, event_level, decay)
    w  = sc.w

    t8_having = "OR COUNT(*) FILTER (WHERE s.placement <= 8) >= 1" if or_has_t8 else ""

    rows = db.fetchall(f"""
        SELECT
            s.leader,
            COUNT(*)::INT                                          AS total_decks,
            COUNT(*) FILTER (WHERE s.placement <= 8)::INT          AS top8_count,
            COUNT(*) FILTER (WHERE s.placement = 1)::INT           AS wins,
            SUM({w})                                               AS w_decks,
            COALESCE(SUM({w}) FILTER (WHERE s.placement <= 8), 0)  AS w_top8
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        WHERE s.leader IS NOT NULL
          AND s.placement IS NOT NULL
          {sc.sql}
        GROUP BY s.leader
        HAVING COUNT(*) >= %s {t8_having}
    """, sc.params + [min_decks])

    mw_by_leader = _leader_match_rates(t, sc)
    for r in rows:
        mw = mw_by_leader.get(r['leader'], {})
        r['match_win_rate'] = mw.get('match_win_rate')
        r['match_games']    = mw.get('match_games', 0)

    if not rows:
        return []

    total_w_decks = sum(r["w_decks"] for r in rows)
    total_w_t8s   = sum(r["w_top8"]  for r in rows)
    meta_t8_rate  = (total_w_t8s / total_w_decks) if total_w_decks else 0

    # Percentile conversions (decay-weighted)
    def _pct(frac: float) -> str:
        return (f"ROUND((SUM({w}) FILTER (WHERE s.placement <= "
                f"GREATEST(CEIL(e.player_count::numeric * {frac})::INT, 1))"
                f" / NULLIF(SUM({w}), 0) / {frac})::numeric, 3)")
    pct_rows = db.fetchall(f"""
        SELECT
            s.leader,
            {_pct(0.50)} AS t50_conv,
            {_pct(0.25)} AS t25_conv,
            {_pct(0.10)} AS t10_conv,
            {_pct(0.01)} AS t1_conv
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        WHERE s.leader IS NOT NULL
          AND s.placement IS NOT NULL
          {sc.sql}
        GROUP BY s.leader
    """, sc.params)
    pct_by_leader = {r['leader']: r for r in pct_rows}

    hri_by_leader    = {r['leader']: r['avg_hri_rating'] for r in _hri_avgs(t, sc, ("s.leader",))}
    hri_t8_by_leader = {r['leader']: {'avg_hri_rating_t8': r['avg_hri_rating'],
                                      't8_rated_count':    r['rated_count']}
                        for r in _hri_avgs(t, sc, ("s.leader",), t8_only=True)}
    global_avg_hri   = (_hri_avgs(t, sc, ()) or [{}])[0].get('avg_hri_rating')

    # Percentile thresholds on delta (leader T8 avg − global all-pilots avg)
    # Normalizes out the bias from good players clustering into popular leaders
    _deltas = sorted(
        r['avg_hri_rating_t8'] - global_avg_hri
        for r in hri_t8_by_leader.values()
        if r['avg_hri_rating_t8'] and r['t8_rated_count'] >= 1
    ) if global_avg_hri else []
    if len(_deltas) >= 5:
        delta_p25 = _deltas[int(len(_deltas) * 0.25)]
        delta_p75 = _deltas[int(len(_deltas) * 0.75)]
    else:
        delta_p25 = delta_p75 = None

    result = []
    for r in rows:
        w_decks = r.pop("w_decks")
        w_top8  = r.pop("w_top8")
        t8_rate = w_top8 / w_decks if w_decks else 0
        conversion = round(t8_rate / meta_t8_rate, 3) if meta_t8_rate else None
        pct = pct_by_leader.get(r['leader'], {})

        hri_all = hri_by_leader.get(r['leader'])
        hri_t8_data = hri_t8_by_leader.get(r['leader'], {})
        hri_t8 = hri_t8_data.get('avg_hri_rating_t8')
        t8_rated = hri_t8_data.get('t8_rated_count', 0)
        skill_delta = (hri_t8 - global_avg_hri) if (global_avg_hri and hri_t8 and t8_rated >= 3) else None
        if skill_delta is not None and delta_p25 is not None:
            if skill_delta >= delta_p75:
                skill_badge = 'high'
            elif skill_delta <= delta_p25:
                skill_badge = 'low'
            else:
                skill_badge = None
        else:
            skill_badge = None

        result.append({
            **r,
            "meta_share":        round(w_decks / total_w_decks, 4) if total_w_decks else 0,
            "t8_rate":           round(t8_rate, 4),
            "conversion":        conversion,
            "t50_conv":          float(pct['t50_conv']) if pct.get('t50_conv') is not None else None,
            "t25_conv":          float(pct['t25_conv']) if pct.get('t25_conv') is not None else None,
            "t10_conv":          float(pct['t10_conv']) if pct.get('t10_conv') is not None else None,
            "t1_conv":           float(pct['t1_conv'])  if pct.get('t1_conv')  is not None else None,
            "avg_hri_rating":    hri_all,
            "avg_hri_rating_t8": hri_t8,
            "skill_delta":       skill_delta,
            "skill_badge":       skill_badge,
        })

    result.sort(key=lambda x: x["meta_share"], reverse=True)
    _leaders_cache[_ck] = {"ts": _time.time(), "data": result}
    return result


# =============================================================================
#  LEADER+BASE COMBOS  —  Home page breakdown by leader+base group
# =============================================================================

@app.get("/api/leaders/by-base")
def leaders_by_base(
    meta_id:     Optional[str] = Query(None),
    min_decks:   int            = Query(1),
    or_has_t8:   bool           = Query(False),
    format:      str            = Query("standard"),
    days:        Optional[int]  = Query(None),
    decay:       bool           = Query(True),
    event_level: Optional[str]  = Query(None),
    min_players: int             = Query(0),
):
    """
    Returns stats for each leader+base-group combo.
    Base groups use aspect/ability classification: plain, splash, force, or rare.
    """
    _ck = (meta_id, min_decks, or_has_t8, format, days, decay, event_level, min_players)
    _ce = _by_base_cache.get(_ck)
    if _ce and _time.time() < _ce["ts"] + _LEADERS_TTL:
        return _ce["data"]

    t = _tnames(format)
    sc = stat_scope(meta_id, days, event_level, decay, min_players=min_players)
    w = sc.w

    t8_having = "OR COUNT(*) FILTER (WHERE s.placement <= 8) >= 1" if or_has_t8 else ""

    rows = db.fetchall(f"""
        SELECT s.leader, s.base,
               {_bg('s.world','s.base')} AS base_group,
               {_bk('s.world','s.base')} AS base_key,
               br.aspect     AS base_aspect,
               COUNT(*)::INT                                          AS total_decks,
               COUNT(*) FILTER (WHERE s.placement <= 8)::INT          AS top8_count,
               COUNT(*) FILTER (WHERE s.placement = 1)::INT           AS wins,
               SUM({w})                                               AS w_decks,
               COALESCE(SUM({w}) FILTER (WHERE s.placement <= 8), 0)  AS w_top8
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        LEFT JOIN base_reference br ON br.name = s.base
        WHERE s.leader IS NOT NULL AND s.base IS NOT NULL
          AND s.placement IS NOT NULL
          {sc.sql}
        GROUP BY s.leader, s.base, br.label, br.group_key, br.aspect, s.world
        HAVING COUNT(*) >= %s {t8_having}
    """, sc.params + [min_decks])

    if not rows:
        return []

    mw_by_lb = _leader_match_rates(t, sc, by_base=True)

    # Compute meta-wide T8 rate for conversion denominator
    total_w_decks = sum(r['w_decks'] for r in rows)
    total_w_t8s   = sum(r['w_top8']  for r in rows)
    meta_t8_rate  = (total_w_t8s / total_w_decks) if total_w_decks else 0

    # Avg HRI rating per (leader, base) — weighted into combo groups below
    hri_by_pair    = {(r['leader'], r['base']): r
                      for r in _hri_avgs(t, sc, ("s.leader", "s.base"),
                                         extra_sql="AND s.base IS NOT NULL")}
    hri_t8_by_pair = {(r['leader'], r['base']): {'avg_hri_rating_t8': r['avg_hri_rating'],
                                                 't8_rated_count':    r['rated_count']}
                      for r in _hri_avgs(t, sc, ("s.leader", "s.base"), t8_only=True,
                                         extra_sql="AND s.base IS NOT NULL")}
    global_avg_hri = (_hri_avgs(t, sc, ()) or [{}])[0].get('avg_hri_rating')

    # Aggregate by leader + base group
    groups: dict = {}
    for r in rows:
        grp_key   = r['base_key']   or r['base']
        grp_lbl   = r['base_group'] or r['base']
        aspect    = r['base_aspect'] or 'none'

        combo_key = f"{r['leader']}|||{grp_key}"
        if combo_key not in groups:
            groups[combo_key] = {
                'leader':           r['leader'],
                'base_group':       grp_lbl,
                'base_key':         grp_key,
                'aspect':           aspect,
                'total_decks':      0,
                'top8_count':       0,
                'wins':             0,
                '_w_decks':         0.0,
                '_w_top8':          0.0,
                '_w_mwins':         0.0,
                '_w_mgames':        0.0,
                '_match_games':     0,
                '_hri_sum':         0,
                '_hri_count':       0,
                '_hri_t8_sum':      0,
                '_hri_t8_count':    0,
                'bases':            [],
            }
        groups[combo_key]['total_decks']  += r['total_decks']
        groups[combo_key]['top8_count']   += r['top8_count']
        groups[combo_key]['wins']         += r['wins']
        _ac = groups[combo_key].setdefault('_aspect_n', {})
        _ac[aspect] = _ac.get(aspect, 0) + r['total_decks']
        groups[combo_key]['_w_decks']     += r['w_decks']
        groups[combo_key]['_w_top8']      += r['w_top8']
        mw = mw_by_lb.get((r['leader'], r['base']), {})
        groups[combo_key]['_w_mwins']     += mw.get('w_wins')  or 0
        groups[combo_key]['_w_mgames']    += mw.get('w_games') or 0
        groups[combo_key]['_match_games'] += mw.get('match_games') or 0
        if r['base'] not in groups[combo_key]['bases']:
            groups[combo_key]['bases'].append(r['base'])
        hri = hri_by_pair.get((r['leader'], r['base']))
        if hri and hri['avg_hri_rating']:
            groups[combo_key]['_hri_sum']   += hri['avg_hri_rating'] * hri['rated_count']
            groups[combo_key]['_hri_count'] += hri['rated_count']
        hri_t8 = hri_t8_by_pair.get((r['leader'], r['base']))
        if hri_t8 and hri_t8['avg_hri_rating_t8']:
            groups[combo_key]['_hri_t8_sum']   += hri_t8['avg_hri_rating_t8'] * hri_t8['t8_rated_count']
            groups[combo_key]['_hri_t8_count'] += hri_t8['t8_rated_count']

    # Percentile thresholds on delta (leader T8 avg − global all-pilots avg)
    _deltas = sorted(
        round(g['_hri_t8_sum'] / g['_hri_t8_count']) - global_avg_hri
        for g in groups.values()
        if g['_hri_t8_count'] >= 1
    ) if global_avg_hri else []
    if len(_deltas) >= 5:
        delta_p25 = _deltas[int(len(_deltas) * 0.25)]
        delta_p75 = _deltas[int(len(_deltas) * 0.75)]
    else:
        delta_p25 = delta_p75 = None

    result = []
    for g in groups.values():
        # Variant rows span several bases: report the aspect most of their decks play.
        _ac = g.pop('_aspect_n', {})
        if g['base_key'] == '*' and _ac:
            g['aspect'] = max(_ac, key=_ac.get)
        t8_rate = g['_w_top8'] / g['_w_decks'] if g['_w_decks'] else 0
        conversion = round(t8_rate / meta_t8_rate, 3) if meta_t8_rate else None
        avg_hri    = round(g['_hri_sum']    / g['_hri_count'])    if g['_hri_count']    else None
        avg_hri_t8 = round(g['_hri_t8_sum'] / g['_hri_t8_count']) if g['_hri_t8_count'] else None
        skill_delta = (avg_hri_t8 - global_avg_hri) if (global_avg_hri and avg_hri_t8 and g['_hri_t8_count'] >= 1) else None
        if skill_delta is not None and delta_p25 is not None:
            if skill_delta >= delta_p75:
                skill_badge = 'high'
            elif skill_delta <= delta_p25:
                skill_badge = 'low'
            else:
                skill_badge = None
        else:
            skill_badge = None
        result.append({
            **{k: v for k, v in g.items() if not k.startswith('_')},
            'meta_share':        round(g['_w_decks'] / total_w_decks, 4) if total_w_decks else 0,
            't8_rate':           round(t8_rate, 4),
            'conversion':        conversion,
            'match_win_rate':    round(g['_w_mwins'] / g['_w_mgames'], 4) if g['_w_mgames'] else None,
            'match_games':       g['_match_games'],
            'avg_hri_rating':    avg_hri,
            'avg_hri_rating_t8': avg_hri_t8,
            'skill_delta':       skill_delta,
            'skill_badge':       skill_badge,
        })

    result.sort(key=lambda x: x['meta_share'], reverse=True)
    _by_base_cache[_ck] = {"ts": _time.time(), "data": result}
    return result


# =============================================================================
#  LEADER BASE-GROUPS LOOKUP
# =============================================================================

@app.get("/api/leader/{leader}/base-groups")
def leader_base_groups(
    leader:      str,
    format:      str           = Query("standard"),
    meta_id:     Optional[str] = Query(None),
    days:        Optional[int] = Query(None),
    event_level: Optional[str] = Query(None),
    min_players: int           = Query(0, description="Only events with more than this many players (Leaders grid uses 32)"),
):
    """
    Returns [{label, aspect, bases}] for a single leader.
    Used by the frontend to resolve a base_group display label → raw base names
    when routing from a URL that only carries base_group.
    """
    t  = _tnames(format)
    sc = stat_scope(meta_id, days, event_level, decay=False, min_players=min_players)

    rows = db.fetchall(f"""
        SELECT s.base,
               {_bg('s.world','s.base')} AS base_group,
               br.aspect AS base_aspect
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        LEFT JOIN base_reference br ON br.name = s.base
        WHERE s.leader = %s
          AND s.base IS NOT NULL
          AND s.placement IS NOT NULL
          {sc.sql}
        GROUP BY s.base, br.label, br.group_key, br.aspect, s.world
    """, [leader] + sc.params)

    groups: dict = {}
    for r in rows:
        lbl = r['base_group'] or r['base']
        if lbl not in groups:
            groups[lbl] = {'label': lbl, 'aspect': r['base_aspect'] or '', 'bases': []}
        if r['base'] not in groups[lbl]['bases']:
            groups[lbl]['bases'].append(r['base'])

    return list(groups.values())


# =============================================================================
#  LEADER DETAIL
# =============================================================================

@app.get("/api/leader/{leader}/stats")
def leader_stats(
    leader:     str,
    meta_id:    Optional[str] = Query(None),
    base_group: Optional[str] = Query(None, description="Pipe-separated base names to filter by"),
    base_label: Optional[str] = Query(None, description="Grid group label, e.g. 'Aggression Kashyyyk'"),
    format:      str            = Query("standard"),
    days:        Optional[int]  = Query(None),
    decay:       bool           = Query(True),
    event_level: Optional[str]  = Query(None),
    min_players: int           = Query(0, description="Only events with more than this many players (Leaders grid uses 32)"),
):
    """Hero stats for the leader page header. Supports base group filtering."""
    t  = _tnames(format)
    sc = stat_scope(meta_id, days, event_level, decay, min_players=min_players)
    w  = sc.w
    base_filter, base_params = _base_group_filter(_parse_base_group(base_group), base_label)

    row = db.fetchone(f"""
        SELECT
            s.leader,
            COUNT(*)::INT                                          AS total_decks,
            COUNT(*) FILTER (WHERE s.placement <= 8)::INT          AS top8_count,
            COUNT(*) FILTER (WHERE s.placement <= 16)::INT         AS top16_count,
            COUNT(*) FILTER (WHERE s.placement = 1)::INT           AS wins,
            SUM({w})                                               AS w_decks,
            COALESCE(SUM({w}) FILTER (WHERE s.placement <= 8), 0)  AS w_top8
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        WHERE s.leader = %s AND s.placement IS NOT NULL
          {sc.sql} {base_filter}
        GROUP BY s.leader
    """, [leader] + sc.params + base_params)

    if not row:
        raise HTTPException(404, f"Leader '{leader}' not found")

    meta = db.fetchone(f"""
        SELECT SUM({w}) AS all_decks,
               COALESCE(SUM({w}) FILTER (WHERE s.placement <= 8), 0) AS all_t8s
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        WHERE s.leader IS NOT NULL AND s.placement IS NOT NULL
          {sc.sql}
    """, sc.params)

    w_decks, w_top8 = row.pop("w_decks"), row.pop("w_top8")
    meta_t8_rate = (meta["all_t8s"] / meta["all_decks"]) if meta and meta["all_decks"] else 0
    t8_rate      = w_top8 / w_decks if w_decks else 0
    conversion   = round(t8_rate / meta_t8_rate, 3) if meta_t8_rate else None

    def _pct(frac: float) -> str:
        return (f"ROUND((SUM({w}) FILTER (WHERE s.placement <= "
                f"GREATEST(CEIL(e.player_count::numeric * {frac})::INT, 1))"
                f" / NULLIF(SUM({w}), 0) / {frac})::numeric, 3)")
    pct = db.fetchone(f"""
        SELECT {_pct(0.50)} AS t50_conv, {_pct(0.25)} AS t25_conv,
               {_pct(0.10)} AS t10_conv, {_pct(0.01)} AS t1_conv
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        WHERE s.leader = %s
          AND s.placement IS NOT NULL
          {sc.sql} {base_filter}
    """, [leader] + sc.params + base_params)

    return {
        **row,
        "t8_rate":    round(t8_rate, 4),
        "conversion": conversion,
        "t50_conv":   float(pct['t50_conv']) if pct and pct.get('t50_conv') is not None else None,
        "t25_conv":   float(pct['t25_conv']) if pct and pct.get('t25_conv') is not None else None,
        "t10_conv":   float(pct['t10_conv']) if pct and pct.get('t10_conv') is not None else None,
        "t1_conv":    float(pct['t1_conv'])  if pct and pct.get('t1_conv')  is not None else None,
    }




_leader_image_cache: dict = {}  # key: leader_name → row
_PRO_RATING, _PRO_GAP, _PRO_Z, _PRO_MIN_DECKS = 1650, 0.10, 1.645, 5   # "pro pick" card label

@app.get("/api/leader/{leader}/cards")
def leader_cards(
    leader:       str,
    base_group:   Optional[str]  = Query(None, description="Pipe-separated list of base names from a base group"),
    base_label:   Optional[str]  = Query(None, description="Grid group label, e.g. 'Aggression Kashyyyk'"),
    meta_id:      Optional[str]  = Query(None),
    is_sideboard: Optional[bool] = Query(None),
    min_decks:    int             = Query(1),
    top8_only:    bool            = Query(False),
    elo_bucket:   Optional[int]   = Query(None, description="Filter to decks where pilot ELO bucket equals this value"),
    bucket:       int             = Query(100,  description="ELO bucket size used when elo_bucket is set"),
    format:       str             = Query("standard"),
    days:         Optional[int]   = Query(None),
    decay:        bool            = Query(True),
    event_level:  Optional[str]   = Query(None),
    min_players: int           = Query(0, description="Only events with more than this many players (Leaders grid uses 32)"),
):
    """
    Card list for a leader with inclusion %, avg copies, T8 conversion.
    base_group is a comma-separated list of base names (all belonging to the same
    group — same aspect/ability/rarity) so they can be filtered together.
    top8_only restricts the deck universe to only decks that made top 8.
    """
    t  = _tnames(format)
    sc = stat_scope(meta_id, days, event_level, decay, min_players=min_players)
    w  = sc.w
    # Base group filter includes the world restriction (e.g. Aggression Kashyyyk
    # only counts decks playing the Kashyyyk world cards), matching the grid.
    base_filter, base_params = _base_group_filter(_parse_base_group(base_group), base_label)
    sb_filter   = "" if is_sideboard is None else ("AND dc.is_sideboard = true" if is_sideboard else "AND dc.is_sideboard = false")
    t8_filter   = "AND s.placement <= 8" if top8_only else ""
    elo_join    = ""
    elo_filter  = ""
    if elo_bucket is not None:
        elo_join   = """
                JOIN player_id_map pm ON pm.melee_player_id = s.melee_player_id AND pm.status != 'rejected'
                JOIN player_identities pi ON pi.id = pm.identity_id"""
        elo_filter = f"AND (FLOOR(pi.hri_rating / {int(bucket)}::float) * {int(bucket)})::INT = {int(elo_bucket)}"

    # Displayed counts (deck_count, t8_count, totals) are raw; rates are decay-weighted.
    rows = db.fetchall(f"""
        WITH leader_totals AS (
            SELECT
                COUNT(*)::INT                                          AS leader_total_decks,
                COUNT(*) FILTER (WHERE s.placement <= 8)::INT          AS leader_total_t8s,
                SUM({w})                                               AS w_total,
                COALESCE(SUM({w}) FILTER (WHERE s.placement <= 8), 0)  AS w_total_t8
            FROM {t['standings']} s
            JOIN {t['events']} e ON e.id = s.event_id
            JOIN (SELECT DISTINCT standing_id FROM {t['decklist_cards']}) dc_any
                ON dc_any.standing_id = s.id
            {elo_join}
            WHERE s.leader = %s
              AND s.placement IS NOT NULL
              {sc.sql} {base_filter} {t8_filter} {elo_filter}
        ),
        card_stats AS (
            SELECT
                dc.card_name,
                dc.is_sideboard,
                COUNT(DISTINCT s.id)::INT                                         AS deck_count,
                COUNT(DISTINCT s.id) FILTER (WHERE s.placement <= 8)::INT         AS t8_count,
                SUM({w})                                                          AS w_decks,
                SUM(dc.quantity * {w})                                            AS w_copies,
                COALESCE(SUM({w}) FILTER (WHERE s.placement <= 8), 0)             AS w_t8
            FROM {t['decklist_cards']} dc
            JOIN {t['standings']} s ON s.id = dc.standing_id
            JOIN {t['events']} e ON e.id = s.event_id
            {elo_join}
            WHERE s.leader = %s
              AND s.placement IS NOT NULL
              {sc.sql} {base_filter} {sb_filter} {t8_filter} {elo_filter}
            GROUP BY dc.card_name, dc.is_sideboard
            HAVING COUNT(DISTINCT s.id) >= %s
        )
        SELECT
            cs.card_name,
            cs.is_sideboard,
            cs.deck_count,
            ROUND((cs.w_copies / NULLIF(cs.w_decks, 0))::numeric, 2)                AS avg_copies,
            cs.t8_count,
            lt.leader_total_decks,
            lt.leader_total_t8s,
            ROUND((cs.w_decks / NULLIF(lt.w_total, 0))::numeric, 4)                 AS inclusion_rate,
            ROUND((cs.w_t8 / NULLIF(cs.w_decks, 0))::numeric, 4)                    AS card_t8_rate,
            ROUND((lt.w_total_t8 / NULLIF(lt.w_total, 0))::numeric, 4)              AS baseline_t8_rate,
            ROUND(((cs.w_t8 / NULLIF(cs.w_decks, 0))
                   / NULLIF(lt.w_total_t8 / NULLIF(lt.w_total, 0), 0))::numeric, 4) AS conversion,
            cs.w_decks,
            COALESCE(c.type, 'Unit') AS card_type,
            COALESCE(c.cost, 0)      AS cost,
            c.arena                  AS arena,
            c.aspects                AS aspects
        FROM card_stats cs
        CROSS JOIN leader_totals lt
        LEFT JOIN (
            SELECT DISTINCT ON (name, COALESCE(subtitle,''))
                name, subtitle, type, cost, arena, aspects
            FROM cards
            WHERE variant_type = 'Standard'
              AND is_leader = false
              AND is_base   = false
            ORDER BY name, COALESCE(subtitle,''), set_code DESC
        ) c ON c.name = SPLIT_PART(cs.card_name, ' | ', 1)
            AND (
                SPLIT_PART(cs.card_name, ' | ', 2) = ''
                OR c.subtitle = SPLIT_PART(cs.card_name, ' | ', 2)
            )
        WHERE c.type IS NOT NULL
        ORDER BY inclusion_rate DESC, deck_count DESC
    """, [leader] + sc.params + base_params + [leader] + sc.params + base_params + [min_decks])

    # Attach per-card match win rate (decay-weighted).
    # Group by is_sideboard so main-deck and sideboard tiles get separate MWR values.
    if rows:
        card_names = list({r['card_name'] for r in rows})
        mwr_rows = db.fetchall(f"""
            SELECT dc.card_name,
                   dc.is_sideboard,
                   SUM({w} * p.mw)::FLOAT / NULLIF(SUM({w} * p.mg), 0) AS mwr
            FROM {t['decklist_cards']} dc
            JOIN {t['standings']} s ON s.id = dc.standing_id
            JOIN {t['events']}    e ON e.id = s.event_id
            JOIN (
                SELECT p1_standing_id AS sid,
                       COUNT(*) FILTER (WHERE winner = 'p1'           ) AS mw,
                       COUNT(*) FILTER (WHERE winner IN ('p1', 'p2')) AS mg
                FROM {t['matches']} WHERE winner IN ('p1', 'p2')
                GROUP BY p1_standing_id
                UNION ALL
                SELECT p2_standing_id AS sid,
                       COUNT(*) FILTER (WHERE winner = 'p2'           ) AS mw,
                       COUNT(*) FILTER (WHERE winner IN ('p1', 'p2')) AS mg
                FROM {t['matches']} WHERE winner IN ('p1', 'p2')
                GROUP BY p2_standing_id
            ) p ON p.sid = s.id
            WHERE s.leader = %s
              AND s.placement IS NOT NULL
              AND dc.card_name = ANY(%s)
              {sc.sql} {base_filter}
            GROUP BY dc.card_name, dc.is_sideboard
        """, [leader, card_names] + sc.params + base_params)

        mwr_map = {
            (r['card_name'], r['is_sideboard']): round(r['mwr'], 4) if r.get('mwr') is not None else None
            for r in mwr_rows
        }
        for r in rows:
            r['card_mwr'] = mwr_map.get((r['card_name'], r.get('is_sideboard', False)))

    # In-color inclusion rate: deck_count / decks_that_have_all_card_aspects_available
    if rows:
        _cl    = _canonical_leader(leader)
        _lname = _cl.split(', ', 1)[0].strip()
        _lsub  = _cl.split(', ', 1)[1].strip() if ', ' in _cl else ''
        _la    = db.fetchone(
            "SELECT aspects FROM cards WHERE name=%s AND subtitle=%s AND is_leader=TRUE AND variant_type='Standard' LIMIT 1",
            [_lname, _lsub]
        )
        leader_asp = frozenset(_la['aspects'] or []) if _la else frozenset()

        _base_rows = db.fetchall(f"""
            SELECT base_asp, COUNT(*)::INT AS cnt, SUM(wt) AS w_cnt
            FROM (
                -- DISTINCT ON: reprinted bases would otherwise duplicate rows
                SELECT DISTINCT ON (s.id)
                       COALESCE(cb.aspects, '{{}}') AS base_asp, {w} AS wt
                FROM {t['standings']} s
                JOIN {t['events']} e ON e.id = s.event_id
                JOIN (SELECT DISTINCT standing_id FROM {t['decklist_cards']}) dc_any
                    ON dc_any.standing_id = s.id
                LEFT JOIN cards cb ON cb.name = s.base AND cb.is_base = TRUE AND cb.variant_type = 'Standard'
                {elo_join}
                WHERE s.leader = %s AND s.placement IS NOT NULL
                  {sc.sql} {base_filter} {t8_filter} {elo_filter}
                ORDER BY s.id
            ) d
            GROUP BY base_asp
        """, [leader] + sc.params + base_params)

        for row in rows:
            card_asp = frozenset(row.get('aspects') or [])
            fits = [br for br in _base_rows
                    if card_asp <= (leader_asp | frozenset(br['base_asp'] or []))]
            in_color   = sum(br['cnt'] for br in fits)
            w_in_color = sum(float(br['w_cnt'] or 0) for br in fits)
            row['in_color_total'] = in_color
            raw = float(row['w_decks']) / w_in_color if w_in_color else None
            row['in_color_rate']  = round(min(1.0, raw), 4) if raw is not None else None

    # Pro picks: cards _PRO_RATING+ (1650) HRI pilots run clearly more often than lower-rated
    # (rated) pilots of the same leader/base. Rates decay-weighted; flagged when
    # the gap is >= _PRO_GAP and a one-sided two-proportion z-test on the raw
    # deck counts clears _PRO_Z, with at least _PRO_MIN_DECKS high-rated decks running it.
    if rows and elo_bucket is None:
        pro = db.fetchall(f"""
            WITH rated AS (
                SELECT DISTINCT ON (s.id) s.id, {w} AS wt, pi.hri_rating >= %s AS hi
                FROM {t['standings']} s
                JOIN {t['events']} e ON e.id = s.event_id
                JOIN player_id_map pm ON pm.melee_player_id = s.melee_player_id AND pm.status != 'rejected'
                JOIN player_identities pi ON pi.id = pm.identity_id
                WHERE s.leader = %s AND s.placement IS NOT NULL AND pi.hri_rating IS NOT NULL
                  AND EXISTS (SELECT 1 FROM {t['decklist_cards']} x WHERE x.standing_id = s.id)
                  {sc.sql} {base_filter} {t8_filter}
                ORDER BY s.id, pi.hri_rating DESC
            ), tot AS (
                SELECT COUNT(*) FILTER (WHERE hi) AS n_hi, COUNT(*) FILTER (WHERE NOT hi) AS n_lo,
                       SUM(wt) FILTER (WHERE hi) AS w_hi, SUM(wt) FILTER (WHERE NOT hi) AS w_lo
                FROM rated
            )
            SELECT dc.card_name, dc.is_sideboard,
                   COUNT(*) FILTER (WHERE r.hi)::INT AS c_hi, COUNT(*) FILTER (WHERE NOT r.hi)::INT AS c_lo,
                   COALESCE(SUM(r.wt) FILTER (WHERE r.hi), 0) / NULLIF(MAX(tot.w_hi), 0)     AS rate_hi,
                   COALESCE(SUM(r.wt) FILTER (WHERE NOT r.hi), 0) / NULLIF(MAX(tot.w_lo), 0) AS rate_lo,
                   MAX(tot.n_hi)::INT AS n_hi, MAX(tot.n_lo)::INT AS n_lo
            FROM rated r
            JOIN (SELECT DISTINCT standing_id, card_name, is_sideboard FROM {t['decklist_cards']} WHERE quantity > 0) dc
              ON dc.standing_id = r.id
            CROSS JOIN tot
            GROUP BY dc.card_name, dc.is_sideboard
        """, [_PRO_RATING, leader] + sc.params + base_params)
        pmap = {(r['card_name'], r['is_sideboard']): r for r in pro}
        for row in rows:
            p = pmap.get((row['card_name'], row.get('is_sideboard', False)))
            if not p or not p['n_hi'] or not p['n_lo'] or p['rate_hi'] is None or p['rate_lo'] is None:
                continue
            hi, lo = float(p['rate_hi']), float(p['rate_lo'])
            n1, n2 = p['n_hi'], p['n_lo']
            pool = (p['c_hi'] + p['c_lo']) / (n1 + n2)
            se = (pool * (1 - pool) * (1 / n1 + 1 / n2)) ** 0.5
            z = (p['c_hi'] / n1 - p['c_lo'] / n2) / se if se else 0.0
            row['pro_rate'], row['rest_rate'] = round(hi, 4), round(lo, 4)
            row['pro_decks'], row['pro_total'] = p['c_hi'], n1
            row['pro_pick'] = (hi - lo >= _PRO_GAP and z >= _PRO_Z and p['c_hi'] >= _PRO_MIN_DECKS)

    for row in rows:
        row.pop('w_decks', None)
    return rows


# =============================================================================
#  CARD DETAIL  —  Powers the card modal
# =============================================================================

@app.get("/api/standing/{standing_id}/decklist")
def standing_decklist(standing_id: int, format: str = Query("standard")):
    """One player's stored decklist for the in-site deck viewer: who/where/how
    they finished, plus every card with type, cost, aspects and art."""
    t = _tnames(format)
    head = db.fetchone(f"""
        SELECT s.id, s.player_name, s.placement, s.leader, s.base, s.decklist_url,
               s.match_wins, s.match_losses, s.match_draws,
               e.id AS event_id, e.name AS event_name, e.date, e.player_count, e.melee_url
        FROM {t['standings']} s JOIN {t['events']} e ON e.id = s.event_id
        WHERE s.id = %s""", [standing_id])
    if not head:
        raise HTTPException(status_code=404, detail="Standing not found")
    head["date"] = head["date"].isoformat() if head["date"] else None
    cards = db.fetchall(f"""
        SELECT dc.card_name, dc.is_sideboard, SUM(dc.quantity)::INT AS count,
               c.type, c.cost, c.arena, c.aspects, c.front_image_url,
               COALESCE(c.is_leader, FALSE) AS is_leader, COALESCE(c.is_base, FALSE) AS is_base
        FROM {t['decklist_cards']} dc
        LEFT JOIN LATERAL (
            SELECT type, cost, arena, aspects, front_image_url, is_leader, is_base
            FROM cards
            WHERE name || CASE WHEN subtitle IS NOT NULL AND subtitle != '' THEN ' | ' || subtitle ELSE '' END = dc.card_name
            ORDER BY (variant_type = 'Standard') DESC, set_code DESC
            LIMIT 1
        ) c ON TRUE
        WHERE dc.standing_id = %s AND dc.quantity > 0
        GROUP BY dc.card_name, dc.is_sideboard, c.type, c.cost, c.arena, c.aspects,
                 c.front_image_url, c.is_leader, c.is_base
        ORDER BY dc.is_sideboard, c.cost NULLS LAST, dc.card_name
    """, [standing_id])
    return {**head, "cards": cards, "deck_json": _standing_deck_json(t, [standing_id]).get(standing_id)}


def _deckbuilder_id(set_code: str, cn: str) -> str:
    """swudb / Karabast card id ("SOR_010") from set code + collector number.
    Older sets (SOR/SHD/TWI) use 7-char numbers with 3-digit card numbers; the
    rest (incl. IC27/IBH alpha prefixes) use 8+ chars with 4 digits."""
    num_part = cn[-4:] if len(cn) >= 8 else cn[-3:]
    return f"{set_code}_{int(num_part):03d}"


def _standing_deck_json(t: dict, standing_ids: list[int]) -> dict[int, dict]:
    """swudb-format JSON (importable into deckbuilders / Karabast) for stored
    decklists, keyed by standing id. One query for all ids."""
    if not standing_ids:
        return {}
    rows = db.fetchall(f"""
        SELECT s.id AS sid, s.player_name, s.leader, s.base, e.name AS event_name,
               dc.card_name, dc.is_sideboard, SUM(dc.quantity)::INT AS count,
               c.set_code, c.collector_number,
               COALESCE(c.is_leader, FALSE) AS is_leader, COALESCE(c.is_base, FALSE) AS is_base
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        JOIN {t['decklist_cards']} dc ON dc.standing_id = s.id AND dc.quantity > 0
        LEFT JOIN LATERAL (
            SELECT set_code, collector_number, is_leader, is_base FROM cards
            WHERE name || CASE WHEN subtitle IS NOT NULL AND subtitle != '' THEN ' | ' || subtitle ELSE '' END = dc.card_name
              AND collector_number ~ '[0-9]'
            ORDER BY (variant_type = 'Standard') DESC,
                     CASE WHEN collector_number ~ '^[0-9]' THEN 0 ELSE 1 END,
                     collector_number DESC
            LIMIT 1
        ) c ON TRUE
        WHERE s.id = ANY(%s::int[])
        GROUP BY s.id, s.player_name, s.leader, s.base, e.name, dc.card_name, dc.is_sideboard,
                 c.set_code, c.collector_number, c.is_leader, c.is_base
        ORDER BY s.id, dc.is_sideboard, dc.card_name
    """, [list(standing_ids)])
    out: dict[int, dict] = {}
    for r in rows:
        d = out.setdefault(r["sid"], {
            "metadata": {"name": f"{r['leader'].split(',')[0]} - {r['base']} - {r['player_name']} @ {r['event_name']}",
                         "author": r["player_name"] or "swu.guru"},
            "leader": None, "base": None, "deck": [], "sideboard": []})
        if not r["set_code"]:
            continue
        try:
            cid = _deckbuilder_id(r["set_code"], r["collector_number"])
        except ValueError:
            continue
        if r["is_leader"] and not r["is_sideboard"] and not d["leader"]:
            d["leader"] = {"id": cid, "count": 1}
        elif r["is_base"] and not r["is_sideboard"] and not d["base"]:
            d["base"] = {"id": cid, "count": 1}
        else:
            d["sideboard" if r["is_sideboard"] else "deck"].append({"id": cid, "count": r["count"]})
    return out


_top_lists_cache: dict = {}

@app.get("/api/top-decklists")
def top_decklists(
    leader:      Optional[str] = Query(None),
    card:        Optional[str] = Query(None, description="Only lists running this card (main or sideboard)"),
    base_group:  Optional[str] = Query(None),
    base_label:  Optional[str] = Query(None),
    format:      str           = Query("standard"),
    meta_id:     Optional[str] = Query(None),
    days:        Optional[int] = Query(None),
    min_players: int           = Query(0),
    limit:       int           = Query(20, le=100),
):
    """Best finishes with a published decklist, for a leader (+ base group)
    and/or decks running a card. Ordered by placement, then event size, then
    most recent. `total` = all matching decklisted finishes in scope."""
    ck = (leader, card, base_group, base_label, format, meta_id, days, min_players, limit)
    ce = _top_lists_cache.get(ck)
    if ce and _time.time() < ce["ts"] + _LEADERS_TTL:
        return ce["data"]
    t  = _tnames(format)
    sc = stat_scope(meta_id, days, decay=False, min_players=min_players)
    where, params = "", []
    if leader:
        bf, bp = _base_group_filter(_parse_base_group(base_group), base_label)
        where += f" AND s.leader = %s {bf}"
        params += [leader, *bp]
    card_cols, card_params = "NULL::int AS main_copies, NULL::int AS sb_copies", []
    if card:
        card_cols = f"""
            (SELECT SUM(dc.quantity)::int FROM {t['decklist_cards']} dc
              WHERE dc.standing_id = s.id AND dc.card_name = %s AND NOT dc.is_sideboard) AS main_copies,
            (SELECT SUM(dc.quantity)::int FROM {t['decklist_cards']} dc
              WHERE dc.standing_id = s.id AND dc.card_name = %s AND dc.is_sideboard) AS sb_copies"""
        card_params = [card, card]
        where += (f" AND EXISTS (SELECT 1 FROM {t['decklist_cards']} dc WHERE dc.standing_id = s.id"
                  " AND dc.card_name = %s AND dc.quantity > 0)")
        params.append(card)
    if not where:
        raise HTTPException(status_code=400, detail="leader or card required")
    rows = db.fetchall(f"""
        SELECT s.id, s.player_name, s.placement, s.leader, s.base, s.decklist_url,
               s.match_wins, s.match_losses, s.match_draws,
               e.id AS event_id, e.name AS event_name, e.date, e.player_count,
               {card_cols},
               COUNT(*) OVER () AS total
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        WHERE s.has_decklist AND s.decklist_url IS NOT NULL AND s.placement IS NOT NULL
          {where}
          {sc.sql}
        ORDER BY s.placement, e.player_count DESC NULLS LAST, e.date DESC
        LIMIT %s
    """, [*card_params, *params, *sc.params, limit])
    total = rows[0]["total"] if rows else 0
    for r in rows:
        r.pop("total", None)
        r["date"] = r["date"].isoformat() if r["date"] else None
    data = {"total": total, "decks": rows}
    _top_lists_cache[ck] = {"ts": _time.time(), "data": data}
    return data


@app.get("/api/card/{card_name}/by-leader")
def card_by_leader(
    card_name: str,
    format:    str           = Query("standard"),
    meta_id:   Optional[str] = Query(None),
    days:      Optional[int] = Query(None),
    decay:     bool          = Query(True),
    min_players: int           = Query(0, description="Only events with more than this many players (Leaders grid uses 32)"),
):
    """
    For a single card: performance broken down by each leader + base group.
    Used for the 'Conversion by Legend' section in the card modal.
    Baselines count only decks with decklists (the card can only be observed
    in those). Counts are raw; rates are decay-weighted.
    """
    t  = _tnames(format)
    sc = stat_scope(meta_id, days, decay=decay, min_players=min_players)
    w  = sc.w
    _gk = _bk('s.world', 's.base')
    _gl = _bg('s.world', 's.base')

    rows = db.fetchall(f"""
        WITH leader_totals AS (
            SELECT
                s.leader,
                {_gk} AS base_key,
                COUNT(*)::INT                                          AS leader_total_decks,
                COUNT(*) FILTER (WHERE s.placement <= 8)::INT          AS leader_total_t8s,
                SUM({w})                                               AS w_total,
                COALESCE(SUM({w}) FILTER (WHERE s.placement <= 8), 0)  AS w_total_t8
            FROM {t['standings']} s
            JOIN {t['events']} e ON e.id = s.event_id
            LEFT JOIN base_reference br ON br.name = s.base
            WHERE s.leader IS NOT NULL AND s.base IS NOT NULL
              AND s.placement IS NOT NULL AND e.player_count IS NOT NULL
              AND s.has_decklist
              {sc.sql}
            GROUP BY s.leader, {_gk}
        ),
        card_leader AS (
            SELECT
                s.leader,
                {_gk} AS base_key,
                MIN({_gl}) AS base_group,
                COUNT(DISTINCT s.id)::INT                                  AS deck_count,
                COUNT(DISTINCT s.id) FILTER (WHERE s.placement <= 8)::INT  AS t8_count,
                SUM({w})                                                   AS w_decks,
                COALESCE(SUM({w}) FILTER (WHERE s.placement <= 8), 0)      AS w_t8
            FROM (SELECT DISTINCT standing_id FROM {t['decklist_cards']} WHERE card_name = %s) dc
            JOIN {t['standings']} s ON s.id = dc.standing_id
            JOIN {t['events']} e ON e.id = s.event_id
            LEFT JOIN base_reference br ON br.name = s.base
            WHERE s.leader IS NOT NULL AND s.base IS NOT NULL
              AND s.placement IS NOT NULL AND e.player_count IS NOT NULL
              {sc.sql}
            GROUP BY s.leader, {_gk}
        )
        SELECT
            cl.leader,
            cl.base_group,
            cl.deck_count,
            cl.t8_count,
            lt.leader_total_decks,
            lt.leader_total_t8s,
            ROUND((cl.w_decks / NULLIF(lt.w_total, 0))::numeric, 4)               AS inclusion_rate,
            ROUND((cl.w_t8 / NULLIF(cl.w_decks, 0))::numeric, 4)                  AS card_t8_rate,
            ROUND((lt.w_total_t8 / NULLIF(lt.w_total, 0))::numeric, 4)            AS baseline_t8_rate,
            ROUND(((cl.w_t8 / NULLIF(cl.w_decks, 0))
                   / NULLIF(lt.w_total_t8 / NULLIF(lt.w_total, 0), 0))::numeric, 4) AS conversion
        FROM card_leader cl
        JOIN leader_totals lt ON lt.leader = cl.leader AND lt.base_key = cl.base_key
        WHERE cl.deck_count >= 3
          AND cl.leader != ''
          AND EXISTS (
              SELECT 1 FROM cards c
              WHERE c.is_leader = true AND cl.leader ILIKE c.name || '%%'
          )
        ORDER BY cl.deck_count DESC
    """, sc.params + [card_name] + sc.params)

    return rows


@app.get("/api/card/{card_name}/copy-matrix")
def card_copy_matrix(
    card_name: str,
    format:    str           = Query("standard"),
    meta_id:   Optional[str] = Query(None),
    days:      Optional[int] = Query(None),
    decay:     bool          = Query(True),
    top_pct:   Optional[float] = Query(None, gt=0, le=1, description="Top-cut = top X of each event's field (e.g. 0.25); default top 8"),
    min_best:  int           = Query(5, ge=1, description="Min decks for a cell to be named best config"),
    min_players: int           = Query(0, description="Only events with more than this many players (Leaders grid uses 32)"),
):
    """
    For a single card: the MD-copies × SB-copies conversion matrix,
    broken down per leader + base group. Baselines and the 0/0 control cell
    count only decks with decklists. Counts raw; conversion decay-weighted.
    "Top cut" is top 8 by default, or the top `top_pct` of each event's field.
    """
    t  = _tnames(format)
    sc = stat_scope(meta_id, days, decay=decay, min_players=min_players)
    w  = sc.w
    _gk  = _bk('s.world', 's.base')
    _gl  = _bg('s.world', 's.base')
    # Top-cut predicate (inlined: top_pct is a validated float)
    _cut = (f"s.placement <= GREATEST(1, CEIL(e.player_count * {float(top_pct)!r}))"
            if top_pct else "s.placement <= 8")

    rows = db.fetchall(f"""
        WITH leader_baselines AS (
            SELECT
                s.leader,
                {_gk} AS base_key,
                COUNT(*)::INT                                          AS total_decks,
                COUNT(*) FILTER (WHERE {_cut})::INT                   AS total_t8s,
                SUM({w})                                               AS w_total,
                COALESCE(SUM({w}) FILTER (WHERE {_cut}), 0)           AS w_total_t8
            FROM {t['standings']} s
            JOIN {t['events']} e ON e.id = s.event_id
            LEFT JOIN base_reference br ON br.name = s.base
            WHERE s.leader IS NOT NULL AND s.base IS NOT NULL
              AND s.placement IS NOT NULL AND e.player_count IS NOT NULL
              AND s.has_decklist
              {sc.sql}
            GROUP BY s.leader, {_gk}
        ),
        deck_config AS (
            SELECT
                s.leader,
                {_gk} AS base_key,
                {_gl} AS base_group,
                ({_cut}) AS is_cut,
                {w} AS wt,
                COALESCE(md.quantity, 0) AS md_copies,
                COALESCE(sb.quantity, 0) AS sb_copies
            FROM {t['standings']} s
            JOIN {t['events']} e ON e.id = s.event_id
            LEFT JOIN base_reference br ON br.name = s.base
            LEFT JOIN {t['decklist_cards']} md ON md.standing_id = s.id AND md.is_sideboard = false AND md.card_name = %s
            LEFT JOIN {t['decklist_cards']} sb ON sb.standing_id = s.id AND sb.is_sideboard = true AND sb.card_name = %s
            WHERE s.leader IS NOT NULL AND s.base IS NOT NULL
              AND s.placement IS NOT NULL AND e.player_count IS NOT NULL
              AND (md.card_name IS NOT NULL OR sb.card_name IS NOT NULL)
              {sc.sql}
        )
        SELECT
            dc.leader,
            MIN(dc.base_group) AS base_group,
            dc.md_copies,
            dc.sb_copies,
            COUNT(*)::INT                                          AS deck_count,
            COUNT(*) FILTER (WHERE dc.is_cut)::INT                AS t8_count,
            SUM(dc.wt)                                             AS w_decks,
            COALESCE(SUM(dc.wt) FILTER (WHERE dc.is_cut), 0)      AS w_t8,
            lb.total_decks,
            lb.total_t8s,
            lb.w_total,
            lb.w_total_t8
        FROM deck_config dc
        JOIN leader_baselines lb ON lb.leader = dc.leader AND lb.base_key = dc.base_key
        WHERE dc.leader != ''
          AND EXISTS (
              SELECT 1 FROM cards c
              WHERE c.is_leader = true AND dc.leader ILIKE c.name || '%%'
          )
        GROUP BY dc.leader, dc.base_key, dc.md_copies, dc.sb_copies,
                 lb.total_decks, lb.total_t8s, lb.w_total, lb.w_total_t8
        ORDER BY dc.leader, MIN(dc.base_group), dc.md_copies, dc.sb_copies
    """, sc.params + [card_name, card_name] + sc.params)

    def _conv(w_t8: float, w_d: float, base_rate: float):
        if not w_d or not base_rate:
            return None
        return round((w_t8 / w_d) / base_rate, 4)

    # Pivot into { "leader|||base_group": { "md_X_sb_Y": { deck_count, conversion, ... } } }
    by_leader: dict = {}
    best_config: dict = {}
    combo_totals: dict = {}

    for r in rows:
        combo = f"{r['leader']}|||{r['base_group'] or ''}"
        if combo not in by_leader:
            by_leader[combo] = {}
        base_rate = (r["w_total_t8"] / r["w_total"]) if r["w_total"] else 0
        cell_key = f"{r['md_copies']}m_{r['sb_copies']}s"
        by_leader[combo][cell_key] = {
            "md_copies":  r["md_copies"],
            "sb_copies":  r["sb_copies"],
            "deck_count": r["deck_count"],
            "t8_count":   r["t8_count"],
            "conversion": _conv(r["w_t8"], r["w_decks"], base_rate),
            "_w_decks":   r["w_decks"],
            "_w_t8":      r["w_t8"],
        }
        combo_totals[combo] = {"total_decks": r["total_decks"], "total_t8s": r["total_t8s"],
                               "w_total": r["w_total"], "w_total_t8": r["w_total_t8"]}

    # Compute 0/0 control cell — decklist decks that don't play the card at all
    for combo, cells in by_leader.items():
        tot = combo_totals.get(combo, {})
        no_card_d    = (tot.get("total_decks") or 0) - sum(c["deck_count"] for c in cells.values())
        no_card_t8   = (tot.get("total_t8s")   or 0) - sum(c["t8_count"]   for c in cells.values())
        no_card_wd   = (tot.get("w_total")     or 0) - sum(c["_w_decks"]   for c in cells.values())
        no_card_wt8  = (tot.get("w_total_t8")  or 0) - sum(c["_w_t8"]      for c in cells.values())
        base_rate    = (tot["w_total_t8"] / tot["w_total"]) if tot.get("w_total") else 0
        if no_card_d > 0:
            cells["0m_0s"] = {
                "md_copies":  0,
                "sb_copies":  0,
                "deck_count": no_card_d,
                "t8_count":   no_card_t8,
                "conversion": _conv(max(no_card_wt8, 0.0), no_card_wd, base_rate) if no_card_wd > 1e-9 else None,
            }
        for c in cells.values():
            c.pop("_w_decks", None)
            c.pop("_w_t8", None)

    # Best config: highest conversion across ALL cells (including 0/0),
    # among cells with enough decks to mean something.
    for combo, cells in by_leader.items():
        for cell in cells.values():
            if cell["deck_count"] < min_best or cell["conversion"] is None:
                continue
            cur_best = best_config.get(combo)
            if cur_best is None or (cell["conversion"] or 0) > (cur_best["conversion"] or 0):
                best_config[combo] = {
                    "md_copies":  cell["md_copies"],
                    "sb_copies":  cell["sb_copies"],
                    "conversion": cell["conversion"],
                    "deck_count": cell["deck_count"],
                }

    return {
        "card_name":   card_name,
        "by_leader":   by_leader,
        "best_config": best_config,
        "top_pct":     top_pct,
        "min_best":    min_best,
    }


# =============================================================================
#  EVENTS
# =============================================================================


@app.get("/api/events")
def events(
    set_code: Optional[str] = Query(None),
    limit:    int            = Query(100),
    offset:   int            = Query(0),
    format:   str            = Query("standard"),
):
    t = _tnames(format)
    params: list = []
    where = ""
    if set_code:
        where = "WHERE set_code = %s"
        params.append(set_code)

    rows = db.fetchall(f"""
        SELECT id, melee_id, name, date, venue, city, country,
               player_count, set_code, melee_url, scraped_at
        FROM {t['events']}
        {where}
        ORDER BY date DESC NULLS LAST
        LIMIT %s OFFSET %s
    """, params + [limit, offset])

    total = db.fetchone(f"SELECT COUNT(*) AS n FROM {t['events']} {where}", params or None)
    return {"events": rows, "total": total["n"] if total else 0}


# =============================================================================
#  CARDS  (served from local DB, seeded by scraper/swuapi.py)
# =============================================================================

@app.get("/api/cards")
def cards_list(
    name:     Optional[str] = Query(None),
    set_code: Optional[str] = Query(None),
    type:     Optional[str] = Query(None),
    is_leader: Optional[bool] = Query(None),
    is_base:   Optional[bool] = Query(None),
    limit:    int            = Query(200),
    offset:   int            = Query(0),
):
    filters = ["variant_type = 'Standard'"]
    params: list = []

    if name:
        filters.append("(name ILIKE %s OR subtitle ILIKE %s)")
        params += [f"%{name}%", f"%{name}%"]
    if set_code:
        filters.append("set_code = %s")
        params.append(set_code)
    if type:
        filters.append("type = %s")
        params.append(type)
    if is_leader is not None:
        filters.append("is_leader = %s")
        params.append(is_leader)
    if is_base is not None:
        filters.append("is_base = %s")
        params.append(is_base)

    where = "WHERE " + " AND ".join(filters)
    rows  = db.fetchall(
        f"SELECT * FROM cards {where} ORDER BY set_code, collector_number LIMIT %s OFFSET %s",
        params + [limit, offset]
    )
    return rows


@app.get("/api/cards/stats")
def cards_stats(
    format:    str           = Query("standard"),
    meta_id:   Optional[str] = Query(None),
    days:      Optional[int] = Query(None),
    min_decks: int           = Query(1),
    decay:     bool          = Query(True),
    min_players: int           = Query(0, description="Only events with more than this many players (Leaders grid uses 32)"),
):
    """
    All non-leader non-base cards with meta-wide conversion stats:
    deck_count, t8_count, inclusion_rate, conversion vs. meta baseline.
    Baseline counts only decks with decklists. Counts raw; rates decay-weighted.
    Aspects, traits, keywords are returned for client-side filtering.
    """
    t  = _tnames(format)
    sc = stat_scope(meta_id, days, decay=decay, min_players=min_players)
    w  = sc.w

    rows = db.fetchall(f"""
        WITH totals AS (
            SELECT
                COUNT(*)::INT                                          AS total_decks,
                COUNT(*) FILTER (WHERE s.placement <= 8)::INT          AS total_t8s,
                SUM({w})                                               AS w_total,
                COALESCE(SUM({w}) FILTER (WHERE s.placement <= 8), 0)  AS w_total_t8
            FROM {t['standings']} s
            JOIN {t['events']} e ON e.id = s.event_id
            WHERE s.placement IS NOT NULL
              AND s.leader IS NOT NULL
              AND s.has_decklist
              {sc.sql}
        ),
        card_stats AS (
            SELECT
                dc.card_name,
                COUNT(DISTINCT s.id)::INT                                  AS deck_count,
                COUNT(DISTINCT s.id) FILTER (WHERE s.placement <= 8)::INT  AS t8_count,
                SUM({w})                                                   AS w_decks,
                SUM(dc.quantity * {w})                                     AS w_copies,
                COALESCE(SUM({w}) FILTER (WHERE s.placement <= 8), 0)      AS w_t8
            FROM {t['decklist_cards']} dc
            JOIN {t['standings']} s ON s.id = dc.standing_id
            JOIN {t['events']} e ON e.id = s.event_id
            WHERE s.placement IS NOT NULL
              AND s.leader IS NOT NULL
              AND dc.is_sideboard = false
              {sc.sql}
            GROUP BY dc.card_name
            HAVING COUNT(DISTINCT s.id) >= %s
        )
        SELECT
            cs.card_name,
            cs.deck_count,
            ROUND((cs.w_copies / NULLIF(cs.w_decks, 0))::numeric, 2)                 AS avg_copies,
            cs.t8_count,
            tot.total_decks,
            tot.total_t8s,
            ROUND((cs.w_decks / NULLIF(tot.w_total, 0))::numeric, 4)                 AS inclusion_rate,
            ROUND((cs.w_t8 / NULLIF(cs.w_decks, 0))::numeric, 4)                     AS card_t8_rate,
            ROUND((tot.w_total_t8 / NULLIF(tot.w_total, 0))::numeric, 4)             AS baseline_t8_rate,
            ROUND(((cs.w_t8 / NULLIF(cs.w_decks, 0))
                   / NULLIF(tot.w_total_t8 / NULLIF(tot.w_total, 0), 0))::numeric, 4) AS conversion,
            cs.w_decks,
            c.type AS card_type,
            COALESCE(c.cost, 0) AS cost,
            c.arena,
            c.aspects,
            c.traits,
            c.keywords,
            c.front_image_url,
            c.rarity
        FROM card_stats cs
        CROSS JOIN totals tot
        JOIN (
            SELECT DISTINCT ON (name, COALESCE(subtitle,''))
                name, subtitle, type, cost, arena, aspects, traits, keywords,
                front_image_url, rarity
            FROM cards
            WHERE variant_type = 'Standard'
              AND is_leader = false
              AND is_base   = false
            ORDER BY name, COALESCE(subtitle,''), set_code DESC
        ) c ON c.name = SPLIT_PART(cs.card_name, ' | ', 1)
            AND (
                SPLIT_PART(cs.card_name, ' | ', 2) = ''
                OR c.subtitle = SPLIT_PART(cs.card_name, ' | ', 2)
            )
        WHERE c.type IS NOT NULL
        ORDER BY cs.deck_count DESC, cs.t8_count DESC
    """, sc.params + sc.params + [min_decks])

    if rows:
        in_color_rows = db.fetchall(f"""
            WITH deck_aspects AS (
                -- DISTINCT ON: reprinted leaders/bases would otherwise duplicate rows
                SELECT DISTINCT ON (s.id)
                    s.id,
                    {w} AS wt,
                    ARRAY(SELECT DISTINCT unnest(
                        COALESCE(cl.aspects,'{{}}') || COALESCE(cb.aspects,'{{}}')
                    )) AS avail
                FROM {t['standings']} s
                JOIN {t['events']} e ON e.id = s.event_id
                LEFT JOIN cards cl ON cl.name = SPLIT_PART(s.leader, ', ', 1)
                                   AND cl.subtitle = REGEXP_REPLACE(
                                       SUBSTRING(s.leader FROM LENGTH(SPLIT_PART(s.leader, ', ', 1)) + 3),
                                       {_DECK_VARIANT_RE}, '')
                                   AND cl.is_leader = TRUE AND cl.variant_type = 'Standard'
                LEFT JOIN cards cb ON cb.name = s.base AND cb.is_base = TRUE AND cb.variant_type = 'Standard'
                WHERE s.placement IS NOT NULL AND s.leader IS NOT NULL
                  AND s.has_decklist
                  {sc.sql}
                ORDER BY s.id
            )
            SELECT avail, COUNT(DISTINCT id)::INT AS cnt, SUM(wt) AS w_cnt
            FROM deck_aspects
            GROUP BY avail
        """, sc.params)

        for row in rows:
            card_asp = frozenset(row.get('aspects') or [])
            fits = [ic for ic in in_color_rows if card_asp <= frozenset(ic['avail'] or [])]
            in_color   = sum(ic['cnt'] for ic in fits)
            w_in_color = sum(float(ic['w_cnt'] or 0) for ic in fits)
            row['in_color_total'] = in_color
            raw = float(row['w_decks']) / w_in_color if w_in_color else None
            row['in_color_rate'] = round(min(1.0, raw), 4) if raw is not None else None

    for row in rows:
        row.pop('w_decks', None)
    return rows


@app.get("/api/cards/by-name/{name:path}")
def card_by_name(name: str, subtitle: Optional[str] = Query(None), response: Response = None):
    """
    Fuzzy lookup by card name — used to resolve decklist card names
    to their swuapi card record (for image URLs, aspects, etc.).
    Cached for 24h — card data is stable within a meta.
    """
    if response:
        response.headers["Cache-Control"] = "public, max-age=86400"
    # If subtitle provided, try exact name + subtitle first (pinpoints the right printing)
    if subtitle:
        row = db.fetchone(
            """SELECT * FROM cards
               WHERE name ILIKE %s AND subtitle ILIKE %s
                 AND variant_type = 'Standard' LIMIT 1""",
            (name, subtitle)
        )
        if row:
            return row

    # Exact name match — prefer newest set if multiple printings
    row = db.fetchone(
        """SELECT * FROM cards WHERE name ILIKE %s AND variant_type = 'Standard'
           ORDER BY COALESCE(
               (SELECT released_at FROM sets WHERE code = cards.set_code),
               '2000-01-01'::date
           ) DESC LIMIT 1""",
        (name,)
    )
    if row:
        return row

    # Partial match fallback
    row = db.fetchone(
        """SELECT * FROM cards WHERE name ILIKE %s AND variant_type = 'Standard'
           ORDER BY COALESCE(
               (SELECT released_at FROM sets WHERE code = cards.set_code),
               '2000-01-01'::date
           ) DESC LIMIT 1""",
        (f"%%{name}%%",)
    )
    if response:
        response.headers["Cache-Control"] = "public, max-age=3600"
    return row or {}


@app.get("/api/cards/leader-image/{leader_name:path}")
def leader_image(leader_name: str, response: Response):
    """
    Quick endpoint the frontend uses to get a leader's image URL.
    Cache is pre-warmed at startup so this should always be a memory hit.
    """
    response.headers["Cache-Control"] = "no-store"
    if leader_name in _leader_image_cache:
        return _leader_image_cache[leader_name]
    canonical = _canonical_leader(leader_name)
    if canonical in _leader_image_cache:
        return _leader_image_cache[canonical]

    parts    = canonical.split(",", 1)
    name     = parts[0].strip()
    subtitle = parts[1].strip() if len(parts) > 1 else None

    row = None
    if subtitle:
        row = db.fetchone(
            """SELECT uuid, name, subtitle, front_image_url, back_image_url,
                      aspects, collector_number, set_code
               FROM cards
               WHERE is_leader = true AND variant_type = 'Standard'
                 AND name ILIKE %s AND subtitle ILIKE %s
               LIMIT 1""",
            (name, subtitle)
        )
    if not row:
        row = db.fetchone(
            """SELECT uuid, name, subtitle, front_image_url, back_image_url,
                      aspects, collector_number, set_code
               FROM cards
               WHERE is_leader = true AND variant_type = 'Standard'
                 AND name ILIKE %s
               ORDER BY COALESCE(
                   (SELECT released_at FROM sets WHERE code = cards.set_code),
                   '2000-01-01'::date
               ) DESC LIMIT 1""",
            (name,)
        )

    result = row or {}
    if result:
        _leader_image_cache[leader_name] = result
    return result



@app.on_event("startup")
def warm_leader_image_cache():
    """Pre-load all leader images at startup so requests never hit the DB cold."""
    try:
        rows = db.fetchall(
            """SELECT DISTINCT ON (name, subtitle)
                      cards.name, cards.subtitle, cards.uuid,
                      cards.front_image_url, cards.back_image_url,
                      cards.aspects, cards.collector_number, cards.set_code
               FROM cards
               LEFT JOIN sets ON sets.code = cards.set_code
               WHERE cards.is_leader = true AND cards.variant_type = 'Standard'
               ORDER BY cards.name, cards.subtitle,
                        COALESCE(sets.released_at, '2099-01-01'::date) DESC"""
        )
        for r in rows:
            key = r['name'] + (', ' + r['subtitle'] if r.get('subtitle') else '')
            _leader_image_cache[key] = r
        print(f"[startup] Leader image cache warmed: {len(_leader_image_cache)} entries")
    except Exception as e:
        print(f"[startup] Leader image cache warm failed: {e}")


# =============================================================================
#  METAS  (served from local DB, seeded by scraper/swuapi.py)
# =============================================================================

@app.get("/api/metas/dropdown")
def metas_dropdown(format: str = Query("premiere")):
    """Formatted for the frontend set/meta filter dropdowns."""
    rows = db.fetchall(
        "SELECT id, name, (start_date <= CURRENT_DATE AND (end_date IS NULL OR end_date > CURRENT_DATE)) AS is_current FROM metas WHERE format = %s ORDER BY start_date DESC NULLS LAST",
        (format,)
    )
    return {"options": rows}




# =============================================================================
#  HEAD-TO-HEAD MATCHUPS
# =============================================================================

def _matchup_perspective_sql(t: dict, opp_filter: str = "") -> str:
    """Every decided match seen from {leader}'s side (bind %s = leader twice).
    Columns: event_id, own_sid, opp_sid, opponent, opponent_base, own_base, won, lost.
    Mirrors on the same base are excluded."""
    return f"""
        SELECT m.event_id, m.p1_standing_id AS own_sid, m.p2_standing_id AS opp_sid,
               m.p2_leader AS opponent, m.p2_base AS opponent_base, m.p1_base AS own_base,
               (m.winner = 'p1') AS won, (m.winner = 'p2') AS lost
        FROM {t['matches']} m
        WHERE m.p1_leader = %s AND m.p2_leader IS NOT NULL AND m.p2_base IS NOT NULL
          AND NOT (m.p1_leader = m.p2_leader AND m.p1_base = m.p2_base)
          AND m.winner IN ('p1', 'p2') {opp_filter.replace('$OPP', 'm.p2_leader')}
        UNION ALL
        SELECT m.event_id, m.p2_standing_id, m.p1_standing_id,
               m.p1_leader, m.p1_base, m.p2_base,
               (m.winner = 'p2'), (m.winner = 'p1')
        FROM {t['matches']} m
        WHERE m.p2_leader = %s AND m.p1_leader IS NOT NULL AND m.p1_base IS NOT NULL
          AND NOT (m.p1_leader = m.p2_leader AND m.p1_base = m.p2_base)
          AND m.winner IN ('p1', 'p2') {opp_filter.replace('$OPP', 'm.p1_leader')}
    """


_MU_PRIOR = 10   # pseudo-matches for matchup / matchup-card shrinkage


@app.get("/api/leader/{leader}/matchups")
def leader_matchups(
    leader:     str,
    meta_id:    Optional[str] = Query(None),
    base_group: Optional[str] = Query(None),
    base_label: Optional[str] = Query(None),
    min_matches: int            = Query(1),
    top8_only:   bool           = Query(False),
    format:      str            = Query("standard"),
    days:        Optional[int]  = Query(None),
    decay:       bool           = Query(True),
    min_players: int           = Query(0, description="Only events with more than this many players (Leaders grid uses 32)"),
):
    """
    Win/loss record for a leader against each opponent leader + base group
    (world-aware, same buckets as the leader grid).
    base_group/base_label filter to matches where THIS leader was in that group.
    top8_only restricts to matches where at least one player made top 8.
    Counts are raw; win_rate is decay-weighted.
    """
    t  = _tnames(format)
    sc = stat_scope(meta_id, days, decay=decay, min_players=min_players)
    w  = sc.w
    base_filter, base_params = _base_group_filter(_parse_base_group(base_group), base_label)
    top8_where = "AND (s.placement <= 8 OR so.placement <= 8)" if top8_only else ""

    rows = db.fetchall(f"""
        SELECT p.opponent, p.opponent_base,
               {_bg('so.world', 'p.opponent_base')} AS base_group,
               {_bk('so.world', 'p.opponent_base')} AS base_key,
               {_bk('s.world', 'p.own_base').replace('br.', 'bro.')} AS own_key,
               COUNT(*)::INT                         AS matches,
               COUNT(*) FILTER (WHERE p.won)::INT    AS wins,
               COUNT(*) FILTER (WHERE p.lost)::INT   AS losses,
               COALESCE(SUM({w}) FILTER (WHERE p.won),  0) AS w_wins,
               COALESCE(SUM({w}) FILTER (WHERE p.lost), 0) AS w_losses
        FROM ({_matchup_perspective_sql(t)}) p
        JOIN {t['events']} e ON e.id = p.event_id
        LEFT JOIN {t['standings']} s  ON s.id  = p.own_sid
        LEFT JOIN {t['standings']} so ON so.id = p.opp_sid
        LEFT JOIN base_reference br  ON br.name  = p.opponent_base
        LEFT JOIN base_reference bro ON bro.name = p.own_base
        WHERE 1=1 {sc.sql} {base_filter} {top8_where}
        GROUP BY p.opponent, p.opponent_base, br.label, br.group_key, br.aspect, so.world,
                 p.own_base, bro.label, bro.group_key, bro.aspect, s.world
    """, [leader, leader] + sc.params + base_params)

    if not rows:
        return []

    groups: dict = {}
    for r in rows:
        grp_key = r['base_key']   or r['opponent_base'] or ''
        grp_lbl = r['base_group'] or r['opponent_base'] or ''
        own_key = r['own_key'] or ''
        # Same leader + same base group is a true mirror: always 50%, so skip it
        # (as the matrix does). Mirrors on a different base group stay.
        if r['opponent'] == leader and own_key == grp_key:
            continue
        combo   = f"{r['opponent']}|||{grp_key}"
        if combo not in groups:
            groups[combo] = {
                'opponent':            r['opponent'],
                'opponent_base_group': grp_lbl,
                'opponent_base_key':   grp_key,
                'bases':               [],
                'matches':             0,
                'wins':                0,
                'losses':              0,
                '_w_wins':             0.0,
                '_w_losses':           0.0,
            }
        g = groups[combo]
        if r['opponent_base'] not in g['bases']:
            g['bases'].append(r['opponent_base'])
        g['matches']   += r['matches']
        g['wins']      += r['wins']
        g['losses']    += r['losses']
        g['_w_wins']   += r['w_wins']
        g['_w_losses'] += r['w_losses']

    result = []
    for g in groups.values():
        if g['wins'] + g['losses'] >= min_matches:
            w_tot = g['_w_wins'] + g['_w_losses']
            result.append({
                **{k: v for k, v in g.items() if not k.startswith('_')},
                'win_rate': round(g['_w_wins'] / w_tot, 4) if w_tot > 0 else None,
                # Shrunk toward 50% like Field EV, so tiny samples can't top a sort.
                'adj_win_rate': round((g['_w_wins'] + _MU_PRIOR / 2) / (w_tot + _MU_PRIOR), 4),
            })

    result.sort(key=lambda x: (-x['matches'], -(x['win_rate'] or 0)))
    return result


@app.get("/api/leader/{leader}/matchup-cards")
def leader_matchup_cards(
    leader:         str,
    opponent:       str,
    opponent_bases: str            = Query("", description="Pipe-separated opponent base names"),
    opponent_base_label: Optional[str] = Query(None, description="Opponent's grid group label"),
    base_group:     Optional[str]  = Query(None, description="Pipe-separated base names for this leader"),
    base_label:     Optional[str]  = Query(None),
    meta_id:        Optional[str]  = Query(None),
    min_matches:    int             = Query(1),
    top8_only:      bool            = Query(False),
    format:         str             = Query("standard"),
    days:           Optional[int]   = Query(None),
    decay:          bool            = Query(True),
    min_players: int           = Query(0, description="Only events with more than this many players (Leaders grid uses 32)"),
):
    """
    Cards that over/underperform for {leader} vs {opponent}+base group.
    Pool = matchup games where our deck has a decklist. delta = win rate with the
    card minus the pool baseline; lift = with minus without (as Deck Check).
    adj_lift shrinks both sides toward the baseline by _MU_PRIOR decay-weighted
    pseudo-matches each, so a 1–2 match card can't look like a 60pp swing.
    Sorted by adj_lift DESC.
    Counts raw; win rates decay-weighted.
    """
    t  = _tnames(format)
    sc = stat_scope(meta_id, days, decay=decay, min_players=min_players)
    w  = sc.w
    own_filter, own_params = _base_group_filter(_parse_base_group(base_group), base_label)
    opp_filter, opp_params = _base_group_filter(_parse_base_group(opponent_bases),
                                                opponent_base_label, alias="so")
    top8_where = "AND (s.placement <= 8 OR so.placement <= 8)" if top8_only else ""

    rows = db.fetchall(f"""
        WITH matchup_games AS (
            SELECT p.own_sid AS standing_id, p.won, {w} AS wt
            FROM ({_matchup_perspective_sql(t, "AND $OPP = %s")}) p
            JOIN {t['events']} e ON e.id = p.event_id
            LEFT JOIN {t['standings']} s  ON s.id  = p.own_sid
            LEFT JOIN {t['standings']} so ON so.id = p.opp_sid
            WHERE 1=1 {sc.sql} {own_filter} {opp_filter} {top8_where}
        ),
        totals AS (
            SELECT COUNT(*)::INT                           AS total_matches,
                   COUNT(*) FILTER (WHERE won)::INT        AS total_wins,
                   SUM(wt)                                 AS w_total,
                   COALESCE(SUM(wt) FILTER (WHERE won), 0) AS w_total_wins
            FROM matchup_games mg
            WHERE EXISTS (SELECT 1 FROM {t['decklist_cards']} d WHERE d.standing_id = mg.standing_id)
        ),
        card_stats AS (
            SELECT dc.card_name,
                   COUNT(*)::INT                              AS match_count,
                   COUNT(*) FILTER (WHERE mg.won)::INT        AS card_wins,
                   SUM(mg.wt)                                 AS w_count,
                   COALESCE(SUM(mg.wt) FILTER (WHERE mg.won), 0) AS w_wins
            FROM matchup_games mg
            JOIN {t['decklist_cards']} dc ON dc.standing_id = mg.standing_id
                                         AND dc.is_sideboard = false
            WHERE NOT EXISTS (
                  SELECT 1 FROM cards c
                  WHERE c.name = SPLIT_PART(dc.card_name, ' | ', 1)
                    AND (c.is_leader = true OR c.is_base = true)
              )
            GROUP BY dc.card_name
            HAVING COUNT(*) >= %s
        )
        SELECT cs.card_name,
               cs.match_count,
               cs.card_wins AS wins,
               ROUND((cs.w_wins / NULLIF(cs.w_count, 0))::numeric, 4)          AS win_rate,
               t.total_matches,
               t.total_wins,
               ROUND((t.w_total_wins / NULLIF(t.w_total, 0))::numeric, 4)      AS baseline_win_rate,
               ROUND((cs.w_wins / NULLIF(cs.w_count, 0)
                      - t.w_total_wins / NULLIF(t.w_total, 0))::numeric, 4)    AS delta,
               cs.w_count, cs.w_wins, t.w_total, t.w_total_wins
        FROM card_stats cs, totals t
    """, [leader, opponent, leader, opponent] + sc.params + own_params + opp_params + [min_matches])

    k = _MU_PRIOR
    for r in rows:
        for key in ("win_rate", "baseline_win_rate", "delta", "w_count", "w_wins", "w_total", "w_total_wins"):
            if r[key] is not None:
                r[key] = float(r[key])
        r["w_total"] = r["w_total"] or 0.0
        r["w_total_wins"] = r["w_total_wins"] or 0.0
        base = (r["w_total_wins"] / r["w_total"]) if r["w_total"] else 0.5
        wo_n = max(r["w_total"] - r["w_count"], 0.0)
        wo_w = max(r["w_total_wins"] - r["w_wins"], 0.0)
        r["without_matches"] = max(r["total_matches"] - r["match_count"], 0)
        r["without_win_rate"] = round(wo_w / wo_n, 4) if wo_n > 1e-9 else None
        r["lift"] = (round(r["win_rate"] - r["without_win_rate"], 4)
                     if r["win_rate"] is not None and r["without_win_rate"] is not None else None)
        adj_with = (r["w_wins"] + k * base) / (r["w_count"] + k)
        adj_wo   = (wo_w + k * base) / (wo_n + k)
        r["adj_lift"] = round(adj_with - adj_wo, 4)
        r["low_sample"] = min(r["match_count"], r["without_matches"]) < 10
        for key in ("w_count", "w_wins", "w_total", "w_total_wins"):
            r.pop(key)
    rows.sort(key=lambda r: -r["adj_lift"])
    return rows


# =============================================================================
#  LEADER WEAKNESSES — cards with high win rates against a leader+base
# =============================================================================

@app.get("/api/leader/{leader}/weaknesses")
def leader_weaknesses(
    leader:     str,
    base_group: Optional[str] = Query(None),
    base_label: Optional[str] = Query(None),
    format:     str           = Query("standard"),
    meta_id:    Optional[str] = Query(None),
    min_matches: int           = Query(1),
    limit:       int           = Query(60),
    sort:        str           = Query("count"),  # "count" | "delta"
    days:       Optional[int] = Query(None),
    decay:      bool          = Query(True),
    min_players: int           = Query(0, description="Only events with more than this many players (Leaders grid uses 32)"),
):
    """
    Cards with the highest win rates when played against this leader+base group,
    regardless of the opponent deck/leader they're played in.
    Counts raw; win rates decay-weighted.
    """
    t  = _tnames(format)
    sc = stat_scope(meta_id, days, decay=decay, min_players=min_players)
    base_filter, base_params = _base_group_filter(_parse_base_group(base_group), base_label)

    rows = db.fetchall(f"""
        WITH games AS (
            SELECT p.opp_sid AS standing_id, p.lost AS won, {sc.w} AS wt
            FROM ({_matchup_perspective_sql(t, "AND $OPP <> %s")}) p
            JOIN {t['events']} e ON e.id = p.event_id
            LEFT JOIN {t['standings']} s ON s.id = p.own_sid
            WHERE 1=1 {sc.sql} {base_filter}
        ),
        {_card_winrate_vs_sql(t, sort)}
    """, [leader, leader, leader, leader] + sc.params + base_params + [min_matches, limit])

    return rows


# =============================================================================
#  LEADER MIRROR-BREAKERS — cards with high win rates in the mirror matchup
# =============================================================================

@app.get("/api/leader/{leader}/mirror-breakers")
def leader_mirror_breakers(
    leader:      str,
    base_group:  Optional[str] = Query(None),
    base_label:  Optional[str] = Query(None),
    format:      str           = Query("standard"),
    meta_id:     Optional[str] = Query(None),
    min_matches: int           = Query(1),
    limit:       int           = Query(60),
    sort:        str           = Query("count"),  # "count" | "delta"
    days:        Optional[int] = Query(None),
    decay:       bool          = Query(True),
    min_players: int           = Query(0, description="Only events with more than this many players (Leaders grid uses 32)"),
):
    """
    Cards with the highest win rates when played in the mirror matchup
    (both players running the same leader). The baseline is always ~50%.
    Counts raw; win rates decay-weighted.
    """
    t  = _tnames(format)
    sc = stat_scope(meta_id, days, decay=decay, min_players=min_players)
    base_filter, base_params = _base_group_filter(_parse_base_group(base_group), base_label)

    rows = db.fetchall(f"""
        WITH sides AS (
            SELECT m.event_id, m.p1_standing_id AS standing_id, (m.winner = 'p1') AS won
            FROM {t['matches']} m
            WHERE m.p1_leader = %s AND m.p2_leader = %s
              AND m.winner IN ('p1', 'p2')
            UNION ALL
            SELECT m.event_id, m.p2_standing_id, (m.winner = 'p2')
            FROM {t['matches']} m
            WHERE m.p1_leader = %s AND m.p2_leader = %s
              AND m.winner IN ('p1', 'p2')
        ),
        games AS (
            SELECT sd.standing_id, sd.won, {sc.w} AS wt
            FROM sides sd
            JOIN {t['events']} e ON e.id = sd.event_id
            LEFT JOIN {t['standings']} s ON s.id = sd.standing_id
            WHERE 1=1 {sc.sql} {base_filter}
        ),
        {_card_winrate_vs_sql(t, sort)}
    """, [leader, leader, leader, leader] + sc.params + base_params + [min_matches, limit])

    return rows


# =============================================================================
#  LEADER ELO BREAKDOWN
# =============================================================================

@app.get("/api/leader/{leader}/elo-breakdown")
def leader_elo_breakdown(
    leader:     str,
    format:     str           = Query("standard"),
    meta_id:    Optional[str] = Query(None),
    days:       Optional[int] = Query(None),
    base_group: Optional[str] = Query(None),
    base_label: Optional[str] = Query(None),
    bucket:     int           = Query(100, ge=50, le=200),
    decay:      bool          = Query(True),
    min_players: int           = Query(0, description="Only events with more than this many players (Leaders grid uses 32)"),
):
    """Performance stats bucketed by player HRI Premier rating.
    Counts raw; mwr and t8_rate decay-weighted."""
    t  = _tnames(format)
    sc = stat_scope(meta_id, days, decay=decay, min_players=min_players)
    w  = sc.w
    base_filter, base_params = _base_group_filter(_parse_base_group(base_group), base_label)

    # Match win rate only counts rows with both wins and losses known: some
    # standings have wins but NULL losses, which pushed MWR above 100%.
    rows = db.fetchall(f"""
        SELECT
            (FLOOR(pi.hri_rating / %s::float) * %s)::INT          AS elo_bucket,
            COUNT(DISTINCT s.id)::INT                              AS deck_count,
            COUNT(DISTINCT s.id) FILTER (WHERE s.placement <= 8)::INT AS top8_count,
            COALESCE(SUM(s.match_wins) FILTER (WHERE s.match_losses IS NOT NULL), 0)::INT AS match_wins,
            COALESCE(SUM(s.match_wins + s.match_losses), 0)::INT   AS match_games,
            SUM({w})                                               AS w_decks,
            COALESCE(SUM({w}) FILTER (WHERE s.placement <= 8), 0)  AS w_top8,
            SUM({w} * s.match_wins) FILTER (WHERE s.match_losses IS NOT NULL) AS w_mwins,
            SUM({w} * (s.match_wins + s.match_losses))             AS w_mgames
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        JOIN player_id_map pm ON pm.melee_player_id = s.melee_player_id
            AND pm.status != 'rejected'
        JOIN player_identities pi ON pi.id = pm.identity_id
        WHERE s.leader = %s
          AND s.placement IS NOT NULL
          AND pi.hri_rating IS NOT NULL
          {sc.sql}
          {base_filter}
        GROUP BY elo_bucket
        ORDER BY elo_bucket
    """, [bucket, bucket, leader] + sc.params + base_params)

    result = []
    for r in rows:
        result.append({
            'elo_bucket':  r['elo_bucket'],
            'deck_count':  r['deck_count'],
            'top8_count':  r['top8_count'],
            'match_wins':  r['match_wins'],
            'match_games': r['match_games'],
            'mwr':         round(float(r['w_mwins']) / float(r['w_mgames']), 4) if r['w_mgames'] else None,
            't8_rate':     round(float(r['w_top8']) / float(r['w_decks']), 4) if r['w_decks'] else None,
        })
    return result


# =============================================================================
#  LEADER+BASE MATCHUP MATRIX
# =============================================================================

def _combo_groups(t: dict, sc: StatScope, min_decks: int, limit: int) -> list[dict]:
    """Leader + world-aware base-group combos, as in the leader grid.
    Each: leader, base_group, base_key, base_aspect, bases, decks (raw), w_decks.
    Variant leaders (Lando Heroic/Vigilance) group by base like any other leader."""
    rows = db.fetchall(f"""
        SELECT s.leader, s.base,
               {_bg('s.world','s.base')} AS base_group,
               {_bk('s.world','s.base')} AS base_key,
               br.aspect    AS base_aspect,
               COUNT(*)::INT AS decks,
               SUM({sc.w})   AS w_decks
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        LEFT JOIN base_reference br ON br.name = s.base
        WHERE s.leader IS NOT NULL AND s.leader != ''
          AND s.base   IS NOT NULL AND s.base   != ''
          AND s.placement IS NOT NULL
          {sc.sql}
        GROUP BY s.leader, s.base, br.label, br.group_key, br.aspect, s.world
    """, sc.params)
    groups: dict = {}
    for r in rows:
        key, lbl = r["base_key"] or r["base"], r["base_group"] or r["base"]
        combo = f"{r['leader']}|||{key}"
        g = groups.setdefault(combo, {"leader": r["leader"], "base_group": lbl, "base_key": key,
                                      "base_aspect": r["base_aspect"] or "none",
                                      "bases": [], "decks": 0, "w_decks": 0.0})
        g["decks"]   += r["decks"]
        g["w_decks"] += r["w_decks"]
        if r["base"] not in g["bases"]:
            g["bases"].append(r["base"])
    combos = [g for g in groups.values() if g["decks"] >= min_decks]
    combos.sort(key=lambda g: -g["w_decks"])
    return combos[:limit]


def _combo_matches(t: dict, sc: StatScope, leaders: list[str],
                   extra_join: str = "", extra_select: str = "", extra_where: str = "") -> list[dict]:
    """Decided non-mirror-leader matches between the given leaders, each tagged
    with both players' world-aware combo keys (p1_key / p2_key) and decay weight wt."""
    ph = ','.join(['%s'] * len(leaders))
    bk1 = _bk('s1.world', 'm.p1_base').replace('br.', 'br1.')
    bk2 = _bk('s2.world', 'm.p2_base').replace('br.', 'br2.')
    rows = db.fetchall(f"""
        SELECT m.p1_leader, m.p2_leader, m.winner,
               {bk1} AS p1_bk, {bk2} AS p2_bk, m.p1_base, m.p2_base,
               {sc.w} AS wt {extra_select}
        FROM {t['matches']} m
        JOIN {t['events']} e ON e.id = m.event_id
        LEFT JOIN {t['standings']} s1 ON s1.id = m.p1_standing_id
        LEFT JOIN {t['standings']} s2 ON s2.id = m.p2_standing_id
        LEFT JOIN base_reference br1 ON br1.name = m.p1_base
        LEFT JOIN base_reference br2 ON br2.name = m.p2_base
        {extra_join}
        WHERE m.winner IN ('p1', 'p2')
          AND m.p1_leader IN ({ph}) AND m.p2_leader IN ({ph})
          AND m.p1_leader != m.p2_leader
          {sc.sql} {extra_where}
    """, leaders + leaders + sc.params)

    def key(leader, bk, base):
        return f"{leader}|||{bk or base}"
    for m in rows:
        m["p1_key"] = key(m["p1_leader"], m["p1_bk"], m["p1_base"])
        m["p2_key"] = key(m["p2_leader"], m["p2_bk"], m["p2_base"])
    return rows


@app.get("/api/matrix")
def matchup_matrix_by_base(
    meta_id:   Optional[str] = Query(None),
    min_decks: int            = Query(1,   description="Min decks for a combo to appear"),
    min_matches: int           = Query(1,   description="Min H2H matches for a cell to show"),
    top_n:     int            = Query(40,  description="Max combos to include"),
    top8_only: bool           = Query(False, description="Only count matches where at least one player made top 8"),
    min_elo:     int            = Query(0, description="Min HRI rating for the row player (0 = no filter)"),
    opp_min_elo: int            = Query(0, description="Min HRI rating for the opponent (0 = no filter)"),
    format:      str            = Query("standard"),
    days:        Optional[int]  = Query(None),
    decay:       bool           = Query(True),
    min_players: int           = Query(0, description="Only events with more than this many players (Leaders grid uses 32)"),
):
    """
    Win-rate matrix of top leader + base-group combos vs each other
    (world-aware groups, same as the leader grid).
    Rows = player's deck, columns = opponent's deck.
    win_rate > 0.5 means the row deck wins more than 50%% vs that column.
    Counts (wins/matches/decks) raw; wr decay-weighted.
    """
    t  = _tnames(format)
    sc = stat_scope(meta_id, days, decay=decay, min_players=min_players)

    combos = _combo_groups(t, sc, min_decks, top_n)
    if not combos:
        return {"combos": [], "matrix": []}

    extra_join = extra_select = extra_where = ""
    if top8_only:
        extra_where = "AND (s1.placement <= 8 OR s2.placement <= 8)"
    elif min_elo > 0 or opp_min_elo > 0:
        extra_join  = """
            LEFT JOIN player_id_map pm1e  ON pm1e.melee_player_id = s1.melee_player_id AND pm1e.status != 'rejected'
            LEFT JOIN player_identities pi1e ON pi1e.id = pm1e.identity_id
            LEFT JOIN player_id_map pm2e  ON pm2e.melee_player_id = s2.melee_player_id AND pm2e.status != 'rejected'
            LEFT JOIN player_identities pi2e ON pi2e.id = pm2e.identity_id"""
        extra_select = ", pi1e.hri_rating AS p1_elo, pi2e.hri_rating AS p2_elo"

    matches = _combo_matches(t, sc, list({c["leader"] for c in combos}),
                             extra_join, extra_select, extra_where)

    # Accumulate W/L per ordered combo pair.
    # When min_elo is set, only record a direction if the row player meets the threshold.
    pair_stats: dict = defaultdict(lambda: {"wins": 0, "matches": 0, "w_wins": 0.0, "w_matches": 0.0})
    for m in matches:
        p1_key, p2_key, wt = m["p1_key"], m["p2_key"], m["wt"]
        if p1_key == p2_key:
            continue
        p1_elo = m.get("p1_elo") or 0
        p2_elo = m.get("p2_elo") or 0
        for a, b, a_elo, b_elo, a_won in ((p1_key, p2_key, p1_elo, p2_elo, m["winner"] == "p1"),
                                          (p2_key, p1_key, p2_elo, p1_elo, m["winner"] == "p2")):
            if (not min_elo or a_elo >= min_elo) and (not opp_min_elo or b_elo >= opp_min_elo):
                st = pair_stats[(a, b)]
                st["matches"]   += 1
                st["w_matches"] += wt
                if a_won:
                    st["wins"]   += 1
                    st["w_wins"] += wt

    keys = [f"{c['leader']}|||{c['base_key']}" for c in combos]
    empty = {"wins": 0, "matches": 0, "w_wins": 0.0, "w_matches": 0.0}

    # Build matrix rows
    matrix = []
    for row_key in keys:
        row_cells = []
        for col_key in keys:
            stat = pair_stats.get((row_key, col_key), empty)
            if row_key == col_key or stat["matches"] < min_matches:
                row_cells.append(None)  # diagonal / too few
            else:
                row_cells.append({
                    "wins":    stat["wins"],
                    "matches": stat["matches"],
                    "wr":      round(stat["w_wins"] / stat["w_matches"], 4),
                })
        matrix.append(row_cells)

    # Overall win rate for each combo across all other combos (mirrors skipped).
    overall = []
    for row_key in keys:
        tw = tm = 0
        ww = wm = 0.0
        for col_key in keys:
            if row_key == col_key:
                continue
            stat = pair_stats.get((row_key, col_key), empty)
            tw += stat["wins"];   tm += stat["matches"]
            ww += stat["w_wins"]; wm += stat["w_matches"]
        overall.append({
            "wins":    tw,
            "matches": tm,
            "wr":      round(ww / wm, 4) if tm >= min_matches and wm else None,
        })

    return {
        "combos": [{"leader": c["leader"], "base_group": c["base_group"],
                    "base_key": c["base_key"], "bases": c["bases"],
                    "decks": c["decks"]} for c in combos],
        "matrix":  matrix,
        "overall": overall,
    }


# =============================================================================
#  META CALL  —  Field EV: best decks weighted by opponent meta share
# =============================================================================

def _gauntlet_lists(t: dict, scopes: list[StatScope], decks: list[dict], per_deck: int = 3) -> dict[str, list]:
    """Representative decklists for gauntlet decks (leader + world-aware base key):
    the best decklisted finishes, ranked by finish percentile (placement / event
    size, so 3rd of 200 beats 1st of 30), then the latest. Scopes are tried in
    order (field window first, then the whole meta) until a deck has lists.
    Keyed "leader|||base_key"."""
    out: dict[str, list] = {}
    for sc in scopes:
        want = [d for d in decks if f"{d['leader']}|||{d['base_key']}" not in out]
        if not want:
            break
        leaders = list({d["leader"] for d in want})
        keys = {f"{d['leader']}|||{d['base_key']}" for d in want}
        rows = db.fetchall(f"""
            SELECT * FROM (
                SELECT s.id, s.player_name, s.placement, s.leader, s.base,
                       s.match_wins, s.match_losses, s.match_draws,
                       e.id AS event_id, e.name AS event_name, e.date, e.player_count,
                       {_bk('s.world', 's.base')} AS base_key,
                       ROW_NUMBER() OVER (
                           PARTITION BY s.leader, {_bk('s.world', 's.base')}
                           ORDER BY s.placement::FLOAT / GREATEST(COALESCE(e.player_count, 0), s.placement, 1),
                                    e.date DESC, s.placement) AS rn
                FROM {t['standings']} s
                JOIN {t['events']} e ON e.id = s.event_id
                LEFT JOIN base_reference br ON br.name = s.base
                WHERE s.has_decklist AND s.placement IS NOT NULL
                  AND s.leader = ANY(%s::text[])
                  {sc.sql}
            ) x WHERE rn <= %s
            ORDER BY leader, base_key, rn
        """, [leaders] + sc.params + [per_deck * 4])
        for r in rows:
            k = f"{r['leader']}|||{r['base_key'] or r['base']}"
            if k not in keys:
                continue
            lst = out.setdefault(k, [])
            if len(lst) < per_deck:
                r["date"] = r["date"].isoformat() if r["date"] else None
                r.pop("rn", None); r.pop("base_key", None)
                lst.append(r)
    js = _standing_deck_json(t, [r["id"] for lst in out.values() for r in lst])
    for lst in out.values():
        for r in lst:
            r["deck_json"] = js.get(r["id"])
    return out


@app.get("/api/meta-call")
def meta_call(
    meta_id:       Optional[str] = Query(None),
    min_decks:     int            = Query(1),
    min_matches:   int            = Query(1),
    min_opponents: int            = Query(1),
    qualify_top_n: int            = Query(10),
    top_n:         int            = Query(30),
    format:        str            = Query("standard"),
    days:          Optional[int]  = Query(None),
    decay:         bool           = Query(True),
    min_players:   int            = Query(0, description="Only events with more than this many players"),
    prior_matches: float          = Query(10.0, ge=0, le=100, description="Shrinkage: pseudo-matches at 50%% added to every matchup"),
    field:         str            = Query("weekend", pattern="^(weekend|decay)$",
                                          description="Field / meta share source: 'weekend' = recent weekends, weighted linearly down from the latest (4 → 100/75/50/25%); 'decay' = decay-weighted over the whole scope"),
    weekends:      int            = Query(4, ge=1, le=8, description="field=weekend: how many completed weekends, weighted 1 − i/weekends (4 → 100%, 75%, 50%, 25%); a weekend in progress is added on top at 100%"),
    gauntlet_n:    int            = Query(12, ge=0, le=20, description="Gauntlet: the N most-played decks in the field, each with its best recent decklists"),
):
    """
    Ranks leader + base-group combos by field EV: expected win rate against the
    current meta field, weighted by each opponent's meta share.
    field_ev > 0.5 = positive expectation vs the field.

    Each matchup win rate is shrunk toward 50%: (wins + k/2) / (matches + k) with
    k = prior_matches (decay-weighted counts), and opponents never faced count as
    50%. So EV always covers the whole field, and a deck can't top the list on a
    handful of lucky results. coverage = share of the field played 3+ times.
    Win rates are always decay-weighted over the scope. The field (which decks
    are ranked and each one's meta share) comes from the last `weekends`
    completed weekends with events by default (field='weekend'): the latest
    counts 100%, the one before 50%, then 25%… While a weekend is in progress
    (Fri–Sun) its events count 100% too and the older ones only step down on
    Monday. Or the decayed scope (field='decay').
    """
    _ck = (meta_id, min_decks, min_matches, min_opponents, qualify_top_n, top_n, format, days, decay, min_players, prior_matches, field, weekends, gauntlet_n)
    _ce = _meta_call_cache.get(_ck)
    if _ce and _time.time() < _ce["ts"] + _LEADERS_TTL:
        return _ce["data"]

    import datetime as _dt
    t  = _tnames(format)
    sc = stat_scope(meta_id, days, decay=decay, min_players=min_players)   # win rates

    # Field: who you'd face and how often. Default = the last `weekends` completed
    # weekends (Fri–Sun) that have events in scope, weighted linearly down from
    # the latest: 1 − i/weekends (100%, 75%, 50%, 25% for 4). On Fri–Sun the weekend in progress is
    # added at 100%; the decay steps down a weekend on Monday.
    field_window = None
    fsc = sc
    if field == "weekend":
        today = _dt.date.today()
        before = today - _dt.timedelta(days=(today.weekday() + 1) % 7 or 7)   # last Sunday before today
        flat = stat_scope(meta_id, days, decay=False, min_players=min_players)
        wkends = []
        if today.weekday() >= 4:   # Fri–Sun: this weekend's events so far, at full weight
            fri = today - _dt.timedelta(days=today.weekday() - 4)
            row = db.fetchone(f"SELECT COUNT(*)::INT AS n FROM {t['events']} e WHERE e.date BETWEEN %s AND %s {flat.sql}",
                              [fri, today] + flat.params)
            if row and row["n"]:
                wkends.append((fri, today, 1.0))
        for i in range(weekends):
            row = db.fetchone(f"SELECT MAX(e.date) AS d FROM {t['events']} e WHERE e.date <= %s {flat.sql}",
                              [before] + flat.params)
            if not row or not row.get("d"):
                break
            end = row["d"]
            start = end - _dt.timedelta(days=(end.weekday() - 4) % 7)   # Friday on/before
            wkends.append((start, end, round(1 - i / weekends, 4)))
            before = start - _dt.timedelta(days=1)
        if wkends:
            ranges = " OR ".join(["e.date BETWEEN %s AND %s"] * len(wkends))
            rparams = [d for a, b, _ in wkends for d in (a, b)]
            w_sql = "CASE " + " ".join(f"WHEN e.date >= DATE '{a.isoformat()}' THEN {wt}::FLOAT" for a, b, wt in wkends) + " ELSE 0::FLOAT END"
            fsc = StatScope(flat.sql + f" AND ({ranges})", flat.params + rparams, w_sql)
            field_window = []
            for a, b, wt in wkends:
                ev = db.fetchone(f"SELECT COUNT(*)::INT AS n FROM {t['events']} e WHERE e.date BETWEEN %s AND %s {flat.sql}",
                                 [a, b] + flat.params)
                field_window.append({"start": a.isoformat(), "end": b.isoformat(), "weight": wt, "events": ev["n"]})

    combos = _combo_groups(t, fsc, min_decks, top_n)
    total_w = sum(c["w_decks"] for c in combos)
    total_decks = sum(c["decks"] for c in combos)
    if not combos or not total_w:
        return {"decks": [], "total_decks": 0, "field": field, "field_window": field_window}

    # Variant labels (e.g. "… Heroic") aren't card names: look up the canonical leader
    all_leader_names = list({_canonical_leader(c["leader"]) for c in combos})
    ldr_ph = ','.join(['%s'] * len(all_leader_names))
    leader_info = db.fetchall(f"""
        SELECT DISTINCT ON (full_name) full_name,
               COALESCE(aspects[1], 'none') AS aspect
        FROM (
            SELECT name || ', ' || subtitle AS full_name, aspects, set_code
            FROM cards
            WHERE is_leader = true AND variant_type = 'Standard'
        ) sub
        WHERE full_name IN ({ldr_ph})
        ORDER BY full_name, set_code DESC
    """, all_leader_names)
    leader_aspect_map = {r["full_name"]: r["aspect"] for r in leader_info}

    matches = _combo_matches(t, sc, list({c["leader"] for c in combos}))
    pair_stats: dict = defaultdict(lambda: {"wins": 0, "matches": 0, "w_wins": 0.0, "w_matches": 0.0})
    for m in matches:
        p1_key, p2_key, wt = m["p1_key"], m["p2_key"], m["wt"]
        if p1_key == p2_key:
            continue
        for a, b, a_won in ((p1_key, p2_key, m["winner"] == "p1"),
                            (p2_key, p1_key, m["winner"] == "p2")):
            st = pair_stats[(a, b)]
            st["matches"]   += 1
            st["w_matches"] += wt
            if a_won:
                st["wins"]   += 1
                st["w_wins"] += wt

    # Keys of top-N decks used to qualify entries (by meta share)
    top_qual_keys = {f"{c['leader']}|||{c['base_key']}" for c in combos[:qualify_top_n]}

    result = []
    for deck in combos:
        deck_key   = f"{deck['leader']}|||{deck['base_key']}"
        deck_share = deck["w_decks"] / total_w

        # Require data against min_opponents of the top qualify_top_n decks
        qual_count = sum(
            1 for opp_key in top_qual_keys
            if opp_key != deck_key
            and pair_stats.get((deck_key, opp_key), {}).get("matches", 0) >= min_matches
        )
        if qual_count < min_opponents:
            continue

        k = prior_matches
        ev_num = ev_den = covered = 0.0
        raw_num = raw_den = 0.0
        total_matches = 0
        matchups = []
        for opp in combos:
            opp_key = f"{opp['leader']}|||{opp['base_key']}"
            if opp_key == deck_key:
                continue
            opp_share = opp["w_decks"] / total_w
            stat = pair_stats.get((deck_key, opp_key))
            has = bool(stat and stat["matches"] >= min_matches and stat["w_matches"])
            ww, wm = (stat["w_wins"], stat["w_matches"]) if has else (0.0, 0.0)
            adj = (ww + 0.5 * k) / (wm + k) if (wm + k) > 0 else 0.5
            ev_num += opp_share * adj
            ev_den += opp_share
            if not has:
                continue
            wr = ww / wm
            if stat["matches"] >= 3:     # "faced" = 3+ matches (at least a 2–1 read)
                covered += opp_share
            raw_num += opp_share * wr
            raw_den += opp_share
            total_matches += stat["matches"]
            matchups.append({
                "opponent":            opp["leader"],
                "opponent_base_group": opp["base_group"],
                "opponent_base_key":   opp["base_key"],
                "opponent_share":      round(opp_share, 4),
                "win_rate":            round(wr, 4),
                "adj_win_rate":        round(adj, 4),
                "matches":             stat["matches"],
            })

        field_ev = round(ev_num / ev_den, 4) if ev_den > 0 else None
        matchups.sort(key=lambda x: -x["adj_win_rate"])

        result.append({
            "leader":        deck["leader"],
            "base_group":    deck["base_group"],
            "base_key":      deck["base_key"],
            "base_aspect":   deck["base_aspect"],
            "leader_aspect": leader_aspect_map.get(_canonical_leader(deck["leader"]), "none"),
            "bases":         deck["bases"],
            "decks":      deck["decks"],
            "meta_share": round(deck_share, 4),
            "field_ev":   field_ev,
            "raw_field_ev": round(raw_num / raw_den, 4) if raw_den > 0 else None,
            "coverage":   round(covered / ev_den, 4) if ev_den > 0 else 0,
            "matches":    total_matches,
            "matchups":   matchups,
        })

    result.sort(key=lambda x: (-(x["field_ev"] or 0), -x["decks"]))

    # Gauntlet: the most-played decks in the field (by meta share), each with
    # its best recent decklists — what to test against this weekend.
    gauntlet = []
    if gauntlet_n:
        g_decks = combos[:gauntlet_n]
        lists = _gauntlet_lists(t, [fsc, sc] if fsc is not sc else [sc], g_decks)
        ev_by_key = {f"{r['leader']}|||{r['base_key']}": r["field_ev"] for r in result}
        for i, g in enumerate(g_decks):
            k = f"{g['leader']}|||{g['base_key']}"
            gauntlet.append({
                "rank":          i + 1,
                "leader":        g["leader"],
                "base_group":    g["base_group"],
                "base_key":      g["base_key"],
                "base_aspect":   g["base_aspect"],
                "leader_aspect": leader_aspect_map.get(_canonical_leader(g["leader"]), "none"),
                "decks":         g["decks"],
                "meta_share":    round(g["w_decks"] / total_w, 4),
                "field_ev":      ev_by_key.get(k),
                "lists":         lists.get(k, []),
            })

    out = {"decks": result, "total_decks": total_decks, "prior_matches": prior_matches,
           "field": field, "field_window": field_window, "gauntlet": gauntlet}
    _meta_call_cache[_ck] = {"ts": _time.time(), "data": out}
    return out


@app.get("/api/events/recent-top8")
def recent_top8(
    limit:   int = Query(20, ge=1, le=100),
    meta_id: Optional[str] = Query(None),
    days:    Optional[int]  = Query(None),
):
    """Recent events with their top 8 standings, for the decklists page."""
    date_sql, date_params = meta_date_filter(meta_id, days)

    events = db.fetchall(f"""
        SELECT e.id, e.name, e.date, e.player_count, e.melee_url,
               e.venue, e.country, e.set_code
        FROM events e
        WHERE e.player_count IS NOT NULL
          {date_sql}
        ORDER BY e.date DESC, e.id DESC
        LIMIT %s
    """, date_params + [limit])

    if not events:
        return []

    event_ids = [e['id'] for e in events]
    placeholders = ','.join(['%s'] * len(event_ids))
    standings = db.fetchall(f"""
        SELECT
            s.event_id,
            s.placement,
            s.player_name,
            s.leader,
            s.base,
            s.decklist_url,
            s.has_decklist,
            s.match_wins,
            s.match_losses
        FROM standings s
        WHERE s.event_id IN ({placeholders})
          AND s.placement <= 8
          AND s.placement IS NOT NULL
        ORDER BY s.event_id, s.placement
    """, event_ids)

    by_event = {}
    for row in standings:
        eid = row['event_id']
        if eid not in by_event:
            by_event[eid] = []
        by_event[eid].append(row)

    return [
        {**ev, 'top8': by_event.get(ev['id'], [])}
        for ev in events
        if by_event.get(ev['id'])
    ]


@app.get("/api/events/{event_id}/leader-stats")
def event_leader_stats(event_id: int, format: str = Query("standard")):
    """Leader+base combo breakdown for a single event."""
    t = _tnames(format)

    ev_meta = db.fetchone(f"SELECT name, date, player_count FROM {t['events']} WHERE id = %s", [event_id])
    player_count = ev_meta['player_count'] if ev_meta else None

    combos = db.fetchall(f"""
        WITH ev AS (SELECT player_count FROM {t['events']} WHERE id = %s),
        top_n  AS (SELECT 8 AS cutoff),
        standings AS (
            SELECT s.leader, s.base, s.placement, s.player_name, s.melee_player_id, s.points
            FROM {t['standings']} s
            WHERE s.event_id = %s AND s.leader IS NOT NULL AND s.base IS NOT NULL
        ),
        match_stats AS (
            SELECT leader, base,
                   SUM(mw)::INT AS match_wins,
                   SUM(mg)::INT AS match_games
            FROM (
                SELECT p1_leader AS leader, p1_base AS base,
                       COUNT(*) FILTER (WHERE winner = 'p1') AS mw,
                       COUNT(*) FILTER (WHERE winner IN ('p1','p2')) AS mg
                FROM {t['matches']}
                WHERE event_id = %s AND p1_leader IS NOT NULL AND p1_base IS NOT NULL AND winner IS NOT NULL
                GROUP BY p1_leader, p1_base
                UNION ALL
                SELECT p2_leader, p2_base,
                       COUNT(*) FILTER (WHERE winner = 'p2') AS mw,
                       COUNT(*) FILTER (WHERE winner IN ('p1','p2')) AS mg
                FROM {t['matches']}
                WHERE event_id = %s AND p2_leader IS NOT NULL AND p2_base IS NOT NULL AND winner IS NOT NULL
                GROUP BY p2_leader, p2_base
            ) x GROUP BY leader, base
        ),
        hri_stats AS (
            SELECT s.leader, s.base,
                   ROUND(AVG(pi.hri_rating))::INT AS avg_hri_rating,
                   COUNT(pi.hri_rating)::INT        AS rated_count
            FROM standings s
            JOIN player_id_map m ON m.melee_player_id = s.melee_player_id AND m.status != 'rejected'
            JOIN player_identities pi ON pi.id = m.identity_id AND pi.hri_rating IS NOT NULL
            GROUP BY s.leader, s.base
        )
        SELECT
            s.leader, s.base,
            br.label     AS base_group,
            br.aspect    AS base_aspect,
            COUNT(*)::INT AS total_decks,
            COUNT(*) FILTER (WHERE s.placement <= (SELECT cutoff FROM top_n))::INT  AS top8_count,
            COUNT(*) FILTER (WHERE s.points >= 18)::INT                             AS day2_count,
            COUNT(*) FILTER (WHERE s.placement <= 8)::INT AS literal_top8_count,
            COUNT(*) FILTER (WHERE s.placement = 1)::INT AS wins,
            MIN(s.placement) AS best_placement,
            COALESCE(ms.match_wins,  0)::INT AS match_wins,
            COALESCE(ms.match_games, 0)::INT AS match_games,
            h.avg_hri_rating,
            h.rated_count,
            JSON_AGG(
                JSON_BUILD_OBJECT('placement', s.placement, 'player_name', s.player_name)
                ORDER BY s.placement NULLS LAST
            ) AS placements
        FROM standings s
        LEFT JOIN base_reference br ON br.name = s.base
        LEFT JOIN match_stats ms ON ms.leader = s.leader AND ms.base = s.base
        LEFT JOIN hri_stats h   ON h.leader  = s.leader AND h.base  = s.base
        GROUP BY s.leader, s.base, br.label, br.aspect, ms.match_wins, ms.match_games, h.avg_hri_rating, h.rated_count
        ORDER BY total_decks DESC, best_placement ASC NULLS LAST
    """, [event_id, event_id, event_id, event_id])

    # Merge rows with the same leader+base_group (e.g. Vigilance bases from different sets)
    groups: dict = {}
    for r in combos:
        grp_lbl   = r['base_group'] or r['base']
        combo_key = f"{r['leader']}|||{grp_lbl}"
        if combo_key not in groups:
            groups[combo_key] = {
                'leader':             r['leader'],
                'base':               r['base'],
                'base_group':         grp_lbl,
                'aspect':             r['base_aspect'] or 'none',
                'total_decks':        0,
                'top8_count':         0,
                'day2_count':         0,
                'literal_top8_count': 0,
                'wins':               0,
                'best_placement':     r['best_placement'],
                'match_wins':         0,
                'match_games':        0,
                '_hri_sum':           0,
                '_hri_count':         0,
                'placements':         [],
            }
        g = groups[combo_key]
        g['total_decks']        += r['total_decks']
        g['top8_count']         += r['top8_count']
        g['day2_count']         += r['day2_count']
        g['literal_top8_count'] += r['literal_top8_count']
        g['wins']               += r['wins']
        g['match_wins']         += r['match_wins']
        g['match_games']        += r['match_games']
        if r['best_placement'] is not None:
            if g['best_placement'] is None or r['best_placement'] < g['best_placement']:
                g['best_placement'] = r['best_placement']
        if r['avg_hri_rating'] and r['rated_count']:
            g['_hri_sum']   += r['avg_hri_rating'] * r['rated_count']
            g['_hri_count'] += r['rated_count']
        g['placements'] += r['placements'] or []

    result = []
    for g in groups.values():
        avg_hri = round(g['_hri_sum'] / g['_hri_count']) if g['_hri_count'] else None
        mwr     = (g['match_wins'] / g['match_games']) if g['match_games'] else None
        result.append({
            'leader':             g['leader'],
            'base':               g['base'],
            'base_group':         g['base_group'],
            'total_decks':        g['total_decks'],
            'top8_count':         g['top8_count'],
            'day2_count':         g['day2_count'],
            'literal_top8_count': g['literal_top8_count'],
            'wins':               g['wins'],
            'best_placement':     g['best_placement'],
            'match_wins':         g['match_wins'],
            'match_games':        g['match_games'],
            'match_win_rate':     mwr,
            'aspect':             g['aspect'],
            'avg_hri_rating':     avg_hri,
            'rated_count':        g['_hri_count'],
            'placements':         sorted(g['placements'], key=lambda x: x.get('placement') or 9999),
        })
    return {
        'event_name':   ev_meta['name']   if ev_meta else None,
        'event_date':   str(ev_meta['date']) if ev_meta and ev_meta['date'] else None,
        'player_count': player_count,
        'combos':       result,
    }


@app.get("/api/players")
def players(
    limit:   int = Query(100, ge=1, le=500),
    offset:  int = Query(0,   ge=0),
    search:  Optional[str] = Query(None),
    meta_id: Optional[str] = Query(None),
    days:    Optional[int]  = Query(None),
):
    """Player leaderboard — grouped by stable identity UUID."""
    _ck = (limit, offset, search, meta_id, days)
    _ce = _players_cache.get(_ck)
    if _ce and _time.time() < _ce["ts"] + _LEADERS_TTL:
        return _ce["data"]

    date_sql, date_params = meta_date_filter(meta_id, days)
    search_sql   = "AND (m.display_name ILIKE %s OR s.player_name ILIKE %s)" if search else ""
    search_param = ['%' + search + '%', '%' + search + '%'] if search else []

    rows = db.fetchall(f"""
        WITH mapped AS (
            SELECT
                -- If identity map has been bootstrapped, use identity UUID.
                -- Otherwise fall back to normalized player name so multiple
                -- per-tournament IDs for the same person aggregate correctly.
                COALESCE(
                    m.identity_id::TEXT,
                    LOWER(TRIM(s.player_name))
                ) AS identity_id,
                COALESCE(m.display_name, s.player_name) AS display_name,
                s.placement,
                s.leader,
                s.base,
                e.id   AS event_id,
                e.date AS event_date,
                e.player_count
            FROM standings s
            JOIN events e ON e.id = s.event_id
            LEFT JOIN player_id_map m ON m.melee_player_id = s.melee_player_id
                AND m.status != 'rejected'
            WHERE s.melee_player_id IS NOT NULL
              AND e.player_count IS NOT NULL
              {date_sql}
              {search_sql}
        ),
        aggregated AS (
            SELECT
                identity_id,
                (ARRAY_AGG(display_name ORDER BY event_date DESC))[1] AS player_name,
                COUNT(DISTINCT event_id)::INT                          AS events_played,
                COUNT(*) FILTER (
                    WHERE placement <= 8
                )::INT                                                 AS top8s,
                COUNT(*) FILTER (WHERE placement = 1)::INT            AS wins,
                (ARRAY_AGG(
                    CASE WHEN leader IS NOT NULL
                         THEN leader || COALESCE(' / ' || base, '') END
                    ORDER BY event_date DESC
                ) FILTER (WHERE leader IS NOT NULL))[1]               AS last_deck,
                MAX(event_date)                                        AS last_played
            FROM mapped
            GROUP BY identity_id
        )
        SELECT
            a.identity_id,
            a.player_name,
            a.events_played,
            a.top8s,
            a.wins,
            a.last_deck,
            a.last_played,
            pi.hri_rating,
            pi.hri_rd,
            pi.melee_username AS hri_username
        FROM aggregated a
        LEFT JOIN player_identities pi ON pi.id::TEXT = a.identity_id
        ORDER BY a.wins DESC, a.top8s DESC, a.events_played DESC
        LIMIT %s OFFSET %s
    """, date_params + search_param + [limit, offset])

    total = db.fetchone(f"""
        SELECT COUNT(DISTINCT COALESCE(m.identity_id::TEXT, LOWER(TRIM(s.player_name)))) AS total
        FROM standings s
        JOIN events e ON e.id = s.event_id
        LEFT JOIN player_id_map m ON m.melee_player_id = s.melee_player_id
            AND m.status != 'rejected'
        WHERE s.melee_player_id IS NOT NULL
          AND e.player_count IS NOT NULL
          {date_sql}
          AND (%s IS NULL OR m.display_name ILIKE %s OR s.player_name ILIKE %s)
    """, date_params + [search, '%' + search + '%' if search else None, '%' + search + '%' if search else None])

    out = {"players": rows, "total": total["total"] if total else 0}
    _players_cache[_ck] = {"ts": _time.time(), "data": out}
    return out


@app.get("/api/players/{identity_id}")
def player_detail(
    identity_id: str,
    meta_id:     Optional[str] = Query(None),
    days:        Optional[int]  = Query(None),
):
    """Full event history for a player identity (may span multiple melee IDs)."""
    date_sql, date_params = meta_date_filter(meta_id, days)

    rows = db.fetchall(f"""
        SELECT
            e.id          AS event_id,
            e.name        AS event_name,
            e.date        AS event_date,
            e.player_count,
            e.melee_url,
            s.placement,
            s.player_name,
            s.melee_player_id,
            s.leader,
            s.base,
            s.decklist_url,
            s.match_wins,
            s.match_losses,
            8 AS top8_threshold
        FROM standings s
        JOIN events e ON e.id = s.event_id
        LEFT JOIN player_id_map m ON m.melee_player_id = s.melee_player_id
        WHERE COALESCE(m.identity_id::TEXT, LOWER(TRIM(s.player_name))) = %s
          AND COALESCE(m.status, 'confirmed') != 'rejected'
          AND e.player_count IS NOT NULL
          {date_sql}
        ORDER BY e.date DESC, e.id DESC
    """, [identity_id] + date_params)

    if not rows:
        raise HTTPException(status_code=404, detail="Player not found")

    return rows


# ── Player identity admin endpoints ──────────────────────────────────────────

@app.get("/api/admin/player-merges")
def player_merge_suggestions(
    status: Optional[str] = Query('review'),
):
    """Get pending merge suggestions for admin review."""
    rows = db.fetchall("""
        SELECT
            pi.id            AS identity_id,
            pi.display_name,
            ARRAY_AGG(m.melee_player_id ORDER BY m.melee_player_id) AS melee_ids,
            ARRAY_AGG(m.confidence ORDER BY m.melee_player_id)       AS confidences,
            ARRAY_AGG(m.display_name ORDER BY m.melee_player_id)     AS names,
            -- Events per melee ID for context
            ARRAY_AGG(
                (SELECT COUNT(*) FROM standings s WHERE s.melee_player_id = m.melee_player_id)::INT
                ORDER BY m.melee_player_id
            ) AS event_counts
        FROM player_identities pi
        JOIN player_id_map m ON m.identity_id = pi.id
        WHERE (%s IS NULL OR m.status = %s)
        GROUP BY pi.id, pi.display_name
        HAVING COUNT(*) > 1
        ORDER BY pi.display_name
    """, [status, status])
    return rows


@app.post("/api/admin/player-merges/confirm")
def confirm_merge(body: dict):
    """Confirm a merge: set all melee_ids to point to identity_id with status=confirmed."""
    identity_id = body.get('identity_id')
    melee_ids   = body.get('melee_ids', [])
    if not identity_id or not melee_ids:
        raise HTTPException(status_code=400, detail="identity_id and melee_ids required")
    for mid in melee_ids:
        db.execute("""
            UPDATE player_id_map SET status='confirmed', confidence='manual'
            WHERE melee_player_id = %s AND identity_id = %s
        """, (mid, identity_id))
    return {"ok": True}


@app.post("/api/admin/player-merges/reject")
def reject_merge(body: dict):
    """Reject a merge: split the melee_id off into its own new identity."""
    melee_id = body.get('melee_id')
    name     = body.get('display_name', 'Unknown')
    if not melee_id:
        raise HTTPException(status_code=400, detail="melee_id required")
    # Create new identity for this ID
    new_id = db.fetchone(
        "INSERT INTO player_identities (display_name) VALUES (%s) RETURNING id",
        (name,)
    )['id']
    db.execute("""
        UPDATE player_id_map SET identity_id=%s, status='rejected', confidence='manual'
        WHERE melee_player_id = %s
    """, (new_id, melee_id))
    return {"ok": True, "new_identity_id": str(new_id)}


@app.post("/api/admin/player-merges/manual-merge")
def manual_merge(body: dict):
    """Manually merge two identity IDs into one (keeping the first as canonical)."""
    keep_id    = body.get('keep_identity_id')
    discard_id = body.get('discard_identity_id')
    if not keep_id or not discard_id:
        raise HTTPException(status_code=400, detail="keep_identity_id and discard_identity_id required")
    db.execute(
        "UPDATE player_id_map SET identity_id=%s, confidence='manual', status='confirmed' WHERE identity_id=%s",
        (keep_id, discard_id)
    )
    db.execute("DELETE FROM player_identities WHERE id=%s", (discard_id,))
    return {"ok": True}


# =============================================================================
#  DECK CHECK — compare a decklist to what wins with its leader+base
# =============================================================================

@app.post("/api/deck/suggest")
def deck_suggest(body: dict):
    """
    body: {"deck": "<swudb/swuforge link | swudb-format JSON | text list>", "meta_id": optional}
    Returns structure vs. archetype ranges, card adds/cuts, and notes.
    See scraper/deck_insights.py for how the underlying stats are built.
    """
    from scraper import deck_insights as di
    raw = body.get("deck")
    if isinstance(raw, dict):
        raw = json.dumps(raw)
    try:
        parsed = di.parse_any(raw or "")
    except LookupError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except (ValueError, json.JSONDecodeError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not parsed["leader"] or not parsed["base"]:
        raise HTTPException(status_code=400, detail="Couldn't find a leader and base in that list")
    if not parsed["main"]:
        raise HTTPException(status_code=400, detail="No main-deck cards recognized")
    try:
        out = di.suggest(parsed["main"], parsed["leader"], parsed["base"], body.get("meta_id"),
                         side=parsed.get("side"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    out["deck_name"] = parsed.get("name")
    out["unrecognized"] = parsed["unknown"]
    return out


@app.get("/api/debug/images")
def debug_images():
    """Quick check: how many cards have image URLs populated."""
    r = db.fetchone("""
        SELECT
            COUNT(*) FILTER (WHERE front_image_url IS NOT NULL) AS with_images,
            COUNT(*) FILTER (WHERE front_image_url IS NULL)     AS without_images,
            COUNT(*)                                             AS total,
            MIN(synced_at)                                       AS oldest_sync,
            MAX(synced_at)                                       AS newest_sync
        FROM cards
        WHERE variant_type = 'Standard'
    """)
    sample = db.fetchall("""
        SELECT name, front_image_url
        FROM cards WHERE variant_type = 'Standard' AND is_leader = true
        ORDER BY name LIMIT 5
    """)
    return {"stats": r, "leader_sample": sample}


# =============================================================================
#  SYNC STATUS
# =============================================================================

@app.get("/api/sync/status")
def sync_status():
    """Reports when each swuapi resource was last synced."""
    return db.fetchall("SELECT resource, synced_at, record_count FROM sync_state ORDER BY resource")


# ── Sealed League ─────────────────────────────────────────────────────────────
# Card pool formula: 6 starting packs + 1 pack per session + 1 pack per match loss.
# Each pack = 16 cards.

@app.get("/api/sealed-league/summary")
def sealed_league_summary():
    """Aggregate standings for the local sealed league."""
    sess_row = db.fetchone(
        "SELECT COUNT(*)::INT AS cnt, MAX(session_date) AS last_date FROM sealed_league_sessions"
    )
    session_count = sess_row["cnt"] if sess_row else 0

    players = db.fetchall("""
        WITH per_session AS (
            SELECT
                p.id AS player_id,
                s.id AS session_id,
                GREATEST(0,
                    SUM(CASE
                        WHEN m.player1_id = p.id AND m.player1_game_wins < m.player2_game_wins THEN 1
                        WHEN m.player2_id = p.id AND m.player2_game_wins < m.player1_game_wins THEN 1
                        ELSE 0 END)::INT - 1
                ) AS sess_bonus
            FROM sealed_league_players p
            CROSS JOIN sealed_league_sessions s
            LEFT JOIN sealed_league_matches m
                ON m.session_id = s.id AND (m.player1_id = p.id OR m.player2_id = p.id)
            GROUP BY p.id, s.id
        ),
        bonus AS (
            SELECT player_id, COALESCE(SUM(sess_bonus), 0)::INT AS bonus_packs
            FROM per_session GROUP BY player_id
        ),
        sessions_played AS (
            SELECT p.id AS player_id, COUNT(DISTINCT m.session_id)::INT AS sessions
            FROM sealed_league_players p
            LEFT JOIN sealed_league_matches m ON m.player1_id = p.id OR m.player2_id = p.id
            GROUP BY p.id
        ),
        last_played AS (
            SELECT p.id AS player_id, MAX(s.session_date) AS last_played
            FROM sealed_league_players p
            JOIN sealed_league_matches m ON m.player1_id = p.id OR m.player2_id = p.id
            JOIN sealed_league_sessions s ON s.id = m.session_id
            GROUP BY p.id
        ),
        pm AS (
            SELECT
                p.id, p.name, p.is_active,
                COALESCE(SUM(CASE
                    WHEN m.player1_id = p.id AND m.player1_game_wins > m.player2_game_wins THEN 1
                    WHEN m.player2_id = p.id AND m.player2_game_wins > m.player1_game_wins THEN 1
                    ELSE 0 END)::INT, 0) AS match_wins,
                COALESCE(SUM(CASE
                    WHEN m.player1_game_wins = m.player2_game_wins THEN 1
                    ELSE 0 END)::INT, 0) AS match_draws,
                COALESCE(SUM(CASE
                    WHEN m.player1_id = p.id AND m.player1_game_wins < m.player2_game_wins THEN 1
                    WHEN m.player2_id = p.id AND m.player2_game_wins < m.player1_game_wins THEN 1
                    ELSE 0 END)::INT, 0) AS match_losses,
                COALESCE(SUM(CASE
                    WHEN m.player1_id = p.id THEN m.player1_game_wins
                    WHEN m.player2_id = p.id THEN m.player2_game_wins
                    ELSE 0 END)::INT, 0) AS game_wins,
                COALESCE(SUM(m.game_draws)::INT, 0)
                  + COALESCE(SUM(CASE WHEN m.player1_game_wins = m.player2_game_wins THEN 1 ELSE 0 END)::INT, 0)
                  AS game_draws,
                COALESCE(SUM(CASE
                    WHEN m.player1_id = p.id THEN m.player2_game_wins
                    WHEN m.player2_id = p.id THEN m.player1_game_wins
                    ELSE 0 END)::INT, 0) AS game_losses
            FROM sealed_league_players p
            LEFT JOIN sealed_league_matches m ON m.player1_id = p.id OR m.player2_id = p.id
            GROUP BY p.id, p.name
        )
        SELECT pm.id, pm.name, pm.is_active, pm.match_wins, pm.match_draws, pm.match_losses,
               pm.game_wins, pm.game_draws, pm.game_losses,
               (6 + %s + b.bonus_packs)      AS total_packs,
               (6 + %s + b.bonus_packs) * 16 AS total_cards,
               sp.sessions AS sessions_played,
               (pm.match_wins * 3 + pm.match_draws + pm.match_losses)::NUMERIC AS total_points,
               ROUND((pm.match_wins * 3.0 + pm.match_draws + pm.match_losses)
                   / NULLIF(sp.sessions, 0), 2) AS norm_points,
               lp.last_played
        FROM pm
        JOIN bonus b            ON b.player_id  = pm.id
        JOIN sessions_played sp ON sp.player_id = pm.id
        LEFT JOIN last_played lp ON lp.player_id = pm.id
        WHERE pm.name != 'BYE'
        ORDER BY total_points DESC NULLS LAST, norm_points DESC NULLS LAST
    """, [session_count, session_count])

    return {
        "players": [{**dict(r), "last_played": str(r["last_played"]) if r["last_played"] else None} for r in players],
        "sessions_completed": session_count,
        "last_session_date": str(sess_row["last_date"]) if sess_row and sess_row["last_date"] else None,
    }


@app.get("/api/sealed-league/sessions")
def sealed_league_sessions_detail():
    """Per-session breakdown for the sealed league weekly tracker."""
    sessions = db.fetchall(
        "SELECT id, session_number, session_date, notes FROM sealed_league_sessions ORDER BY session_number"
    )
    players = db.fetchall("SELECT id, name FROM sealed_league_players WHERE name != 'BYE' ORDER BY name")

    if not players:
        return {"sessions": [], "players": []}

    all_matches = db.fetchall("""
        SELECT m.id, m.session_id, m.player1_id, m.player2_id,
               m.player1_game_wins, m.player2_game_wins, m.game_draws,
               r.round_number
        FROM sealed_league_matches m
        LEFT JOIN sealed_league_match_rounds r ON r.match_id = m.id
        ORDER BY m.session_id, COALESCE(r.round_number, 999), m.id
    """)

    cumulative_bonus = {p["id"]: 0 for p in players}
    result = []

    for i, sess in enumerate(sessions):
        sess_matches = [m for m in all_matches if m["session_id"] == sess["id"]]

        sess_player_ids = {m["player1_id"] for m in sess_matches} | {m["player2_id"] for m in sess_matches}

        player_stats = []
        for p in players:
            pid = p["id"]
            if pid not in sess_player_ids:
                continue
            pm  = [m for m in sess_matches if m["player1_id"] == pid or m["player2_id"] == pid]

            mw = sum(1 for m in pm if
                     (m["player1_id"] == pid and m["player1_game_wins"] > m["player2_game_wins"]) or
                     (m["player2_id"] == pid and m["player2_game_wins"] > m["player1_game_wins"]))
            md = sum(1 for m in pm if m["player1_game_wins"] == m["player2_game_wins"])
            ml = sum(1 for m in pm if
                     (m["player1_id"] == pid and m["player1_game_wins"] < m["player2_game_wins"]) or
                     (m["player2_id"] == pid and m["player2_game_wins"] < m["player1_game_wins"]))
            gw = sum(m["player1_game_wins"] if m["player1_id"] == pid else m["player2_game_wins"] for m in pm)
            gd = sum(m["game_draws"] for m in pm) + md
            gl = sum(m["player2_game_wins"] if m["player1_id"] == pid else m["player1_game_wins"] for m in pm)

            cumulative_bonus[pid] += max(0, ml - 1)
            total_packs = 6 + (i + 1) + cumulative_bonus[pid]

            player_stats.append({
                "player_id":    pid,
                "player_name":  p["name"],
                "match_wins":   mw,
                "match_draws":  md,
                "match_losses": ml,
                "game_wins":    gw,
                "game_draws":   gd,
                "game_losses":  gl,
                "total_packs":  total_packs,
                "total_cards":  total_packs * 16,
            })

        match_details = []
        for m in sess_matches:
            p1name = next((p["name"] for p in players if p["id"] == m["player1_id"]), "?")
            p2name = next((p["name"] for p in players if p["id"] == m["player2_id"]), "?")
            gd = m["game_draws"] or 0
            score = f"{m['player1_game_wins']}-{gd}-{m['player2_game_wins']}" if gd else f"{m['player1_game_wins']}-{m['player2_game_wins']}"
            match_details.append({
                "id":           m["id"],
                "player1":      p1name,
                "player2":      p2name,
                "score":        score,
                "round_number": m.get("round_number"),
            })

        result.append({
            "id":             sess["id"],
            "session_number": sess["session_number"],
            "session_date":   str(sess["session_date"]),
            "notes":          sess.get("notes"),
            "players":        player_stats,
            "matches":        match_details,
        })

    return {
        "sessions": result,
        "players":  [{"id": p["id"], "name": p["name"]} for p in players],
    }


@app.get("/api/sealed-league/players")
def get_sealed_league_players():
    return db.fetchall("SELECT id, name, is_active FROM sealed_league_players ORDER BY name")


@app.patch("/api/sealed-league/players/{player_id}")
def patch_sealed_league_player(player_id: int, body: dict):
    is_active = body.get("is_active")
    if is_active is None:
        raise HTTPException(400, "is_active required")
    db.execute(
        "UPDATE sealed_league_players SET is_active = %s WHERE id = %s",
        [bool(is_active), player_id]
    )
    return {"ok": True}


@app.get("/api/sealed-league/players/{player_id}/matchups")
def sealed_league_player_matchups(player_id: int):
    rows = db.fetchall("""
        WITH player_matches AS (
            SELECT
                m.*,
                CASE WHEN m.player1_id = %(pid)s THEN m.player2_id ELSE m.player1_id END AS opp_id,
                CASE WHEN m.player1_id = %(pid)s AND m.player1_game_wins > m.player2_game_wins THEN 1
                     WHEN m.player2_id = %(pid)s AND m.player2_game_wins > m.player1_game_wins THEN 1
                     ELSE 0 END AS is_win,
                CASE WHEN m.player1_game_wins = m.player2_game_wins THEN 1 ELSE 0 END AS is_draw,
                CASE WHEN m.player1_id = %(pid)s AND m.player1_game_wins < m.player2_game_wins THEN 1
                     WHEN m.player2_id = %(pid)s AND m.player2_game_wins < m.player1_game_wins THEN 1
                     ELSE 0 END AS is_loss,
                CASE WHEN m.player1_id = %(pid)s THEN m.player1_game_wins ELSE m.player2_game_wins END AS my_gw,
                CASE WHEN m.player1_id = %(pid)s THEN m.player2_game_wins ELSE m.player1_game_wins END AS opp_gw
            FROM sealed_league_matches m
            WHERE m.player1_id = %(pid)s OR m.player2_id = %(pid)s
        )
        SELECT
            opp.id   AS opponent_id,
            opp.name AS opponent_name,
            COUNT(*)::INT          AS total_matches,
            SUM(pm.is_win)::INT    AS match_wins,
            SUM(pm.is_draw)::INT   AS match_draws,
            SUM(pm.is_loss)::INT   AS match_losses,
            SUM(pm.my_gw)::INT     AS game_wins,
            SUM(pm.game_draws)::INT AS game_draws,
            SUM(pm.opp_gw)::INT    AS game_losses
        FROM player_matches pm
        JOIN sealed_league_players opp ON opp.id = pm.opp_id
        WHERE opp.name != 'BYE'
        GROUP BY opp.id, opp.name
        ORDER BY total_matches DESC, match_wins DESC
    """, {"pid": player_id})
    return [dict(r) for r in rows]


@app.post("/api/sealed-league/players")
def add_sealed_league_player(body: dict):
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "name required")
    db.execute(
        "INSERT INTO sealed_league_players (name) VALUES (%s) ON CONFLICT (name) DO NOTHING",
        [name]
    )
    row = db.fetchone("SELECT id FROM sealed_league_players WHERE name = %s", [name])
    return {"ok": True, "id": row["id"] if row else None}


@app.post("/api/sealed-league/sessions")
def add_sealed_league_session(body: dict):
    session_number = body.get("session_number")
    session_date   = body.get("session_date")
    notes          = body.get("notes")
    if not session_number or not session_date:
        raise HTTPException(400, "session_number and session_date required")
    db.execute(
        "INSERT INTO sealed_league_sessions (session_number, session_date, notes) VALUES (%s, %s, %s)",
        [session_number, session_date, notes]
    )
    return {"ok": True}


@app.post("/api/sealed-league/matches")
def add_sealed_league_match(body: dict):
    session_id = body.get("session_id")
    p1_id      = body.get("player1_id")
    p2_id      = body.get("player2_id")
    p1gw       = int(body.get("player1_game_wins", 0))
    p2gw       = int(body.get("player2_game_wins", 0))
    gdraw      = int(body.get("game_draws", 0))
    if not all([session_id, p1_id, p2_id]):
        raise HTTPException(400, "session_id, player1_id, player2_id required")
    if p1_id == p2_id:
        raise HTTPException(400, "players must be different")
    db.execute(
        """INSERT INTO sealed_league_matches
           (session_id, player1_id, player2_id, player1_game_wins, player2_game_wins, game_draws)
           VALUES (%s, %s, %s, %s, %s, %s)""",
        [session_id, p1_id, p2_id, p1gw, p2gw, gdraw]
    )
    return {"ok": True}


@app.delete("/api/sealed-league/matches/{match_id}")
def delete_sealed_league_match(match_id: int):
    db.execute("DELETE FROM sealed_league_matches WHERE id = %s", [match_id])
    return {"ok": True}


@app.post("/api/sealed-league/import-melee")
def import_sealed_league_melee(body: dict):
    """
    Pull match results from a melee.gg tournament and insert them into the sealed league.
    body: { melee_id, session_id (optional), session_date (optional) }
    If session_id is omitted a new session is created automatically.
    Player names are auto-created if they don't already exist.
    """
    from scraper.melee import melee_tournament_rounds, melee_round_matches
    import datetime as _dt

    melee_id     = str(body.get("melee_id", "")).strip()
    session_id   = body.get("session_id")
    session_date = body.get("session_date")

    if not melee_id:
        raise HTTPException(400, "melee_id required")

    try:
        rounds_data = melee_tournament_rounds(melee_id)
    except Exception as e:
        raise HTTPException(502, f"Failed to fetch tournament from melee.gg: {e}")

    pairings_rounds = rounds_data.get("pairings_rounds", [])
    if not pairings_rounds:
        raise HTTPException(404, "No pairings rounds found for this tournament ID")

    # Create session if one wasn't specified
    if not session_id:
        existing = db.fetchall("SELECT session_number FROM sealed_league_sessions ORDER BY session_number")
        next_num = (max(s["session_number"] for s in existing) + 1) if existing else 1
        date_val = rounds_data.get("meta", {}).get("date") or session_date or str(_dt.date.today())
        db.execute(
            "INSERT INTO sealed_league_sessions (session_number, session_date, notes) VALUES (%s, %s, %s)",
            [next_num, date_val, f"melee.gg #{melee_id}"]
        )
        session_id = db.fetchone(
            "SELECT id FROM sealed_league_sessions WHERE session_number = %s", [next_num]
        )["id"]

    # Fetch all matches across completed rounds, tagging each with its round number
    all_matches = []
    for round_num, r in enumerate(pairings_rounds, start=1):
        round_matches = melee_round_matches(r["id"], include_byes=True)
        for m in round_matches:
            m["round_number"] = round_num
        all_matches.extend(round_matches)

    if not all_matches:
        raise HTTPException(404, "No match results found in completed rounds")

    def _get_or_create_player(name: str) -> Optional[int]:
        name = name.strip()
        if not name:
            return None
        db.execute(
            "INSERT INTO sealed_league_players (name) VALUES (%s) ON CONFLICT (name) DO NOTHING",
            [name]
        )
        row = db.fetchone("SELECT id FROM sealed_league_players WHERE name = %s", [name])
        return row["id"] if row else None

    imported, skipped = 0, 0
    seen_players: set[int] = set()
    players_touched: list[str] = []

    for m in all_matches:
        p1_id = _get_or_create_player(m["p1_name"])
        p2_id = _get_or_create_player(m["p2_name"])
        if not p1_id or not p2_id:
            skipped += 1
            continue
        for pid, name in [(p1_id, m["p1_name"]), (p2_id, m["p2_name"])]:
            if pid not in seen_players:
                seen_players.add(pid)
                players_touched.append(name)
        try:
            db.execute(
                """INSERT INTO sealed_league_matches
                   (session_id, player1_id, player2_id, player1_game_wins, player2_game_wins, game_draws)
                   VALUES (%s, %s, %s, %s, %s, %s)""",
                [session_id, p1_id, p2_id, m["p1_game_wins"], m["p2_game_wins"], m.get("game_draws") or 0]
            )
            if m.get("round_number"):
                new_id = db.fetchone("SELECT id FROM sealed_league_matches ORDER BY id DESC LIMIT 1")["id"]
                db.execute(
                    "INSERT INTO sealed_league_match_rounds (match_id, round_number) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    [new_id, m["round_number"]]
                )
            imported += 1
        except Exception:
            skipped += 1

    return {
        "ok":         True,
        "session_id": session_id,
        "rounds":     len(pairings_rounds),
        "imported":   imported,
        "skipped":    skipped,
        "players":    players_touched,
    }


# ── HMW League ────────────────────────────────────────────────────────────────
# Scoring: 1 pt for attending a session + 3 pts per match win + 1 pt per match loss + 0 for draw.
# Tables: hmw_league_players, hmw_league_sessions (with melee_url), hmw_league_matches, hmw_league_match_rounds

def _ensure_hmw_tables():
    db.execute("""
        CREATE TABLE IF NOT EXISTS hmw_league_players (
            id        SERIAL PRIMARY KEY,
            name      TEXT NOT NULL UNIQUE,
            is_active BOOLEAN NOT NULL DEFAULT TRUE
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS hmw_league_sessions (
            id             SERIAL PRIMARY KEY,
            session_number INT  NOT NULL UNIQUE,
            session_date   DATE NOT NULL,
            notes          TEXT,
            melee_url      TEXT
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS hmw_league_matches (
            id                SERIAL PRIMARY KEY,
            session_id        INT NOT NULL REFERENCES hmw_league_sessions(id) ON DELETE CASCADE,
            player1_id        INT NOT NULL REFERENCES hmw_league_players(id),
            player2_id        INT NOT NULL REFERENCES hmw_league_players(id),
            player1_game_wins INT NOT NULL DEFAULT 0,
            player2_game_wins INT NOT NULL DEFAULT 0,
            game_draws        INT NOT NULL DEFAULT 0
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS hmw_league_match_rounds (
            id           SERIAL PRIMARY KEY,
            match_id     INT NOT NULL REFERENCES hmw_league_matches(id) ON DELETE CASCADE,
            round_number INT NOT NULL,
            UNIQUE(match_id, round_number)
        )
    """)

try:
    _ensure_hmw_tables()
except Exception as _e:
    print(f"[startup] HMW league table ensure failed: {_e}")


@app.get("/api/hmw-league/summary")
def hmw_league_summary():
    sess_row = db.fetchone(
        "SELECT COUNT(*)::INT AS cnt, MAX(session_date) AS last_date FROM hmw_league_sessions"
    )
    session_count = sess_row["cnt"] if sess_row else 0

    players = db.fetchall("""
        WITH sessions_attended AS (
            SELECT p.id AS player_id, COUNT(DISTINCT m.session_id)::INT AS sessions
            FROM hmw_league_players p
            LEFT JOIN hmw_league_matches m ON m.player1_id = p.id OR m.player2_id = p.id
            GROUP BY p.id
        ),
        last_played AS (
            SELECT p.id AS player_id, MAX(s.session_date) AS last_played
            FROM hmw_league_players p
            JOIN hmw_league_matches m ON m.player1_id = p.id OR m.player2_id = p.id
            JOIN hmw_league_sessions s ON s.id = m.session_id
            GROUP BY p.id
        ),
        pm AS (
            SELECT
                p.id, p.name, p.is_active,
                COALESCE(SUM(CASE
                    WHEN m.player1_id = p.id AND m.player1_game_wins > m.player2_game_wins THEN 1
                    WHEN m.player2_id = p.id AND m.player2_game_wins > m.player1_game_wins THEN 1
                    ELSE 0 END)::INT, 0) AS match_wins,
                COALESCE(SUM(CASE
                    WHEN m.player1_game_wins = m.player2_game_wins THEN 1
                    ELSE 0 END)::INT, 0) AS match_draws,
                COALESCE(SUM(CASE
                    WHEN m.player1_id = p.id AND m.player1_game_wins < m.player2_game_wins THEN 1
                    WHEN m.player2_id = p.id AND m.player2_game_wins < m.player1_game_wins THEN 1
                    ELSE 0 END)::INT, 0) AS match_losses,
                COALESCE(SUM(CASE
                    WHEN m.player1_id = p.id THEN m.player1_game_wins
                    WHEN m.player2_id = p.id THEN m.player2_game_wins
                    ELSE 0 END)::INT, 0) AS game_wins,
                COALESCE(SUM(m.game_draws)::INT, 0)
                  + COALESCE(SUM(CASE WHEN m.player1_game_wins = m.player2_game_wins THEN 1 ELSE 0 END)::INT, 0)
                  AS game_draws,
                COALESCE(SUM(CASE
                    WHEN m.player1_id = p.id THEN m.player2_game_wins
                    WHEN m.player2_id = p.id THEN m.player1_game_wins
                    ELSE 0 END)::INT, 0) AS game_losses
            FROM hmw_league_players p
            LEFT JOIN hmw_league_matches m ON m.player1_id = p.id OR m.player2_id = p.id
            GROUP BY p.id, p.name
        ),
        -- Match-win % per player (floored at 1/3 per DCI rules)
        mwp AS (
            SELECT pm.id AS player_id,
                   GREATEST(
                       COALESCE(pm.match_wins::FLOAT / NULLIF(pm.match_wins + pm.match_draws + pm.match_losses, 0), 0),
                       1.0/3
                   ) AS mw_pct
            FROM pm WHERE pm.name != 'BYE'
        ),
        -- Game-win % per player (floored at 1/3)
        gwp AS (
            SELECT pm.id AS player_id,
                   GREATEST(
                       COALESCE(pm.game_wins::FLOAT / NULLIF(pm.game_wins + pm.game_draws + pm.game_losses, 0), 0),
                       1.0/3
                   ) AS gw_pct
            FROM pm WHERE pm.name != 'BYE'
        ),
        -- Unique opponent pairs (excluding BYE opponents)
        player_opponents AS (
            SELECT DISTINCT
                p.id AS player_id,
                CASE WHEN m.player1_id = p.id THEN m.player2_id ELSE m.player1_id END AS opp_id
            FROM hmw_league_players p
            JOIN hmw_league_matches m ON m.player1_id = p.id OR m.player2_id = p.id
            JOIN hmw_league_players opp ON opp.id = (CASE WHEN m.player1_id = p.id THEN m.player2_id ELSE m.player1_id END)
            WHERE p.name != 'BYE' AND opp.name != 'BYE'
        ),
        -- Opponents' match-win %
        omw AS (
            SELECT po.player_id,
                   ROUND(AVG(mwp.mw_pct)::NUMERIC, 4) AS omw_rate
            FROM player_opponents po
            JOIN mwp ON mwp.player_id = po.opp_id
            GROUP BY po.player_id
        ),
        -- Opponents' game-win %
        ogw AS (
            SELECT po.player_id,
                   ROUND(AVG(gwp.gw_pct)::NUMERIC, 4) AS ogw_rate
            FROM player_opponents po
            JOIN gwp ON gwp.player_id = po.opp_id
            GROUP BY po.player_id
        )
        SELECT pm.id, pm.name, pm.is_active, pm.match_wins, pm.match_draws, pm.match_losses,
               pm.game_wins, pm.game_draws, pm.game_losses,
               sa.sessions AS sessions_attended,
               (COALESCE(sa.sessions, 0) + pm.match_wins * 3 + pm.match_losses)::NUMERIC AS total_points,
               ROUND((COALESCE(sa.sessions, 0) + pm.match_wins * 3.0 + pm.match_losses)
                   / NULLIF(sa.sessions, 0), 2) AS norm_points,
               ROUND(gwp.gw_pct::NUMERIC, 4)            AS gw_pct,
               COALESCE(omw.omw_rate, 0)                AS omw_rate,
               COALESCE(ogw.ogw_rate, 0)                AS ogw_rate,
               lp.last_played
        FROM pm
        JOIN sessions_attended sa ON sa.player_id = pm.id
        LEFT JOIN last_played lp  ON lp.player_id  = pm.id
        LEFT JOIN gwp             ON gwp.player_id  = pm.id
        LEFT JOIN omw             ON omw.player_id  = pm.id
        LEFT JOIN ogw             ON ogw.player_id  = pm.id
        WHERE pm.name != 'BYE'
        ORDER BY total_points DESC NULLS LAST,
                 pm.match_wins DESC NULLS LAST,
                 COALESCE(omw.omw_rate, 0) DESC,
                 COALESCE(gwp.gw_pct, 0) DESC,
                 COALESCE(ogw.ogw_rate, 0) DESC
    """)

    claimed, denied, _packs, _si, next_bounty = _hmw_bounty_map(players)
    player_data = []
    for r in players:
        d = {**dict(r), "last_played": str(r["last_played"]) if r["last_played"] else None}
        d["bounties_claimed"] = claimed.get(r["id"], 0)
        d["bounties_denied"]  = denied.get(r["id"], 0)
        player_data.append(d)

    id_to_name = {p["id"]: p["name"] for p in players}
    return {
        "players": player_data,
        "sessions_completed": session_count,
        "last_session_date": str(sess_row["last_date"]) if sess_row and sess_row["last_date"] else None,
        "current_bounty_ids":   list(next_bounty),
        "current_bounty_names": [id_to_name[pid] for pid in next_bounty if pid in id_to_name],
    }


def _hmw_bounty_map(players_list):
    """
    Iterates sessions in order, tracking who held the bounty each week.

    Returns (claimed, denied, packs, session_info) where:
    - claimed[pid]:  # times that player beat a bounty holder
    - denied[pid]:   # match wins recorded while holding a bounty
    - packs[pid]:    # packs earned (undefeated bounty holder, week 2+)
    - session_info[sid] = {'bounty_ids': set, 'pack_ids': set}

    Week 1 bounty holders: Alec Neukirch, DarthSpyro (hardcoded).
    Week 1 rule: denials still count per win, but no pack for going undefeated.
    """
    WEEK1_BOUNTY = {'Alec Neukirch', 'DarthSpyro'}

    by_name = {p['name']: p['id'] for p in players_list}
    bye_row = db.fetchone("SELECT id FROM hmw_league_players WHERE name = 'BYE'")
    bye_id  = bye_row['id'] if bye_row else None

    sessions = db.fetchall(
        "SELECT id, session_number FROM hmw_league_sessions ORDER BY session_number"
    )
    raw_ms = db.fetchall(
        "SELECT session_id, player1_id, player2_id, player1_game_wins, player2_game_wins "
        "FROM hmw_league_matches ORDER BY session_id, id"
    )

    claimed      = {p['id']: 0 for p in players_list}
    denied       = {p['id']: 0 for p in players_list}
    packs        = {p['id']: 0 for p in players_list}
    cum          = {p['id']: {'pts': 0, 'mw': 0, 'md': 0, 'ml': 0,
                              'gw': 0, 'gl': 0, 'sessions': 0, 'opps': set()}
                   for p in players_list}
    session_info = {}

    current_bounty = {by_name[n] for n in WEEK1_BOUNTY if n in by_name}

    for idx, sess in enumerate(sessions):
        is_week1 = idx == 0
        ms = [m for m in raw_ms if m['session_id'] == sess['id']]
        bye_set = {bye_id} if bye_id else set()
        played = ({m['player1_id'] for m in ms} | {m['player2_id'] for m in ms}) - bye_set

        pack_ids       = set()
        claimed_counts = {}   # pid -> # of bounty holders defeated this session

        # ── Bounty events ────────────────────────────────────────────────────
        for hid in current_bounty:
            if hid not in played:
                continue
            h_ms = [m for m in ms if m['player1_id'] == hid or m['player2_id'] == hid]
            lost = False
            for m in h_ms:
                g1, g2 = m['player1_game_wins'], m['player2_game_wins']
                if m['player1_id'] == hid:
                    if g1 > g2:
                        denied[hid] += 1         # bounty holder won this match
                    elif g2 > g1:
                        lost = True
                        w = m['player2_id']
                        if w not in bye_set and w in claimed:
                            claimed[w] += 1
                            claimed_counts[w] = claimed_counts.get(w, 0) + 1
                else:  # player2_id == hid
                    if g2 > g1:
                        denied[hid] += 1         # bounty holder won this match
                    elif g1 > g2:
                        lost = True
                        w = m['player1_id']
                        if w not in bye_set and w in claimed:
                            claimed[w] += 1
                            claimed_counts[w] = claimed_counts.get(w, 0) + 1
            if not lost and not is_week1:
                packs[hid] += 1
                pack_ids.add(hid)

        session_info[sess['id']] = {
            'bounty_ids':     set(current_bounty),
            'pack_ids':       pack_ids,
            'claimed_counts': claimed_counts,
        }

        # ── Update cumulative stats ──────────────────────────────────────────
        for m in ms:
            p1, p2 = m['player1_id'], m['player2_id']
            g1, g2 = m['player1_game_wins'], m['player2_game_wins']
            if p1 == bye_id or p2 == bye_id:
                continue
            for pid, mg, og, opp in [(p1, g1, g2, p2), (p2, g2, g1, p1)]:
                if pid not in cum:
                    continue
                if   mg > og: cum[pid]['mw'] += 1
                elif og > mg: cum[pid]['ml'] += 1
                else:         cum[pid]['md'] += 1
                cum[pid]['gw'] += mg
                cum[pid]['gl'] += og
                cum[pid]['opps'].add(opp)

        for pid in played:
            if pid in cum:
                cum[pid]['sessions'] += 1
                c = cum[pid]
                c['pts'] = c['sessions'] + c['mw'] * 3 + c['ml']

        # ── Next week's bounty = players who went undefeated this session ──
        undefeated = set()
        for p in players_list:
            pid = p['id']
            if p['name'] == 'BYE' or pid not in played:
                continue
            real_ms = [m for m in ms
                       if (m['player1_id'] == pid or m['player2_id'] == pid)
                       and m['player1_id'] != bye_id and m['player2_id'] != bye_id]
            if not real_ms:
                continue
            lost_any = any(
                (m['player1_id'] == pid and m['player2_game_wins'] > m['player1_game_wins']) or
                (m['player2_id'] == pid and m['player1_game_wins'] > m['player2_game_wins'])
                for m in real_ms
            )
            if not lost_any:
                undefeated.add(pid)
        current_bounty = undefeated

    return claimed, denied, packs, session_info, current_bounty


@app.get("/api/hmw-league/sessions")
def hmw_league_sessions_detail():
    sessions = db.fetchall(
        "SELECT id, session_number, session_date, notes, melee_url FROM hmw_league_sessions ORDER BY session_number"
    )
    players = db.fetchall("SELECT id, name FROM hmw_league_players WHERE name != 'BYE' ORDER BY name")

    if not players:
        return {"sessions": [], "players": []}

    _cl, _dn, _pk, session_info, _nb = _hmw_bounty_map(players)
    id_to_name = {p["id"]: p["name"] for p in players}

    all_matches = db.fetchall("""
        SELECT m.id, m.session_id, m.player1_id, m.player2_id,
               m.player1_game_wins, m.player2_game_wins, m.game_draws,
               r.round_number
        FROM hmw_league_matches m
        LEFT JOIN hmw_league_match_rounds r ON r.match_id = m.id
        ORDER BY m.session_id, COALESCE(r.round_number, 999), m.id
    """)

    result = []
    for sess in sessions:
        sess_matches = [m for m in all_matches if m["session_id"] == sess["id"]]
        sess_player_ids = {m["player1_id"] for m in sess_matches} | {m["player2_id"] for m in sess_matches}
        si = session_info.get(sess["id"], {'bounty_ids': set(), 'pack_ids': set(), 'claimed_counts': {}})
        bounty_ids     = si['bounty_ids']
        pack_ids       = si['pack_ids']
        claimed_counts = si['claimed_counts']

        player_stats = []
        for p in players:
            pid = p["id"]
            if pid not in sess_player_ids:
                continue
            pm = [m for m in sess_matches if m["player1_id"] == pid or m["player2_id"] == pid]

            mw = sum(1 for m in pm if
                     (m["player1_id"] == pid and m["player1_game_wins"] > m["player2_game_wins"]) or
                     (m["player2_id"] == pid and m["player2_game_wins"] > m["player1_game_wins"]))
            md = sum(1 for m in pm if m["player1_game_wins"] == m["player2_game_wins"])
            ml = sum(1 for m in pm if
                     (m["player1_id"] == pid and m["player1_game_wins"] < m["player2_game_wins"]) or
                     (m["player2_id"] == pid and m["player2_game_wins"] < m["player1_game_wins"]))
            gw = sum(m["player1_game_wins"] if m["player1_id"] == pid else m["player2_game_wins"] for m in pm)
            gd = sum(m["game_draws"] for m in pm) + md
            gl = sum(m["player2_game_wins"] if m["player1_id"] == pid else m["player1_game_wins"] for m in pm)
            sess_pts = 1 + mw * 3 + ml  # attendance + wins + losses

            player_stats.append({
                "player_id":    pid,
                "player_name":  p["name"],
                "match_wins":   mw,
                "match_draws":  md,
                "match_losses": ml,
                "game_wins":    gw,
                "game_draws":   gd,
                "game_losses":  gl,
                "session_pts":  sess_pts,
                "had_bounty":   pid in bounty_ids,
                "earned_pack":  pid in pack_ids,
            })

        match_details = []
        for m in sess_matches:
            p1name = id_to_name.get(m["player1_id"], "?")
            p2name = id_to_name.get(m["player2_id"], "?")
            gd = m["game_draws"] or 0
            score = f"{m['player1_game_wins']}-{gd}-{m['player2_game_wins']}" if gd else f"{m['player1_game_wins']}-{m['player2_game_wins']}"
            match_details.append({
                "id":           m["id"],
                "player1":      p1name,
                "player2":      p2name,
                "score":        score,
                "round_number": m.get("round_number"),
            })

        result.append({
            "id":                  sess["id"],
            "session_number":      sess["session_number"],
            "session_date":        str(sess["session_date"]),
            "notes":               sess.get("notes"),
            "melee_url":           sess.get("melee_url"),
            "players":             player_stats,
            "matches":             match_details,
            "bounty_player_names":  [id_to_name[pid] for pid in bounty_ids if pid in id_to_name],
            "pack_player_names":    [id_to_name[pid] for pid in pack_ids   if pid in id_to_name],
            "bounties_claimed":     [{"name": id_to_name[pid], "count": cnt}
                                     for pid, cnt in claimed_counts.items()
                                     if pid in id_to_name],
        })

    return {
        "sessions": result,
        "players":  [{"id": p["id"], "name": p["name"]} for p in players],
    }


@app.get("/api/hmw-league/players")
def get_hmw_league_players():
    return db.fetchall("SELECT id, name, is_active FROM hmw_league_players ORDER BY name")


@app.patch("/api/hmw-league/players/{player_id}")
def patch_hmw_league_player(player_id: int, body: dict):
    is_active = body.get("is_active")
    if is_active is None:
        raise HTTPException(400, "is_active required")
    db.execute(
        "UPDATE hmw_league_players SET is_active = %s WHERE id = %s",
        [bool(is_active), player_id]
    )
    return {"ok": True}


@app.get("/api/hmw-league/players/{player_id}/matchups")
def hmw_league_player_matchups(player_id: int):
    rows = db.fetchall("""
        WITH player_matches AS (
            SELECT
                m.*,
                CASE WHEN m.player1_id = %(pid)s THEN m.player2_id ELSE m.player1_id END AS opp_id,
                CASE WHEN m.player1_id = %(pid)s AND m.player1_game_wins > m.player2_game_wins THEN 1
                     WHEN m.player2_id = %(pid)s AND m.player2_game_wins > m.player1_game_wins THEN 1
                     ELSE 0 END AS is_win,
                CASE WHEN m.player1_game_wins = m.player2_game_wins THEN 1 ELSE 0 END AS is_draw,
                CASE WHEN m.player1_id = %(pid)s AND m.player1_game_wins < m.player2_game_wins THEN 1
                     WHEN m.player2_id = %(pid)s AND m.player2_game_wins < m.player1_game_wins THEN 1
                     ELSE 0 END AS is_loss,
                CASE WHEN m.player1_id = %(pid)s THEN m.player1_game_wins ELSE m.player2_game_wins END AS my_gw,
                CASE WHEN m.player1_id = %(pid)s THEN m.player2_game_wins ELSE m.player1_game_wins END AS opp_gw
            FROM hmw_league_matches m
            WHERE m.player1_id = %(pid)s OR m.player2_id = %(pid)s
        )
        SELECT
            opp.id   AS opponent_id,
            opp.name AS opponent_name,
            COUNT(*)::INT          AS total_matches,
            SUM(pm.is_win)::INT    AS match_wins,
            SUM(pm.is_draw)::INT   AS match_draws,
            SUM(pm.is_loss)::INT   AS match_losses,
            SUM(pm.my_gw)::INT     AS game_wins,
            SUM(pm.game_draws)::INT AS game_draws,
            SUM(pm.opp_gw)::INT    AS game_losses
        FROM player_matches pm
        JOIN hmw_league_players opp ON opp.id = pm.opp_id
        WHERE opp.name != 'BYE'
        GROUP BY opp.id, opp.name
        ORDER BY total_matches DESC, match_wins DESC
    """, {"pid": player_id})
    return [dict(r) for r in rows]


@app.post("/api/hmw-league/players")
def add_hmw_league_player(body: dict):
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "name required")
    db.execute(
        "INSERT INTO hmw_league_players (name) VALUES (%s) ON CONFLICT (name) DO NOTHING",
        [name]
    )
    row = db.fetchone("SELECT id FROM hmw_league_players WHERE name = %s", [name])
    return {"ok": True, "id": row["id"] if row else None}


@app.post("/api/hmw-league/sessions")
def add_hmw_league_session(body: dict):
    session_number = body.get("session_number")
    session_date   = body.get("session_date")
    notes          = body.get("notes")
    melee_url      = body.get("melee_url")
    if not session_number or not session_date:
        raise HTTPException(400, "session_number and session_date required")
    db.execute(
        "INSERT INTO hmw_league_sessions (session_number, session_date, notes, melee_url) VALUES (%s, %s, %s, %s)",
        [session_number, session_date, notes, melee_url]
    )
    return {"ok": True}


@app.patch("/api/hmw-league/sessions/{session_id}")
def patch_hmw_league_session(session_id: int, body: dict):
    melee_url = body.get("melee_url")
    db.execute(
        "UPDATE hmw_league_sessions SET melee_url = %s WHERE id = %s",
        [melee_url, session_id]
    )
    return {"ok": True}


@app.post("/api/hmw-league/matches")
def add_hmw_league_match(body: dict):
    session_id = body.get("session_id")
    p1_id      = body.get("player1_id")
    p2_id      = body.get("player2_id")
    p1gw       = int(body.get("player1_game_wins", 0))
    p2gw       = int(body.get("player2_game_wins", 0))
    gdraw      = int(body.get("game_draws", 0))
    if not all([session_id, p1_id, p2_id]):
        raise HTTPException(400, "session_id, player1_id, player2_id required")
    if p1_id == p2_id:
        raise HTTPException(400, "players must be different")
    db.execute(
        """INSERT INTO hmw_league_matches
           (session_id, player1_id, player2_id, player1_game_wins, player2_game_wins, game_draws)
           VALUES (%s, %s, %s, %s, %s, %s)""",
        [session_id, p1_id, p2_id, p1gw, p2gw, gdraw]
    )
    return {"ok": True}


@app.delete("/api/hmw-league/matches/{match_id}")
def delete_hmw_league_match(match_id: int):
    db.execute("DELETE FROM hmw_league_matches WHERE id = %s", [match_id])
    return {"ok": True}


@app.post("/api/hmw-league/import-melee")
def import_hmw_league_melee(body: dict):
    """
    Pull match results from a melee.gg tournament and insert them into the HMW league.
    body: { melee_id, session_id (optional), session_date (optional) }
    """
    from scraper.melee import melee_tournament_rounds, melee_round_matches
    import datetime as _dt

    melee_id     = str(body.get("melee_id", "")).strip()
    session_id   = body.get("session_id")
    session_date = body.get("session_date")

    if not melee_id:
        raise HTTPException(400, "melee_id required")

    try:
        rounds_data = melee_tournament_rounds(melee_id)
    except Exception as e:
        raise HTTPException(502, f"Failed to fetch tournament from melee.gg: {e}")

    pairings_rounds = rounds_data.get("pairings_rounds", [])
    if not pairings_rounds:
        raise HTTPException(404, "No pairings rounds found for this tournament ID")

    melee_url = f"https://melee.gg/Tournament/View/{melee_id}"

    if not session_id:
        existing = db.fetchall("SELECT session_number FROM hmw_league_sessions ORDER BY session_number")
        next_num = (max(s["session_number"] for s in existing) + 1) if existing else 1
        date_val = rounds_data.get("meta", {}).get("date") or session_date or str(_dt.date.today())
        db.execute(
            "INSERT INTO hmw_league_sessions (session_number, session_date, notes, melee_url) VALUES (%s, %s, %s, %s)",
            [next_num, date_val, f"melee.gg #{melee_id}", melee_url]
        )
        session_id = db.fetchone(
            "SELECT id FROM hmw_league_sessions WHERE session_number = %s", [next_num]
        )["id"]
    else:
        db.execute("UPDATE hmw_league_sessions SET melee_url = %s WHERE id = %s", [melee_url, session_id])

    all_matches = []
    for round_num, r in enumerate(pairings_rounds, start=1):
        round_matches = melee_round_matches(r["id"], include_byes=True)
        for m in round_matches:
            m["round_number"] = round_num
        all_matches.extend(round_matches)

    if not all_matches:
        raise HTTPException(404, "No match results found in completed rounds")

    def _get_or_create_player(name: str) -> Optional[int]:
        name = name.strip()
        if not name:
            return None
        db.execute(
            "INSERT INTO hmw_league_players (name) VALUES (%s) ON CONFLICT (name) DO NOTHING",
            [name]
        )
        row = db.fetchone("SELECT id FROM hmw_league_players WHERE name = %s", [name])
        return row["id"] if row else None

    imported, skipped = 0, 0
    seen_players: set[int] = set()
    players_touched: list[str] = []

    for m in all_matches:
        p1_id = _get_or_create_player(m["p1_name"])
        p2_id = _get_or_create_player(m["p2_name"])
        if not p1_id or not p2_id:
            skipped += 1
            continue
        for pid, name in [(p1_id, m["p1_name"]), (p2_id, m["p2_name"])]:
            if pid not in seen_players:
                seen_players.add(pid)
                players_touched.append(name)
        try:
            db.execute(
                """INSERT INTO hmw_league_matches
                   (session_id, player1_id, player2_id, player1_game_wins, player2_game_wins, game_draws)
                   VALUES (%s, %s, %s, %s, %s, %s)""",
                [session_id, p1_id, p2_id, m["p1_game_wins"], m["p2_game_wins"], m.get("game_draws") or 0]
            )
            if m.get("round_number"):
                new_id = db.fetchone("SELECT id FROM hmw_league_matches ORDER BY id DESC LIMIT 1")["id"]
                db.execute(
                    "INSERT INTO hmw_league_match_rounds (match_id, round_number) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    [new_id, m["round_number"]]
                )
            imported += 1
        except Exception:
            skipped += 1

    return {
        "ok":         True,
        "session_id": session_id,
        "rounds":     len(pairings_rounds),
        "imported":   imported,
        "skipped":    skipped,
        "players":    players_touched,
    }


# ── Karabast (swustats.net matchup data) ─────────────────────────────────────

# =============================================================================
#  SWUFORGE TEAM BATTLE LOG  —  W/L by pilot → deck → opponent deck
# =============================================================================

@app.get("/api/swuforge/stats")
def swuforge_stats(
    days: Optional[int] = Query(None, ge=1, le=3650, description="Only games from the last N days"),
    since: Optional[datetime] = Query(None, description="Only games at/after this ISO timestamp (include a timezone, e.g. 2026-12-12T09:00:00-06:00)"),
):
    """Team battle-log record (games) grouped pilot → piloted deck → opponent deck.
    A deck is leader + swuforge base label (e.g. '30HP Vigilance')."""
    where, params = "result IN ('win', 'loss')", []
    if days:
        where += " AND played_at >= now() - %s * INTERVAL '1 day'"
        params.append(int(days))
    if since:
        where += " AND played_at >= %s"
        params.append(since)
    rows = db.fetchall(f"""
        SELECT pilot_name,
               COALESCE(my_leader_title, my_leader, '?')   AS my_leader,
               COALESCE(my_base_label, my_base_title, '?') AS my_base,
               COALESCE(opp_leader_title, opp_leader, '?') AS opp_leader,
               COALESCE(opp_base_label, opp_base_title, '?') AS opp_base,
               COUNT(*) FILTER (WHERE result = 'win')::INT  AS wins,
               COUNT(*) FILTER (WHERE result = 'loss')::INT AS losses,
               MAX(played_at) AS last_played,
               ARRAY_REMOVE(ARRAY_AGG(DISTINCT deck_name), NULL) AS deck_names
        FROM team_battle_log
        WHERE {where}
        GROUP BY 1, 2, 3, 4, 5
    """, params)

    def node(**kw):
        return {**kw, "wins": 0, "losses": 0, "last_played": None, "children": {}}

    def add(n, r):
        n["wins"] += r["wins"]; n["losses"] += r["losses"]
        if r["last_played"] and (n["last_played"] is None or r["last_played"] > n["last_played"]):
            n["last_played"] = r["last_played"]

    pilots: dict = {}
    total = node(name="Team")
    for r in rows:
        pn = pilots.setdefault(r["pilot_name"] or "?", node(name=r["pilot_name"] or "?"))
        dk = (r["my_leader"], r["my_base"])
        dn = pn["children"].setdefault(dk, node(leader=r["my_leader"], base=r["my_base"], deck_names=set()))
        dn["deck_names"].update(r["deck_names"] or [])
        ok = (r["opp_leader"], r["opp_base"])
        on = dn["children"].setdefault(ok, node(leader=r["opp_leader"], base=r["opp_base"]))
        for n in (total, pn, dn, on):
            add(n, r)

    def finish(n):
        g = n["wins"] + n["losses"]
        n["games"] = g
        n["win_rate"] = round(n["wins"] / g, 4) if g else None
        if isinstance(n.get("deck_names"), set):
            n["deck_names"] = sorted(n["deck_names"])
        kids = [finish(c) for c in n.pop("children").values()]
        if kids:
            n["children"] = sorted(kids, key=lambda c: (-c["games"], -(c["win_rate"] or 0)))
        return n

    # Pilots alphabetical; decks and opponents stay sorted by games played
    pilot_list = sorted((finish(p) for p in pilots.values()), key=lambda c: c["name"].casefold())
    finish(total)
    return {"total": total, "pilots": pilot_list}


@app.get("/api/karabast/leaders")
def karabast_leaders(min_matches: int = Query(1)):
    _ce = _karabast_cache.get(min_matches)
    if _ce and _time.time() < _ce["ts"] + _LEADERS_TTL:
        return _ce["data"]
    rows = db.fetchall("""
        SELECT leader_id, base_id, leader_name, base_name,
               SUM(num_wins)::int  AS total_wins,
               SUM(num_plays)::int AS total_plays
        FROM swustats_matchup_view
        WHERE week_num = 0 AND leader_name IS NOT NULL
          AND EXISTS (
              SELECT 1 FROM cards c
              WHERE c.is_leader = true
                AND c.variant_type = 'Standard'
                AND c.set_code = ANY(ARRAY['LAW','JTL','LOF','SEC'])
                AND c.name ILIKE SPLIT_PART(leader_name, ',', 1)
                AND (
                    SPLIT_PART(leader_name, ',', 2) = ''
                    OR c.subtitle ILIKE LTRIM(SPLIT_PART(leader_name, ',', 2))
                )
          )
        GROUP BY leader_id, base_id, leader_name, base_name
        HAVING SUM(num_plays) >= %s
        ORDER BY SUM(num_wins)::float / SUM(num_plays) DESC
    """, (min_matches,))
    if not rows:
        return []
    total_wins  = sum(r["total_wins"]  for r in rows)
    total_plays = sum(r["total_plays"] for r in rows)
    avg_mwr = total_wins / total_plays if total_plays else 0.5
    result = [
        {
            **r,
            "mwr":       round(r["total_wins"] / r["total_plays"], 4),
            "mwr_ratio": round(r["total_wins"] / r["total_plays"] / avg_mwr, 4),
        }
        for r in rows
    ]
    _karabast_cache[min_matches] = {"ts": _time.time(), "data": result}
    return result


@app.get("/api/sealed/confirm-data")
def sealed_confirm_data():
    import difflib
    EVENT_MELEE_ID = "421058"

    event = db.fetchone("SELECT id FROM events WHERE melee_id = %s", (EVENT_MELEE_ID,))
    if not event:
        return {"event_id": None, "melee_players": [], "pools": []}
    event_id = event["id"]

    melee_players = db.fetchall(
        "SELECT melee_player_id, player_name, placement FROM standings WHERE event_id=%s ORDER BY placement",
        (event_id,)
    )

    pools = db.fetchall(
        "SELECT id, scan_page, table_num, player_first_name, player_last_name, "
        "player_swu_id, melee_player_id, confirmed_leader FROM sealed_pools ORDER BY scan_page"
    )

    # Leaders per pool: all section='leader' rows, ordered best-guess first
    all_leaders = db.fetchall(
        "SELECT pool_id, card_name, pool_count, played_count "
        "FROM sealed_pool_cards WHERE section='leader' "
        "ORDER BY pool_id, pool_count DESC NULLS LAST, played_count DESC, card_name"
    )
    leaders_by_pool = {}
    for ldr in all_leaders:
        leaders_by_pool.setdefault(ldr["pool_id"], []).append(ldr)

    # Auto-leader: DISTINCT ON tiebreaker (pool_count DESC then played_count DESC)
    auto_rows = db.fetchall(
        "SELECT DISTINCT ON (pool_id) pool_id, card_name "
        "FROM sealed_pool_cards WHERE section='leader' AND played_count > 0 "
        "ORDER BY pool_id, pool_count DESC NULLS LAST, played_count DESC, card_name"
    )
    auto_leader_map = {r["pool_id"]: r["card_name"] for r in auto_rows}

    # QC stats per pool
    qc_rows = db.fetchall("""
        SELECT pool_id,
            SUM(pool_count)                                                       AS total_pool,
            SUM(CASE WHEN section='leader'  AND played_count > 0 THEN 1 ELSE 0 END) AS played_leaders,
            SUM(CASE WHEN section='base'    AND played_count > 0 THEN 1 ELSE 0 END) AS played_bases,
            SUM(CASE WHEN section NOT IN ('leader','base') THEN played_count ELSE 0 END) AS deck_cards
        FROM sealed_pool_cards
        GROUP BY pool_id
    """)
    qc_by_pool = {r["pool_id"]: r for r in qc_rows}

    def norm(s):
        return re.sub(r"[^a-z0-9]", "", (s or "").lower())

    melee_norm = [(p["melee_player_id"], p["player_name"], norm(p["player_name"])) for p in melee_players]

    assigned = {p["melee_player_id"] for p in pools if p["melee_player_id"]}

    result_pools = []
    for p in pools:
        full = f"{p['player_first_name'] or ''} {p['player_last_name'] or ''}".strip()
        full_norm = norm(full)
        scores = sorted(
            [(difflib.SequenceMatcher(None, full_norm, mn).ratio(), mid, mname)
             for mid, mname, mn in melee_norm],
            reverse=True
        )
        guess_id, guess_name, guess_score = scores[0][1], scores[0][2], scores[0][0]
        pool_leaders = leaders_by_pool.get(p["id"], [])
        auto_ldr = auto_leader_map.get(p["id"])
        # Is it ambiguous? Multiple candidates with pool_count > 0
        has_pool = [l for l in pool_leaders if (l["pool_count"] or 0) > 0 and (l["played_count"] or 0) > 0]
        ambiguous = len(has_pool) > 1

        qc = qc_by_pool.get(p["id"], {})
        total_pool   = int(qc.get("total_pool")   or 0)
        pl_leaders   = int(qc.get("played_leaders") or 0)
        pl_bases     = int(qc.get("played_bases")   or 0)
        deck_cards   = int(qc.get("deck_cards")     or 0)
        qc_issues = []
        if pl_leaders != 1:  qc_issues.append(f"{pl_leaders} played leaders (expected 1)")
        if pl_bases   != 1:  qc_issues.append(f"{pl_bases} played bases (expected 1)")
        if total_pool != 96: qc_issues.append(f"pool total {total_pool} (expected 96)")
        if deck_cards < 30:  qc_issues.append(f"deck has {deck_cards} cards (min 30)")

        result_pools.append({
            "pool_id":            p["id"],
            "scan_page":          p["scan_page"],
            "table_num":          p["table_num"],
            "ocr_name":           full,
            "swu_id":             p["player_swu_id"],
            "melee_player_id":    p["melee_player_id"],
            "guess_melee_id":     guess_id if not p["melee_player_id"] else None,
            "guess_melee_name":   guess_name if not p["melee_player_id"] else None,
            "guess_score":        round(guess_score, 2) if not p["melee_player_id"] else None,
            "confirmed_leader":   p["confirmed_leader"],
            "auto_leader":        auto_ldr,
            "leader_ambiguous":   ambiguous,
            "leader_candidates":  [{"name": l["card_name"], "pool_count": l["pool_count"], "played_count": l["played_count"]}
                                   for l in pool_leaders],
            "qc": {
                "ok":           len(qc_issues) == 0,
                "issues":       qc_issues,
                "total_pool":   total_pool,
                "played_leaders": pl_leaders,
                "played_bases": pl_bases,
                "deck_cards":   deck_cards,
            },
        })

    return {
        "event_id":      event_id,
        "melee_players": [{"id": p["melee_player_id"], "name": p["player_name"], "placement": p["placement"]} for p in melee_players],
        "assigned":      list(assigned),
        "pools":         result_pools,
    }


@app.post("/api/sealed/confirm")
def sealed_confirm_player(payload: dict):
    pool_id        = int(payload["pool_id"])
    melee_player_id = payload.get("melee_player_id")  # None to clear
    if melee_player_id is not None:
        melee_player_id = int(melee_player_id)
    db.execute(
        "UPDATE sealed_pools SET melee_player_id=%s WHERE id=%s",
        (melee_player_id, pool_id)
    )
    return {"ok": True}


@app.post("/api/sealed/confirm-leader")
def sealed_confirm_leader(payload: dict):
    pool_id = int(payload["pool_id"])
    leader  = payload.get("leader") or None  # None to clear
    db.execute(
        "UPDATE sealed_pools SET confirmed_leader=%s WHERE id=%s",
        (leader, pool_id)
    )
    return {"ok": True}



@app.get("/api/karabast/leader/{leader_id}/{base_id}/matchups")
def karabast_leader_matchups(leader_id: str, base_id: str):
    return db.fetchall("""
        SELECT opponent_leader_id, opponent_leader_name, opponent_base_id,
               num_wins, num_plays,
               ROUND(num_wins::numeric / NULLIF(num_plays, 0), 4) AS mwr
        FROM swustats_matchup_view
        WHERE week_num = 0 AND leader_id = %s AND base_id = %s AND num_plays > 0
        ORDER BY num_plays DESC
    """, (leader_id, base_id))



# =============================================================================
#  GENERATE DECK
# =============================================================================

@app.get("/api/leader/{leader}/generate-deck")
def generate_deck(
    leader:           str,
    base_group:       Optional[str] = Query(None),
    base_label:       Optional[str] = Query(None),
    meta_id:          Optional[str] = Query(None),
    format:           str           = Query("standard"),
    ref_decks:        int           = Query(50, ge=1, le=200, description="Max reference decks to aggregate from"),
    min_decks:        int           = Query(1,               description="Minimum reference decks required"),
    placement_cutoff: Optional[int] = Query(None, ge=1, le=64, description="Only use decklists from top-N finishers (e.g. 8 = top-8 only)"),
    days:             Optional[int] = Query(None),
    decay:            bool          = Query(True),
    min_players: int           = Query(0, description="Only events with more than this many players (Leaders grid uses 32)"),
):
    """
    Generate a starting-point deck estimate for a leader.

    Algorithm:
    1. Find the top N standings (by combined win-rate + placement score) that have decklists.
       When placement_cutoff is set, only standings finishing in that position or better are used.
    2. Aggregate main deck cards from those standings, weighted by deck score.
    3. Build a main deck greedily by card score (inclusion rate × avg copies); target size derived from reference decks.
       Flex cards (< 50% of lists) are re-weighted by their shrunk win-rate
       lift over the leader's whole scoped pool (with vs. without the card).
    4. Build the sideboard the same way (size = reference lists' median).
    5. Return meta context: reference deck count, avg win rate, top opponents by meta share.
    """
    t  = _tnames(format)
    sc = stat_scope(meta_id, days, decay=decay, min_players=min_players)
    # Shared scope: window + PQ+ tier filter (always), decay weight sc.w.
    date_sql, date_params = sc.sql, sc.params

    base_names = _parse_base_group(base_group)
    # Base group filter is world-aware (same buckets as the leader grid).
    base_filter, base_params = _base_group_filter(base_names, base_label)

    swt_join     = ""
    world_filter, world_params = "", []

    # ── Step 1: find top reference standings ─────────────────────────────────
    # Score = 0.5 × match_win_rate + 0.5 × (1 - placement / player_count)
    # When placement_cutoff is set:
    #   • All finishers within the cutoff are used (cap raised to 10 000) to
    #     avoid sampling-bias from cherry-picking the top-N within an already-
    #     restricted pool.
    #   • The PQ+ tier filter is enforced so Store Showdown results don't
    #     pollute top-cut card signals.
    cutoff_filter = "AND s.placement <= %s" if placement_cutoff else ""
    cutoff_params = [placement_cutoff] if placement_cutoff else []
    effective_limit = 10_000 if placement_cutoff else ref_decks

    # The PQ+ tier filter is part of the shared scope (date_sql), always on.
    _tier_sql, _tier_params = "", []
    extra_tier_sql, extra_tier_params = "", []

    ref_rows = db.fetchall(f"""
        SELECT
            s.id                                                       AS standing_id,
            s.match_win_rate,
            s.placement,
            e.player_count,
            s.base,
            (
                COALESCE(s.match_win_rate, 0) * 0.5
                + (1.0 - s.placement::float / NULLIF(e.player_count, 0)) * 0.5
            )                                                          AS deck_score,
            {sc.w}                                                     AS decay_w
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        {swt_join}
        WHERE s.leader = %s
          AND s.has_decklist = TRUE
          AND s.placement IS NOT NULL
          AND e.player_count >= 16
          {date_sql}
          {base_filter}
          {world_filter}
          {cutoff_filter}
          {extra_tier_sql}
        ORDER BY deck_score DESC
        LIMIT %s
    """, [leader, *date_params, *base_params, *world_params, *cutoff_params, *extra_tier_params, effective_limit])

    if len(ref_rows) < min_decks:
        raise HTTPException(
            status_code=404,
            detail=f"Not enough reference decklists ({len(ref_rows)}/{min_decks} required). "
                   "Try a broader meta filter."
        )

    standing_ids   = [r["standing_id"]  for r in ref_rows]
    # Card weight = deck score × time decay (recent strong finishes count most)
    score_by_id    = {r["standing_id"]: float(r["deck_score"]) * float(r["decay_w"]) for r in ref_rows}
    total_score    = sum(score_by_id.values())
    n_ref          = len(ref_rows)
    avg_win_rate   = sum(float(r["match_win_rate"] or 0) for r in ref_rows) / n_ref

    # Most common base across reference decks
    base_counts: dict[str, int] = {}
    for r in ref_rows:
        if r["base"]:
            base_counts[r["base"]] = base_counts.get(r["base"], 0) + 1
    suggested_base = max(base_counts, key=base_counts.get) if base_counts else None

    # ── Step 2: aggregate cards from reference standings ──────────────────────
    card_rows = db.fetchall("""
        SELECT
            dc.card_name,
            dc.is_sideboard,
            dc.standing_id,
            dc.quantity,
            COALESCE(ct.type, 'Unit') AS card_type,
            ct.arena
        FROM decklist_cards dc
        LEFT JOIN LATERAL (
            SELECT type, arena FROM cards
            WHERE split_part(dc.card_name, ' | ', 1) = name
              AND NOT is_leader AND NOT is_base
            ORDER BY collector_number DESC LIMIT 1
        ) ct ON TRUE
        WHERE dc.standing_id = ANY(%s::int[])
          AND NOT EXISTS (
              SELECT 1 FROM cards c
              WHERE c.name || CASE WHEN c.subtitle IS NOT NULL AND c.subtitle != ''
                                   THEN ' | ' || c.subtitle ELSE '' END = dc.card_name
                AND (c.is_leader OR c.is_base)
          )
    """, [standing_ids])

    # Accumulate weighted totals per card per slot (main/sideboard)
    card_data: dict[tuple[str, bool], dict] = defaultdict(lambda: {
        "weighted_copies": 0.0,
        "weighted_score":  0.0,
        "deck_count":      0,
        "card_type":       None,
        "arena":           None,
        "copy_votes":      defaultdict(float),  # qty → sum-of-weights
        "qty_counts":      defaultdict(int),    # qty → number of decks (unweighted)
    })
    # Also track per-deck type counts for computing targets
    deck_type_counts: dict[int, dict[str, int]] = defaultdict(lambda: defaultdict(int))

    for row in card_rows:
        key = (row["card_name"], bool(row["is_sideboard"]))
        w   = score_by_id.get(row["standing_id"], 0)
        d   = card_data[key]
        d["weighted_copies"]             += row["quantity"] * w
        d["weighted_score"]              += w
        d["deck_count"]                  += 1
        d["copy_votes"][row["quantity"]] += w
        d["qty_counts"][row["quantity"]] += 1
        if not d["card_type"]:
            d["card_type"] = row.get("card_type") or "Unit"
            d["arena"]     = row.get("arena") or ""

        # Accumulate main-deck type counts per reference deck
        if not row["is_sideboard"]:
            ctype = (row.get("card_type") or "Unit")
            if ctype not in ("Unit", "Event", "Upgrade"):
                ctype = "Unit"
            arena = (row.get("arena") or "")
            slot_key = f"Unit:{arena}" if ctype == "Unit" else ctype
            deck_type_counts[row["standing_id"]][slot_key] += row["quantity"]

    # Compute per-deck main card totals; derive expected deck size from the median
    # so the target adapts to whatever format the reference decklists represent.
    raw_totals = {sid: sum(td.values()) for sid, td in deck_type_counts.items()}
    if raw_totals:
        median_size = sorted(raw_totals.values())[len(raw_totals) // 2]
        lo, hi = round(median_size * 0.85), round(median_size * 1.15)
    else:
        median_size, lo, hi = 50, 42, 58
    valid_sids = {sid for sid, total in raw_totals.items() if lo <= total <= hi}
    valid_score = sum(score_by_id[s] for s in valid_sids if s in score_by_id) or total_score

    # Weighted average deck size across valid reference decks — used as build target
    if valid_sids and valid_score:
        target_main = round(
            sum(raw_totals[sid] * score_by_id.get(sid, 1) for sid in valid_sids) / valid_score
        )
    else:
        target_main = int(median_size)

    # Weighted average type targets for the main deck (corrupt decks excluded)
    type_targets: dict[str, float] = defaultdict(float)
    for sid in valid_sids:
        w = score_by_id.get(sid, 0)
        for slot_key, count in deck_type_counts[sid].items():
            type_targets[slot_key] += count * w / valid_score
    type_targets = {k: round(v) for k, v in type_targets.items()}

    # ── 0-copy filter ─────────────────────────────────────────────────────────
    # Evaluated against the leader's FULL decklist pool (same base/world/date
    # filters, every placement), not just the reference decks: compare the
    # top-8 rate of decks running the card vs decks that don't — the same
    # signal as the cards-tab conversion. A card is removed only when:
    #   • it's in < 40% of reference decks (core cards are never 0-copied;
    #     normal scoring decides their copy count),
    #   • both sides have ≥ 5 pool decks, and
    #   • non-runners convert significantly better (one-sided two-proportion
    #     z-test, z ≥ 1.28 ≈ 90% confidence).
    _ZC_MAX_INCLUSION = 0.40
    _ZC_MIN_SIDE      = 5
    _ZC_MIN_Z         = 1.28
    _pool_tier_sql    = _tier_sql    if not date_sql else ""
    _pool_tier_params = _tier_params if not date_sql else []
    _pool_rows = db.fetchall(f"""
        SELECT s.id, (s.placement <= 8) AS is_t8,
               COALESCE(s.match_wins, 0) AS mw, COALESCE(s.match_losses, 0) AS ml,
               COALESCE(s.match_draws, 0) AS md, {sc.w} AS decay_w
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        WHERE s.leader = %s
          AND s.has_decklist = TRUE
          AND s.placement IS NOT NULL
          AND e.player_count >= 16
          {date_sql}
          {base_filter}
          {world_filter}
          {_pool_tier_sql}
    """, [leader, *date_params, *base_params, *world_params, *_pool_tier_params])
    _pool_t8  = {r["id"]: bool(r["is_t8"]) for r in _pool_rows}
    _pool_ids = list(_pool_t8.keys())
    _pool_cards: dict[tuple[str, bool], set[int]] = defaultdict(set)
    if _pool_ids:
        for _r in db.fetchall(f"""
            SELECT DISTINCT standing_id, card_name, is_sideboard
            FROM {t['decklist_cards']}
            WHERE standing_id = ANY(%s::int[])
        """, [_pool_ids]):
            _pool_cards[(_r["card_name"], bool(_r["is_sideboard"]))].add(_r["standing_id"])
    _pool_n  = len(_pool_ids)
    _pool_t8_total = sum(_pool_t8.values())

    # ── Win-rate lift per card (same method as Deck Check / deck_insights) ──
    # Match win rate of pool decks running the card vs. not, games × decay
    # weighted, shrunk toward 0 by SHRINK games on the smaller side so a card
    # seen in a handful of lists can't swing the build.
    _LIFT_SHRINK = 20
    _games  = {r["id"]: r["mw"] + r["ml"] + r["md"] for r in _pool_rows}
    _wr     = {r["id"]: (r["mw"] + 0.5 * r["md"]) / _games[r["id"]] if _games[r["id"]] else None
               for r in _pool_rows}
    _gw     = {r["id"]: _games[r["id"]] * float(r["decay_w"]) for r in _pool_rows if _wr[r["id"]] is not None}
    _tot_g  = sum(_gw.values())
    _tot_w  = sum(_wr[i] * g for i, g in _gw.items())
    _tot_raw_g = sum(_games[i] for i in _gw)
    card_lift: dict[tuple[str, bool], float] = {}
    for _key, _ids in _pool_cards.items():
        _ids = [i for i in _ids if i in _gw]
        g1 = sum(_gw[i] for i in _ids)
        g0 = _tot_g - g1
        if not g1 or g0 <= 0:
            continue
        w1 = sum(_wr[i] * _gw[i] for i in _ids)
        raw = w1 / g1 - (_tot_w - w1) / g0
        n1 = sum(_games[i] for i in _ids)
        nmin = min(n1, _tot_raw_g - n1)
        card_lift[_key] = raw * nmin / (nmin + _LIFT_SHRINK)

    # Flex cards (in < half the reference lists) are ranked by popularity ×
    # this multiplier: +5pp lift → ×1.25, −5pp → ×0.75, clamped to [0.5, 1.5].
    # Core cards keep their popularity score; Phase 4 protects them anyway.
    _LIFT_K, _CORE_RATE = 5.0, 0.5

    def _lift_mult(key: tuple[str, bool], inc_rate: float) -> float:
        if inc_rate >= _CORE_RATE:
            return 1.0
        return min(1.5, max(0.5, 1.0 + _LIFT_K * card_lift.get(key, 0.0)))

    _zero_copy_removed: list[str] = []
    for _key in list(card_data.keys()):
        _cname, _is_sb = _key
        if card_data[_key]["deck_count"] / n_ref >= _ZC_MAX_INCLUSION:
            continue
        _inc = _pool_cards.get(_key, set())
        _n_inc = len(_inc)
        _n_exc = _pool_n - _n_inc
        if _n_inc < _ZC_MIN_SIDE or _n_exc < _ZC_MIN_SIDE:
            continue
        _t8_inc = sum(1 for s in _inc if _pool_t8.get(s))
        _t8_exc = _pool_t8_total - _t8_inc
        _p_inc, _p_exc = _t8_inc / _n_inc, _t8_exc / _n_exc
        _p_all = _pool_t8_total / _pool_n
        _se = (_p_all * (1 - _p_all) * (1 / _n_inc + 1 / _n_exc)) ** 0.5
        if _se > 0 and (_p_exc - _p_inc) / _se >= _ZC_MIN_Z:
            del card_data[_key]
            if not _is_sb:
                _zero_copy_removed.append(_cname)

    def _best_copies(d: dict) -> int:
        """Win-rate-weighted mode: pick the copy count most favoured by top-performing decks."""
        votes = d.get("copy_votes") or {}
        if not votes:
            return max(1, round(d["weighted_copies"] / d["weighted_score"]) if d["weighted_score"] else 1)
        return max(votes, key=votes.get)

    def _card_slot_key(d: dict) -> str:
        ctype = (d.get("card_type") or "Unit")
        if ctype not in ("Unit", "Event", "Upgrade"):
            ctype = "Unit"
        arena = (d.get("arena") or "")
        return f"Unit:{arena}" if ctype == "Unit" else ctype

    def build_main_deck(target: int = 50) -> list[dict]:
        # Group candidate cards by type slot
        type_buckets: dict[str, list] = defaultdict(list)
        for (name, is_sb), d in card_data.items():
            if is_sb:
                continue
            inc_rate   = d["deck_count"] / n_ref
            best_qty   = _best_copies(d)
            qc         = d.get("qty_counts") or {}
            type_buckets[_card_slot_key(d)].append({
                "card_name":    name,
                "inc_rate":     inc_rate,
                "best_qty":     best_qty,
                "card_score":   inc_rate * best_qty * _lift_mult((name, False), inc_rate),
                "inc_rate_raw": inc_rate,
                "rate_3":       qc.get(3, 0) / n_ref,
                "rate_2":       qc.get(2, 0) / n_ref,
            })

        # Fill order: core cards (in most lists) first, so a lift-boosted 3-of
        # flex card can't crowd out a 1-of staple; then highest card_score
        # (inc_rate × copies × lift multiplier); rate_3/rate_2 break ties.
        for bucket in type_buckets.values():
            bucket.sort(key=lambda x: (x["inc_rate"] < _CORE_RATE, -x["card_score"], -x["rate_3"], -x["rate_2"]))

        result, total = [], 0
        used: set[str] = set()
        type_filled: dict[str, int] = defaultdict(int)

        # Phase 1: fill each type to its weighted-average target
        for slot_key, slot_target in sorted(type_targets.items(), key=lambda x: -x[1]):
            for e in type_buckets.get(slot_key, []):
                if type_filled[slot_key] >= slot_target or total >= target:
                    break
                copies = max(1, e["best_qty"])
                copies = min(copies, 3, slot_target - type_filled[slot_key], target - total)
                if copies <= 0:
                    break
                result.append({"name": e["card_name"], "count": copies,
                               "incRate": round(e["inc_rate_raw"], 3)})
                used.add(e["card_name"])
                total += copies
                type_filled[slot_key] += copies

        # Phase 2: fill rounding gaps — only from types still under their target
        if total < target:
            sub_target = [
                (slot_key, e)
                for slot_key, bucket in type_buckets.items()
                for e in bucket
                if e["card_name"] not in used
                   and type_filled[slot_key] < type_targets.get(slot_key, 0)
            ]
            sub_target.sort(key=lambda x: x[1]["card_score"], reverse=True)
            for slot_key, e in sub_target:
                if total >= target:
                    break
                slot_target = type_targets.get(slot_key, 0)
                if type_filled[slot_key] >= slot_target:
                    continue
                copies = max(1, e["best_qty"])
                copies = min(copies, 3, slot_target - type_filled[slot_key], target - total)
                if copies <= 0:
                    continue
                result.append({"name": e["card_name"], "count": copies,
                               "incRate": round(e["inc_rate_raw"], 3)})
                used.add(e["card_name"])
                total += copies
                type_filled[slot_key] += copies

        # Phase 3: last resort — all type targets met but deck still short (data gap)
        if total < target:
            all_remaining = sorted(
                [e for bucket in type_buckets.values() for e in bucket if e["card_name"] not in used],
                key=lambda x: x["card_score"], reverse=True
            )
            for e in all_remaining:
                if total >= target:
                    break
                copies = max(1, e["best_qty"])
                copies = min(copies, 3, target - total)
                result.append({"name": e["card_name"], "count": copies,
                               "incRate": round(e["inc_rate_raw"], 3)})
                used.add(e["card_name"])
                total += copies

        # Phase 4: must-include — any main-deck card appearing in >50% of reference
        # decklists that is missing OR under-copied vs best_qty gets corrected by
        # displacing lower-priority cards. Comparison uses incRate × full_qty so
        # a confirmed 3-of at 80% (score 2.4) won't be bumped for a 2-of at 82% (1.64).
        all_main = [e for bucket in type_buckets.values() for e in bucket]
        result_map = {r["name"]: r for r in result}
        candidates = sorted(
            [e for e in all_main
             if e["inc_rate_raw"] > 0.5
             and result_map.get(e["card_name"], {}).get("count", 0) < min(e["best_qty"], 3)],
            key=lambda x: (-x["rate_3"], -x["rate_2"], -x["card_score"])
        )
        for e in candidates:
            want_total = min(e["best_qty"], 3)
            have       = result_map.get(e["card_name"], {}).get("count", 0)
            need       = want_total - have
            if need <= 0:
                continue
            e_score = e["inc_rate_raw"] * want_total
            # Core cards (in most lists) are never displaced: a 1-of staple has
            # the lowest incRate × count and would otherwise always be the victim.
            displace_pool = sorted(
                [r for r in result
                 if r["name"] != e["card_name"]
                 and r["incRate"] < _CORE_RATE
                 and r["incRate"] * r["count"] < e_score],
                key=lambda r: (r["incRate"] * r["count"], r["count"])
            )
            freed = 0
            displaced: list[dict] = []
            for victim in displace_pool:
                take = min(victim["count"], need - freed)
                if take <= 0:
                    continue
                displaced.append({"entry": victim, "take": take})
                freed += take
                if freed >= need:
                    break
            if freed < need:
                continue
            for d_item in displaced:
                d_item["entry"]["count"] -= d_item["take"]
            result = [r for r in result if r["count"] > 0]
            if e["card_name"] in result_map:
                # Entry already in result (added by Phase 3) — update count in-place, don't re-append
                result_map[e["card_name"]]["count"] += need
            else:
                new_entry = {"name": e["card_name"], "count": need,
                             "incRate": round(e["inc_rate_raw"], 3)}
                result.append(new_entry)
                result_map[e["card_name"]] = new_entry
            used.add(e["card_name"])
            # Rebuild result_map to reflect any count changes from displacement
            result_map = {r["name"]: r for r in result}

        return result

    def build_sideboard(main_copies: dict[str, int], target: int = 10) -> list[dict]:
        # Sideboards vary far more than main decks: only a handful of cards
        # clear a high inclusion bar, so filling from that set alone left
        # lists short (e.g. 7 cards / 9 copies for Wicket Command Splash when
        # every reference list runs 10). Fill in tiers until the target is met:
        #   0. core sideboard cards (high inclusion)
        #   1. sideboard cards seen in 2+ lists
        #   2. sideboard cards seen in 1 list (low-population leaders)
        #   3. main-deck cards from the reference lists that the generated main
        #      deck cut (the flex pool), when the lists' sideboards run dry
        # then top up copies of chosen cards toward their most-played count.
        core_rate = max(0.3, 5.0 / n_ref)
        entries = []
        for (name, is_sb), d in card_data.items():
            max_more = 3 - main_copies.get(name, 0)
            if max_more <= 0:
                continue
            if not is_sb and (name, True) in card_data:
                continue   # already a sideboard candidate
            inc_rate = d["deck_count"] / n_ref
            best_qty = min(_best_copies(d), max_more)
            if is_sb:
                tier = 0 if inc_rate >= core_rate and d["deck_count"] >= 2 else (1 if d["deck_count"] >= 2 else 2)
            else:
                if name in main_copies:
                    continue   # spare copies of a main-deck card aren't a sideboard plan
                tier = 3
            entries.append({
                "card_name":  name,
                "inc_rate":   inc_rate,
                "best_qty":   best_qty,
                "top_qty":    min(max(d["qty_counts"]), max_more),
                "card_score": inc_rate * best_qty * _lift_mult((name, is_sb), inc_rate),
                "max_more":   max_more,
                "tier":       tier,
            })
        entries.sort(key=lambda x: (x["tier"], -x["card_score"]))

        result, total = [], 0
        for e in entries:
            if total >= target:
                break
            copies = min(max(1, e["best_qty"]), e["max_more"], target - total)
            result.append({"name": e["card_name"], "count": copies,
                           "incRate": round(e["inc_rate"], 3), "_e": e})
            total += copies

        # Still short (few distinct cards seen): add copies, most-played first
        for r in sorted(result, key=lambda r: (r["_e"]["tier"], -r["_e"]["card_score"])):
            if total >= target:
                break
            extra = min(r["_e"]["top_qty"] - r["count"], target - total)
            if extra > 0:
                r["count"] += extra
                total += extra

        for r in result:
            del r["_e"]
        return result

    main_deck_entries = build_main_deck(target=target_main)
    main_copies       = {e["name"]: e["count"] for e in main_deck_entries}
    # Sideboard target: median sideboard size of the reference lists (Premier caps at 10)
    _sb_sizes = defaultdict(int)
    for row in card_rows:
        if row["is_sideboard"]:
            _sb_sizes[row["standing_id"]] += row["quantity"]
    _sb_list = sorted(_sb_sizes.values())
    sb_target = min(10, _sb_list[len(_sb_list) // 2]) if _sb_list else 10
    sideboard_entries = build_sideboard(main_copies, target=sb_target)

    # ── Step 3: resolve card collector_number IDs ─────────────────────────────
    all_names = [e["name"] for e in main_deck_entries + sideboard_entries]
    if suggested_base:
        all_names.append(suggested_base)

    id_rows = db.fetchall("""
        SELECT DISTINCT ON (name, subtitle)
            name || CASE WHEN subtitle IS NOT NULL AND subtitle != '' THEN ' | ' || subtitle ELSE '' END AS full_name,
            set_code,
            collector_number,
            is_leader,
            is_base
        FROM cards
        WHERE collector_number != ''
          AND (
              name || CASE WHEN subtitle IS NOT NULL AND subtitle != '' THEN ' | ' || subtitle ELSE '' END = ANY(%s::text[])
              OR name = ANY(%s::text[])
          )
        ORDER BY name, subtitle,
                 CASE WHEN collector_number ~ '^[0-9]' THEN 0 ELSE 1 END,
                 collector_number DESC
    """, [all_names, all_names])

    # Leader uses "Name, Subtitle" format in standings — match both name and subtitle
    # so "Luke Skywalker, Hero of Yavin" doesn't collide with "Luke Skywalker, I Can Save Him".
    _ldr_canon    = _canonical_leader(leader)
    _ldr_parts    = _ldr_canon.split(", ", 1)
    _ldr_name     = _ldr_parts[0].strip()
    _ldr_subtitle = _ldr_parts[1].strip() if len(_ldr_parts) > 1 else None
    if _ldr_subtitle:
        leader_row = db.fetchone("""
            SELECT set_code, collector_number FROM cards
            WHERE name = %s AND subtitle = %s AND is_leader = TRUE AND collector_number != ''
            ORDER BY collector_number DESC LIMIT 1
        """, [_ldr_name, _ldr_subtitle])
    else:
        leader_row = db.fetchone("""
            SELECT set_code, collector_number FROM cards
            WHERE name = %s AND is_leader = TRUE AND collector_number != ''
            ORDER BY collector_number DESC LIMIT 1
        """, [_ldr_name])

    # Base uses plain card name
    base_row = db.fetchone("""
        SELECT set_code, collector_number FROM cards
        WHERE name = %s AND is_base = TRUE AND collector_number != ''
        ORDER BY collector_number DESC LIMIT 1
    """, [suggested_base]) if suggested_base else None

    def make_id(row: dict) -> str:
        return _deckbuilder_id(row['set_code'], row['collector_number'])

    # Build lookup: full_name → deckbuilder id
    # Prefer exact full_name match; fall back to base name match
    id_map: dict[str, str] = {}
    for row in id_rows:
        fn = row["full_name"]
        did = make_id(row)
        # Only overwrite if not already set (DISTINCT ON + ORDER BY collector_number DESC
        # gives most recent set first)
        if fn not in id_map:
            id_map[fn] = did
        # Also index by base name alone for fallback
        base_nm = fn.split(" | ")[0]
        if base_nm not in id_map:
            id_map[base_nm] = did

    def resolve_id(card_name: str) -> Optional[str]:
        return id_map.get(card_name) or id_map.get(card_name.split(" | ")[0])

    # ── Step 4: top opponents by meta share (sideboard context) ──────────────
    opp_rows = db.fetchall(f"""
        SELECT
            s.leader                                     AS leader_name,
            COUNT(*)::INT                                AS total_decks,
            SUM({sc.w}) / SUM(SUM({sc.w})) OVER ()       AS meta_share
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        WHERE s.leader IS NOT NULL
          AND s.leader != %s
          AND s.placement IS NOT NULL
          AND e.player_count >= 16
          {date_sql}
        GROUP BY s.leader
        ORDER BY meta_share DESC
        LIMIT 8
    """, [leader, *date_params])

    # ── Step 5: build deckbuilder-importable JSON ─────────────────────────────
    leader_id = make_id(leader_row) if leader_row else None
    base_id   = make_id(base_row)   if base_row   else resolve_id(suggested_base)

    leader_short     = leader.split(",")[0].strip()
    deck_base_label  = base_label or (base_names[0] if base_names else None)
    # Variant leaders (Lando "... Heroic" etc.): name the deck after the variant.
    _variant = next((v for v in _DECK_VARIANTS if leader.endswith(' ' + v)), None)
    if _variant:
        leader_short = f"{leader_short} ({_variant})"
        if deck_base_label == 'All bases':
            deck_base_label = None

    return {
        "metadata": {
            "name":   f"{leader_short}{' - ' + deck_base_label if deck_base_label else ''} - Generated at swu.guru",
            "author": "swu.guru",
        },
        "leader": {"id": leader_id, "count": 1} if leader_id else None,
        "base":   {"id": base_id,   "count": 1} if base_id   else None,
        "deck": [
            {"id": resolve_id(e["name"]), "count": e["count"], "_name": e["name"], "_incRate": e["incRate"],
             "_lift": round(card_lift[(e["name"], False)], 4) if (e["name"], False) in card_lift else None}
            for e in main_deck_entries
            if resolve_id(e["name"])
        ],
        "sideboard": [
            {"id": resolve_id(e["name"]), "count": e["count"], "_name": e["name"], "_incRate": e["incRate"],
             "_lift": round(card_lift[(e["name"], True)], 4) if (e["name"], True) in card_lift else None}
            for e in sideboard_entries
            if resolve_id(e["name"])
        ],
        "_meta": {
            "referenceDecks":   n_ref,
            "avgWinRate":       round(avg_win_rate, 3),
            "placementCutoff":  placement_cutoff,
            "topOpponents":   [
                {"leader": r["leader_name"], "metaShare": round(float(r["meta_share"]), 4)}
                for r in opp_rows
            ],
            "zeroCopyFiltered": _zero_copy_removed,
            "poolDecks":        _pool_n,
        },
    }


# =============================================================================
#  SEALED DECKLIST CORRECTION
# =============================================================================

_pool_image_cache: dict[tuple[int, int], bytes] = {}

@app.get("/api/sealed/pool-list")
def sealed_pool_list():
    pools = db.fetchall(
        "SELECT id, scan_page, table_num, player_first_name, player_last_name, "
        "player_swu_id, ocr_notes FROM sealed_pools ORDER BY scan_page"
    )
    qc_rows = db.fetchall("""
        SELECT pool_id,
            SUM(pool_count)                                                           AS total_pool,
            SUM(CASE WHEN section='leader' AND played_count > 0 THEN 1 ELSE 0 END)   AS played_leaders,
            SUM(CASE WHEN section='base'   AND played_count > 0 THEN 1 ELSE 0 END)   AS played_bases,
            SUM(CASE WHEN section NOT IN ('leader','base') THEN played_count ELSE 0 END) AS deck_cards
        FROM sealed_pool_cards GROUP BY pool_id
    """)
    qc_map = {r["pool_id"]: r for r in qc_rows}
    result = []
    for p in pools:
        qc = qc_map.get(p["id"], {})
        total_pool = int(qc.get("total_pool") or 0)
        pl_leaders = int(qc.get("played_leaders") or 0)
        pl_bases   = int(qc.get("played_bases") or 0)
        deck_cards = int(qc.get("deck_cards") or 0)
        issues = []
        if pl_leaders != 1: issues.append(f"{pl_leaders} leaders")
        if pl_bases != 1:   issues.append(f"{pl_bases} bases")
        if total_pool != 96: issues.append(f"pool={total_pool}")
        if deck_cards < 30:  issues.append(f"deck={deck_cards}")
        result.append({
            "pool_id":   p["id"],
            "scan_page": p["scan_page"],
            "table_num": p["table_num"],
            "name":      f"{p['player_first_name'] or ''} {p['player_last_name'] or ''}".strip(),
            "swu_id":    p["player_swu_id"],
            "qc_ok":     len(issues) == 0,
            "qc_issues": issues,
            "ocr_notes": p["ocr_notes"],
        })
    return result


@app.get("/api/sealed/pool-image/{pool_num}/{side}")
def sealed_pool_image(pool_num: int, side: int):
    """Render a PDF page as JPEG. side=0 front, side=1 back."""
    if side not in (0, 1):
        raise HTTPException(400, "side must be 0 or 1")
    key = (pool_num, side)
    if key not in _pool_image_cache:
        pdf_path = Path(__file__).parent.parent / "sealedPQLists.pdf"
        if not pdf_path.exists():
            raise HTTPException(404, "PDF not found")
        import fitz
        doc = fitz.open(str(pdf_path))
        page_idx = (pool_num - 1) * 2 + side
        if page_idx < 0 or page_idx >= len(doc):
            doc.close()
            raise HTTPException(404, "Page out of range")
        mat = fitz.Matrix(2.0, 2.0)
        pix = doc[page_idx].get_pixmap(matrix=mat)
        img_bytes = pix.tobytes("jpeg", jpg_quality=85)
        doc.close()
        _pool_image_cache[key] = img_bytes
    return Response(
        _pool_image_cache[key],
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/api/sealed/pool-cards/{pool_id}")
def sealed_pool_card_list(pool_id: int):
    pool = db.fetchone(
        "SELECT id, scan_page, player_first_name, player_last_name, "
        "player_swu_id, table_num, ocr_notes FROM sealed_pools WHERE id=%s",
        (pool_id,)
    )
    if not pool:
        raise HTTPException(404, "Pool not found")
    cards = db.fetchall(
        "SELECT id, section, card_number, card_name, pool_count, played_count "
        "FROM sealed_pool_cards WHERE pool_id=%s "
        "ORDER BY section, card_number NULLS LAST, card_name",
        (pool_id,)
    )
    return {"pool": dict(pool), "cards": [dict(c) for c in cards]}


@app.patch("/api/sealed/pool-cards/{card_id}")
def update_sealed_pool_card(card_id: int, payload: dict):
    pool_count   = int(payload.get("pool_count") or 0)
    played_count = int(payload.get("played_count") or 0)
    db.execute(
        "UPDATE sealed_pool_cards SET pool_count=%s, played_count=%s WHERE id=%s",
        (pool_count, played_count, card_id)
    )
    return {"ok": True}


@app.post("/api/sealed/pool-cards")
def add_sealed_pool_card(payload: dict):
    pool_id      = int(payload["pool_id"])
    section      = payload["section"]
    card_number  = payload.get("card_number")
    card_name    = payload["card_name"]
    pool_count   = int(payload.get("pool_count") or 1)
    played_count = int(payload.get("played_count") or 0)
    row = db.fetchone(
        "INSERT INTO sealed_pool_cards (pool_id, section, card_number, card_name, pool_count, played_count) "
        "VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
        (pool_id, section, card_number, card_name, pool_count, played_count),
    )
    return {"id": row["id"], "ok": True}


# =============================================================================
#  PQ FINDER  — merges SWU calendar HTML tables + event-search API
# =============================================================================
# The official site (rebuilt Dec 2026 on Payload CMS) lists every PQ in its
# events collection: venue coordinates, entry cost and the melee.gg
# registration link come inline, so one paged query covers it.
# Stale-while-revalidate: warmed at startup, refreshed in the background once
# older than _PQ_CACHE_TTL, so a request only waits when nothing is cached.

_PQ_CACHE: dict = {"ts": 0.0, "data": None}
_PQ_CACHE_TTL = 4 * 3600
_PQ_REFRESH: dict = {"task": None}

_SWU_EVENTS_API = "https://back.starwarsunlimited.com/api/events"
_SWU_PQ_TYPE_ID = "6afb4705ec42f80453a32f1f"  # event_types: "Planetary Qualifier"
# gameFormat -> PQ finder bucket (frontend filters on Premier / Limited)
_PQ_FORMAT = {"Premier": "Premier", "Sealed": "Limited", "Draft": "Limited"}


def _pq_row(ev: dict) -> dict:
    venue  = ev.get("venue") or {}
    org    = ev.get("organizer") or {}
    addr   = venue.get("address") or {}
    # Venue coords are only trustworthy with a city/postcode: an address of
    # just "Brazil" got geocoded to Brazil, Indiana. Otherwise prefer the
    # organizing store's coords (also covers listings with no venue at all).
    precise = addr.get("city") or addr.get("postalCode")
    coords  = ((venue.get("coordinates") if precise else None) or org.get("coordinates")
               or venue.get("coordinates") or [None, None])  # [lon, lat]
    cost   = ev.get("entryCosts")
    fmt    = ev.get("gameFormat") or ""
    return {
        "storeName": (venue.get("name") or org.get("name") or "").strip(),
        "name":      (ev.get("name") or "").strip(),
        "startDate": ev.get("date", ""),
        "cost":      "" if cost in (None, "") else str(cost),
        "url":       ev.get("url", ""),
        "format":    _PQ_FORMAT.get(fmt, fmt),
        "lat":       coords[1],
        "lon":       coords[0],
        "address":   {"city": (addr.get("city") or "").strip(), "state": (addr.get("state") or "").strip(),
                      "street": (addr.get("streetAddress") or "").strip(),
                      "country": addr.get("country") or venue.get("country") or ""},
    }


async def _pq_fetch() -> dict:
    since = datetime.utcnow().strftime("%Y-%m-%dT00:00:00Z")
    page, rows = 1, []
    async with httpx.AsyncClient(timeout=20) as client:
        while True:
            resp = await client.get(_SWU_EVENTS_API, params={
                "where[eventTypes][in]": _SWU_PQ_TYPE_ID,
                "where[date][greater_than_equal]": since,
                "sort": "date", "limit": 100, "page": page, "depth": 1,
            })
            resp.raise_for_status()
            data = resp.json()
            rows.extend(_pq_row(ev) for ev in data.get("docs", []))
            if not data.get("hasNextPage"):
                break
            page += 1
    out = {"events": rows, "total": len(rows), "updated": int(_time.time())}
    _PQ_CACHE.update({"ts": _time.time(), "data": out})
    return out


def _pq_refresh() -> asyncio.Task:
    """One in-flight fetch at a time; concurrent callers share it."""
    task = _PQ_REFRESH["task"]
    if task is None or task.done():
        task = _PQ_REFRESH["task"] = asyncio.create_task(_pq_fetch())
        # a failed background refresh keeps the stale copy; log, don't raise
        task.add_done_callback(lambda t: t.cancelled() or not t.exception()
                               or print(f"[pq-finder] refresh failed: {t.exception()}"))
    return task


@app.on_event("startup")
async def warm_pq_cache():
    _pq_refresh()


@app.get("/api/pq-finder")
async def pq_finder():
    data = _PQ_CACHE["data"]
    if data is not None:
        if _time.time() >= _PQ_CACHE["ts"] + _PQ_CACHE_TTL:
            _pq_refresh()
        return data
    try:
        return await asyncio.shield(_pq_refresh())
    except (httpx.HTTPError, ValueError) as e:
        raise HTTPException(502, f"PQ source unavailable: {e}")


# =============================================================================
#  LOAN CATALOG  — card prices for loan.swu.guru
# =============================================================================

_LOAN_CACHE: dict = {}   # keyed by premier_only bool
_LOAN_CACHE_TTL = 3600  # 1 hour


@app.get("/api/loan/catalog")
def loan_catalog(premier_only: bool = Query(True)):
    import time as _time
    now = _time.time()
    cached = _LOAN_CACHE.get(premier_only)
    if cached and now - cached["ts"] < _LOAN_CACHE_TTL:
        return cached["data"]

    premier_clause = "AND COALESCE(s.premier_legal, false)" if premier_only else ""
    rows = db.fetchall(f"""
        WITH current_meta AS (
            SELECT start_date
            FROM metas
            WHERE is_current = true AND format = 'premiere'
            LIMIT 1
        ),
        banned_cards AS (
            SELECT DISTINCT jsonb_array_elements_text(bans) AS card_name
            FROM metas
            WHERE format = 'premiere' AND jsonb_array_length(bans) > 0
        ),
        card_counts AS (
            SELECT
                dc.card_name,
                COUNT(DISTINCT dc.standing_id)::INT AS deck_count
            FROM decklist_cards dc
            JOIN standings st ON st.id = dc.standing_id
            JOIN events e ON e.id = st.event_id
            CROSS JOIN current_meta cm
            WHERE dc.is_sideboard = false
              AND st.placement IS NOT NULL
              AND st.leader IS NOT NULL
              AND e.date >= cm.start_date
            GROUP BY dc.card_name
        ),
        total_decks AS (
            SELECT COUNT(DISTINCT st.id)::INT AS n
            FROM standings st
            JOIN events e ON e.id = st.event_id
            CROSS JOIN current_meta cm
            WHERE st.placement IS NOT NULL
              AND st.leader IS NOT NULL
              AND e.date >= cm.start_date
        )
        SELECT DISTINCT ON (cp.product_id)
            cp.product_id,
            cp.name,
            cp.ext_rarity,
            cp.set_label,
            cp.lowest_price,
            cp.market_price,
            cp.snapshot_date,
            COALESCE(cc.deck_count, 0) AS deck_count,
            CASE WHEN td.n > 0 AND cc.deck_count IS NOT NULL
                 THEN ROUND(cc.deck_count::numeric / td.n, 4)
                 ELSE 0::numeric END AS inclusion_rate,
            cd.type,
            cd.cost,
            cd.aspects,
            GREATEST(0, COALESCE(li.quantity, 0)) AS available_qty
        FROM card_prices cp
        CROSS JOIN total_decks td
        LEFT JOIN sets s ON s.code = cp.set_label
        LEFT JOIN card_counts cc ON cc.card_name =
            REGEXP_REPLACE(REGEXP_REPLACE(cp.name, ' \\(.*\\)$', ''), ' - ', ' | ')
        LEFT JOIN (
            SELECT DISTINCT ON (name, COALESCE(subtitle,''))
                name, subtitle, type, cost, aspects
            FROM cards
            WHERE variant_type = 'Standard' AND is_leader = false AND is_base = false
            ORDER BY name, COALESCE(subtitle,''), set_code DESC
        ) cd ON
            cd.name = SPLIT_PART(REGEXP_REPLACE(cp.name, ' \\(.*\\)$', ''), ' - ', 1)
            AND COALESCE(cd.subtitle,'') = SPLIT_PART(REGEXP_REPLACE(cp.name, ' \\(.*\\)$', ''), ' - ', 2)
        LEFT JOIN loan_inventory li ON li.card_name = cp.name
        WHERE cp.ext_rarity IS DISTINCT FROM 'Sealed'
          AND cp.variant = 'Standard'
          AND cp.market_price IS NOT NULL
          AND cp.market_price > 0
          AND NOT EXISTS (
              SELECT 1 FROM banned_cards bc
              WHERE bc.card_name =
                  REGEXP_REPLACE(REGEXP_REPLACE(cp.name, ' \\(.*\\)$', ''), ' - ', ' | ')
          )
          {premier_clause}
        ORDER BY cp.product_id, cp.snapshot_date DESC
    """)

    rows.sort(key=lambda r: r["deck_count"] or 0, reverse=True)

    sets     = sorted({r["set_label"]  for r in rows if r["set_label"]})
    rarities = sorted({r["ext_rarity"] for r in rows if r["ext_rarity"]})
    types    = sorted({r["type"]       for r in rows if r["type"]})
    aspects  = sorted({a for r in rows if r["aspects"] for a in r["aspects"]})
    costs    = sorted({r["cost"]       for r in rows if r["cost"] is not None})

    snapshot = rows[0]["snapshot_date"].isoformat() if rows else None
    cards = [
        {
            "productId":    r["product_id"],
            "name":         r["name"],
            "rarity":       r["ext_rarity"],
            "set":          r["set_label"],
            "lowestPrice":  float(r["lowest_price"]) if r["lowest_price"] else None,
            "marketPrice":  float(r["market_price"]),
            "deckCount":    r["deck_count"],
            "inclusionRate": float(r["inclusion_rate"]) if r["inclusion_rate"] else 0.0,
            "type":         r["type"],
            "cost":         r["cost"],
            "aspects":      list(r["aspects"]) if r["aspects"] else [],
            "availableQty": int(r["available_qty"]),
            "snapshotDate": snapshot,
        }
        for r in rows
    ]

    out = {
        "cards": cards,
        "total": len(cards),
        "snapshotDate": snapshot,
        "filters": {"sets": sets, "rarities": rarities, "types": types, "aspects": aspects, "costs": costs},
    }
    _LOAN_CACHE[premier_only] = {"ts": now, "data": out}
    return out


# =============================================================================
#  LOAN AUTH / CART / ORDERS  — login, cart, order management for loan.swu.guru
# =============================================================================

LOAN_ADMINS = {"alecneukirch@gmail.com", "jakesgregg@gmail.com"}

LOAN_DAILY_RATE = 0.01   # 1% of lowest (or market) price per day
LOAN_MAX_QTY    = 3      # max copies of one card per borrower

_BREVO_API_KEY = os.getenv("BREVO_API_KEY", "")
_LOAN_FROM_EMAIL = os.getenv("SMTP_FROM", "files@swu.guru")


def _loan_send_email(to: str, subject: str, html: str, text: str = ""):
    resp = httpx.post(
        "https://api.brevo.com/v3/smtp/email",
        headers={"api-key": _BREVO_API_KEY, "Content-Type": "application/json"},
        json={
            "sender":      {"name": "SWU Loans", "email": _LOAN_FROM_EMAIL},
            "to":          [{"email": to}],
            "subject":     subject,
            "htmlContent": html,
            "textContent": text or subject,
        },
        timeout=10,
    )
    resp.raise_for_status()


def _loan_session_email(request: Request) -> str | None:
    sid = request.cookies.get("loan_session")
    if not sid:
        return None
    row = db.fetchone(
        "SELECT email FROM loan_sessions WHERE session_id = %s AND expires_at > NOW()",
        [sid],
    )
    if not row:
        return None
    db.execute(
        "UPDATE loan_sessions SET expires_at = NOW() + INTERVAL '30 days' WHERE session_id = %s",
        [sid],
    )
    return row["email"]


# ── Auth ───────────────────────────────────────────────────────────────────────

@app.post("/api/loan/auth/request-link")
def loan_auth_request_link(body: dict, request: Request):
    email = (body.get("email") or "").strip().lower()
    if not email or "@" not in email:
        raise HTTPException(400, "Invalid email")
    if len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise HTTPException(400, "Invalid email")

    # Throttle: one link per address per minute (stops inbox flooding)
    recent = db.fetchone(
        "SELECT 1 FROM loan_magic_tokens WHERE email = %s AND expires_at > NOW() + INTERVAL '14 minutes'",
        [email],
    )
    if recent:
        return {"ok": True}

    db.execute(
        "INSERT INTO loan_users(email) VALUES (%s) ON CONFLICT DO NOTHING",
        [email],
    )
    token = secrets.token_urlsafe(32)
    db.execute(
        "INSERT INTO loan_magic_tokens(token, email, expires_at) VALUES (%s, %s, NOW() + INTERVAL '15 minutes')",
        [token, email],
    )

    host = request.headers.get("host", "loan.swu.guru")
    verify_url = f"https://{host}/api/loan/auth/verify?token={token}"
    html = f"""
    <div style="background:#1a1a1a;padding:32px 16px;font-family:sans-serif">
      <div style="max-width:480px;margin:0 auto;background:#1e1e1e;border:2px solid #f0b429;
                  border-radius:10px;padding:36px 32px">
        <h2 style="color:#f0b429;font-family:sans-serif;margin:0 0 10px">SWU // LOANS</h2>
        <p style="color:#e5e7eb;margin:0 0 28px;font-size:15px">Click below to sign in. This link expires in 15 minutes.</p>
        <a href="{verify_url}" style="display:inline-block;background:#f0b429;color:#000;font-weight:700;
           padding:13px 30px;border-radius:6px;text-decoration:none;font-size:15px">Sign In</a>
        <p style="color:#6b7280;font-size:12px;margin:28px 0 0">If you didn't request this, ignore this email.</p>
      </div>
    </div>"""
    text = f"Sign in to SWU Loans:\n\n{verify_url}\n\nExpires in 15 minutes."

    try:
        _loan_send_email(email, "Your sign-in link for SWU Loans", html, text)
    except Exception as exc:
        print(f"[LOAN AUTH] email failed for {email}: {exc}")
        raise HTTPException(500, "Failed to send email")

    return {"ok": True}


@app.get("/api/loan/auth/verify", include_in_schema=False)
def loan_auth_verify(token: str, request: Request):
    host = request.headers.get("host", "loan.swu.guru")
    row = db.fetchone(
        "SELECT email FROM loan_magic_tokens WHERE token = %s AND used_at IS NULL AND expires_at > NOW()",
        [token],
    )
    if not row:
        return RedirectResponse(f"https://{host}/?magic=err", status_code=303)

    db.execute(
        "UPDATE loan_magic_tokens SET used_at = NOW() WHERE token = %s",
        [token],
    )
    sid = secrets.token_urlsafe(32)
    db.execute(
        "INSERT INTO loan_sessions(session_id, email, expires_at) VALUES (%s, %s, NOW() + INTERVAL '30 days')",
        [sid, row["email"]],
    )

    resp = RedirectResponse(f"https://{host}/?magic=ok", status_code=303)
    resp.set_cookie("loan_session", sid, max_age=30 * 24 * 3600,
                    httponly=True, secure=True, samesite="lax", path="/")
    return resp


@app.post("/api/loan/auth/logout")
def loan_auth_logout(request: Request, response: Response):
    sid = request.cookies.get("loan_session")
    if sid:
        db.execute("DELETE FROM loan_sessions WHERE session_id = %s", [sid])
    response.delete_cookie("loan_session", path="/")
    return {"ok": True}


@app.get("/api/loan/auth/me")
def loan_auth_me(request: Request):
    email = _loan_session_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    return {"email": email, "isAdmin": email in LOAN_ADMINS}


# ── Cart ───────────────────────────────────────────────────────────────────────

@app.get("/api/loan/cart")
def loan_cart_get(request: Request):
    email = _loan_session_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    rows = db.fetchall(
        "SELECT card_name, card_set, rarity, market_price, daily_fee, quantity FROM loan_cart_items WHERE email = %s ORDER BY added_at",
        [email],
    )
    return [
        {
            "cardName":    r["card_name"],
            "cardSet":     r["card_set"],
            "rarity":      r["rarity"],
            "marketPrice": float(r["market_price"]) if r["market_price"] else None,
            "dailyFee":    float(r["daily_fee"])    if r["daily_fee"]    else None,
            "quantity":    r["quantity"],
        }
        for r in rows
    ]


@app.post("/api/loan/cart")
def loan_cart_add(body: dict, request: Request):
    email = _loan_session_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    name = (body.get("cardName") or "").strip()
    if not name:
        raise HTTPException(400, "cardName required")
    try:
        qty = max(1, int(body.get("quantity") or 1))
    except (TypeError, ValueError):
        raise HTTPException(400, "Invalid quantity")

    # Price comes from our own snapshot, never from the client.
    price = db.fetchone(
        """SELECT set_label, ext_rarity, lowest_price, market_price
           FROM card_prices
           WHERE name = %s AND variant = 'Standard' AND market_price > 0
           ORDER BY (set_label = %s) DESC, snapshot_date DESC
           LIMIT 1""",
        [name, body.get("cardSet") or ""],
    )
    if not price:
        raise HTTPException(404, "Unknown card")
    market = float(price["market_price"])
    base = float(price["lowest_price"]) if price["lowest_price"] else market
    fee = round(base * LOAN_DAILY_RATE, 4)

    cap = _loan_qty_cap(name)
    if cap <= 0:
        raise HTTPException(409, "Out of stock")
    db.execute(
        """INSERT INTO loan_cart_items(email, card_name, card_set, rarity, market_price, daily_fee, quantity)
           VALUES (%s, %s, %s, %s, %s, %s, LEAST(%s, %s))
           ON CONFLICT (email, card_name) DO UPDATE
             SET market_price = EXCLUDED.market_price,
                 daily_fee    = EXCLUDED.daily_fee,
                 quantity     = LEAST(loan_cart_items.quantity + %s, %s)""",
        [email, name, price["set_label"], price["ext_rarity"], market, fee, qty, cap, qty, cap],
    )
    return {"ok": True}


def _loan_qty_cap(card_name: str) -> int:
    """Most copies of one card a borrower may hold in a cart: stock, capped at LOAN_MAX_QTY."""
    row = db.fetchone("SELECT quantity FROM loan_inventory WHERE card_name = %s", [card_name])
    return max(0, min(int(row["quantity"]) if row else 0, LOAN_MAX_QTY))


@app.patch("/api/loan/cart/{card_name:path}")
def loan_cart_update_qty(card_name: str, body: dict, request: Request):
    email = _loan_session_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    try:
        qty = int(body.get("quantity", 1))
    except (TypeError, ValueError):
        raise HTTPException(400, "Invalid quantity")
    qty = min(qty, _loan_qty_cap(card_name))
    if qty <= 0:
        db.execute("DELETE FROM loan_cart_items WHERE email = %s AND card_name = %s", [email, card_name])
    else:
        db.execute(
            "UPDATE loan_cart_items SET quantity = %s WHERE email = %s AND card_name = %s",
            [qty, email, card_name],
        )
    return {"ok": True}


@app.delete("/api/loan/cart/{card_name:path}")
def loan_cart_remove(card_name: str, request: Request):
    email = _loan_session_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    db.execute(
        "DELETE FROM loan_cart_items WHERE email = %s AND card_name = %s",
        [email, card_name],
    )
    return {"ok": True}


@app.delete("/api/loan/cart")
def loan_cart_clear(request: Request):
    email = _loan_session_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    db.execute("DELETE FROM loan_cart_items WHERE email = %s", [email])
    return {"ok": True}


# ── Orders ─────────────────────────────────────────────────────────────────────

@app.post("/api/loan/orders")
def loan_orders_submit(body: dict, request: Request):
    email = _loan_session_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    cart = db.fetchall(
        "SELECT card_name, card_set, rarity, market_price, daily_fee, quantity FROM loan_cart_items WHERE email = %s",
        [email],
    )
    if not cart:
        raise HTTPException(400, "Cart is empty")

    start_date  = body.get("startDate")  or body.get("eventDate")  or None
    end_date    = body.get("endDate")    or body.get("returnDate") or None
    from datetime import date as _date
    days = None
    try:
        sd = _date.fromisoformat(start_date) if start_date else None
        ed = _date.fromisoformat(end_date)   if end_date   else None
    except (TypeError, ValueError):
        raise HTTPException(400, "Invalid date")
    if sd and ed:
        days = (ed - sd).days
        if days < 1:
            raise HTTPException(400, "End date must be after start date")
    notes = (body.get("notes") or "").strip()[:2000] or None

    order = db.fetchone(
        """INSERT INTO loan_orders(email, notes, event_date, return_date, days)
           VALUES (%s, %s, %s, %s, %s) RETURNING id""",
        [email, notes, start_date, end_date, days],
    )
    oid = order["id"]

    for item in cart:
        db.execute(
            """INSERT INTO loan_order_items(order_id, card_name, card_set, rarity, market_price, daily_fee, quantity)
               VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            [oid, item["card_name"], item["card_set"], item["rarity"],
             item["market_price"], item["daily_fee"], item["quantity"]],
        )

    db.execute("DELETE FROM loan_cart_items WHERE email = %s", [email])

    total_cards = sum(i["quantity"] for i in cart)
    from html import escape as _esc
    items_li = "".join(f"<li>{_esc(i['card_name'])} ×{i['quantity']}</li>" for i in cart)
    notif_html = f"""
    <div style="background:#1a1a1a;padding:32px 16px;font-family:sans-serif">
      <div style="max-width:480px;margin:0 auto;background:#1e1e1e;border:2px solid #f0b429;
                  border-radius:10px;padding:36px 32px">
        <h2 style="color:#f0b429;margin:0 0 16px">New Loan Request #{oid}</h2>
        <p style="margin:0 0 6px;color:#e5e7eb"><strong style="color:#f1f1f1">From:</strong> {_esc(email)}</p>
        <p style="margin:0 0 12px;color:#e5e7eb"><strong style="color:#f1f1f1">{total_cards} card(s) across {len(cart)} unique title(s):</strong></p>
        <ul style="margin:0 0 24px;padding-left:20px;color:#d1d5db">{items_li}</ul>
        <a href="https://loan.swu.guru/admin"
           style="display:inline-block;background:#f0b429;color:#000;padding:11px 24px;
                  border-radius:6px;text-decoration:none;font-weight:700;font-size:14px">
          View in Admin
        </a>
      </div>
    </div>"""
    for admin in LOAN_ADMINS:
        try:
            _loan_send_email(admin, f"New loan request #{oid} from {email}", notif_html)
        except Exception as exc:
            print(f"[LOAN ORDERS] notify {admin} failed: {exc}")

    return {"ok": True, "orderId": oid}


@app.get("/api/loan/orders")
def loan_orders_list(request: Request):
    email = _loan_session_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    orders = db.fetchall(
        "SELECT id, status, created_at, notes, event_date, return_date, days FROM loan_orders WHERE email = %s ORDER BY created_at DESC",
        [email],
    )
    return _loan_format_orders(orders)


# ── Admin ──────────────────────────────────────────────────────────────────────

@app.get("/api/loan/admin/orders")
def loan_admin_orders(request: Request):
    email = _loan_session_email(request)
    if not email or email not in LOAN_ADMINS:
        raise HTTPException(403, "Forbidden")
    orders = db.fetchall(
        "SELECT id, email, status, created_at, notes, event_date, return_date, days FROM loan_orders ORDER BY created_at DESC"
    )
    return _loan_format_orders(orders, include_email=True)


@app.patch("/api/loan/admin/orders/{order_id}")
def loan_admin_order_update(order_id: int, body: dict, request: Request):
    email = _loan_session_email(request)
    if not email or email not in LOAN_ADMINS:
        raise HTTPException(403, "Forbidden")

    cur = db.fetchone("SELECT status, email FROM loan_orders WHERE id = %s", [order_id])
    if not cur:
        raise HTTPException(404, "Order not found")
    old_status = cur["status"]
    new_status = body.get("status")
    if new_status is not None and new_status not in _LOAN_STATUSES:
        raise HTTPException(400, "Invalid status")

    # Days always follow the dates, whatever the client sent.
    from datetime import date as _date
    if "eventDate" in body or "returnDate" in body:
        try:
            sd = _date.fromisoformat(body["eventDate"]) if body.get("eventDate") else None
            ed = _date.fromisoformat(body["returnDate"]) if body.get("returnDate") else None
        except (TypeError, ValueError):
            raise HTTPException(400, "Invalid date")
        if sd and ed and (ed - sd).days < 1:
            raise HTTPException(400, "End date must be after start date")
        body["days"] = (ed - sd).days if sd and ed else None

    sets, params = [], []
    for field, col in [("status", "status"), ("notes", "notes"),
                       ("days", "days"), ("eventDate", "event_date"),
                       ("returnDate", "return_date")]:
        if field in body:
            sets.append(f"{col} = %s")
            params.append(body[field] or None)
    if sets:
        sets.append("updated_at = NOW()")
        params.append(order_id)
        db.execute(f"UPDATE loan_orders SET {', '.join(sets)} WHERE id = %s", params)

    # Inventory transitions
    if new_status and new_status != old_status:
        items = db.fetchall(
            "SELECT card_name, card_set, rarity, quantity FROM loan_order_items WHERE order_id = %s",
            [order_id],
        )
        if new_status == "active" and old_status != "active":
            for item in items:
                qty = item["quantity"] or 1
                db.execute(
                    "UPDATE loan_inventory SET quantity = GREATEST(0, quantity - %s) WHERE card_name = %s",
                    [qty, item["card_name"]],
                )
                db.execute(
                    """INSERT INTO loan_user_inventory(email, card_name, card_set, rarity, order_id, quantity)
                       VALUES (%s, %s, %s, %s, %s, %s)
                       ON CONFLICT (order_id, card_name) DO UPDATE
                         SET quantity = EXCLUDED.quantity, returned_at = NULL, checked_out_at = NOW()""",
                    [cur["email"], item["card_name"], item["card_set"], item["rarity"], order_id, qty],
                )
        elif old_status == "active":
            # Leaving "active" by any route (returned, cancelled, or reverted) puts the cards back.
            for item in items:
                qty = item["quantity"] or 1
                db.execute(
                    "UPDATE loan_inventory SET quantity = quantity + %s WHERE card_name = %s",
                    [qty, item["card_name"]],
                )
            db.execute(
                "UPDATE loan_user_inventory SET returned_at = NOW() WHERE order_id = %s AND returned_at IS NULL",
                [order_id],
            )

    return {"ok": True}


_LOAN_STATUSES = {"pending", "confirmed", "active", "returned", "cancelled"}


def _loan_format_orders(orders: list, include_email: bool = False) -> list:
    result = []
    for o in orders:
        items = db.fetchall(
            "SELECT card_name, card_set, rarity, market_price, daily_fee, quantity FROM loan_order_items WHERE order_id = %s ORDER BY id",
            [o["id"]],
        )
        entry = {
            "id":         o["id"],
            "status":     o["status"],
            "createdAt":  o["created_at"].isoformat(),
            "notes":      o["notes"],
            "eventDate":  o["event_date"].isoformat()  if o["event_date"]  else None,
            "returnDate": o["return_date"].isoformat() if o["return_date"] else None,
            "days":       o["days"],
            "items": [
                {
                    "cardName":    i["card_name"],
                    "cardSet":     i["card_set"],
                    "rarity":      i["rarity"],
                    "quantity":    i["quantity"],
                    "marketPrice": float(i["market_price"]) if i["market_price"] else None,
                    "dailyFee":    float(i["daily_fee"])    if i["daily_fee"]    else None,
                }
                for i in items
            ],
        }
        if include_email:
            entry["email"] = o["email"]
        result.append(entry)
    return result


# ── Inventory ──────────────────────────────────────────────────────────────────

@app.get("/api/loan/admin/inventory/stats")
def loan_admin_inventory_stats(request: Request):
    email = _loan_session_email(request)
    if not email or email not in LOAN_ADMINS:
        raise HTTPException(403, "Forbidden")
    stats = db.fetchone("""
        SELECT
            COUNT(*)        AS unique_cards,
            COALESCE(SUM(quantity), 0) AS total_copies
        FROM loan_inventory
    """)
    loaned = db.fetchone("""
        SELECT COALESCE(SUM(quantity), 0) AS loaned_out
        FROM loan_user_inventory
        WHERE returned_at IS NULL
    """)
    checked_out = db.fetchall("""
        SELECT uv.email, uv.card_name, uv.card_set, uv.rarity,
               uv.order_id, uv.quantity, uv.checked_out_at
        FROM loan_user_inventory uv
        WHERE uv.returned_at IS NULL
        ORDER BY uv.checked_out_at DESC
    """)
    return {
        "uniqueCards":  stats["unique_cards"],
        "totalCopies":  stats["total_copies"],
        "loanedOut":    loaned["loaned_out"],
        "checkedOut": [
            {
                "email":        r["email"],
                "cardName":     r["card_name"],
                "cardSet":      r["card_set"],
                "rarity":       r["rarity"],
                "quantity":     r["quantity"],
                "orderId":      r["order_id"],
                "checkedOutAt": r["checked_out_at"].isoformat(),
            }
            for r in checked_out
        ],
    }


@app.delete("/api/loan/admin/inventory")
def loan_admin_inventory_clear(request: Request):
    email = _loan_session_email(request)
    if not email or email not in LOAN_ADMINS:
        raise HTTPException(403, "Forbidden")
    db.execute("DELETE FROM loan_inventory")
    return {"ok": True}


@app.post("/api/loan/admin/inventory/upload")
def loan_admin_inventory_upload(body: dict, request: Request):
    email = _loan_session_email(request)
    if not email or email not in LOAN_ADMINS:
        raise HTTPException(403, "Forbidden")

    mode     = body.get("mode", "add")   # "replace" or "add"
    csv_text = body.get("csv", "").strip()
    if not csv_text:
        raise HTTPException(400, "No CSV data provided")

    reader = _csv.DictReader(io.StringIO(csv_text))
    rows = []
    for row in reader:
        if (row.get("Printing") or "Standard").strip() != "Standard":
            continue
        card     = (row.get("Card") or "").strip()
        subtitle = (row.get("Subtitle") or "").strip()
        name     = f"{card} - {subtitle}" if subtitle else card
        card_set = (row.get("Set") or "").strip()
        rarity   = (row.get("Rarity") or "").strip()
        try:
            qty = int(float(row.get("Quantity") or 0))
        except (ValueError, TypeError):
            qty = 0
        if name:
            rows.append((name, card_set, rarity, qty))

    if not rows:
        raise HTTPException(400, "No valid Standard rows found in CSV")

    if mode == "replace":
        db.execute("DELETE FROM loan_inventory")
        db.executemany(
            """INSERT INTO loan_inventory(card_name, card_set, rarity, quantity)
               VALUES (%s, %s, %s, %s)
               ON CONFLICT (card_name) DO UPDATE
                 SET quantity  = EXCLUDED.quantity,
                     card_set  = EXCLUDED.card_set,
                     rarity    = EXCLUDED.rarity""",
            rows,
        )
    else:
        db.executemany(
            """INSERT INTO loan_inventory(card_name, card_set, rarity, quantity)
               VALUES (%s, %s, %s, %s)
               ON CONFLICT (card_name) DO UPDATE
                 SET quantity = loan_inventory.quantity + EXCLUDED.quantity""",
            rows,
        )

    return {"ok": True, "processed": len(rows)}


@app.get("/admin")
def loan_admin_page(request: Request):
    host = request.headers.get("host", "")
    if not host.startswith("loan."):
        raise HTTPException(404)
    return FileResponse(LOAN_DIR / "admin.html")


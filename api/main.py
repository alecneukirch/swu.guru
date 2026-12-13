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
import traceback
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional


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

# Exponential time-decay for "Full" (unfiltered) stats.
# Half-life of 30 days: events from 30d ago count ~50%, 60d ~25%, 120d ~6%.
_DECAY_LAMBDA = 0.693147 / 30.0  # ln(2) / 30

BAN_LEADER = "Cad Bane, Still Faster than You"
_BL = BAN_LEADER.replace("'", "''")

def ban_snippets(ban: bool) -> tuple[str, str]:
    """Returns ("", matches_sql) WHERE fragments for Cad Bane exclusion.
    Standings filter is handled by the standings_no_bane materialized view via _tnames().
    """
    if not ban:
        return "", ""
    return (
        "",  # standings filter handled by standings_no_bane view
        f"AND p1_leader != '{_BL}' AND p2_leader != '{_BL}'"
    )


def decay_weight(event_alias: str = "e") -> str:
    """SQL expression for per-row exponential decay weight by event date.
    CURRENT_DATE - date yields an integer (days) in PostgreSQL.
    """
    return (
        f"EXP(-{_DECAY_LAMBDA:.6f} * "
        f"GREATEST((CURRENT_DATE - {event_alias}.date)::FLOAT, 0))"
    )


PQ_TIERS = ('Planetary Qualifier', 'Sector Qualifier', 'Regional Championship', 'Galactic Championship')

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

def _tnames(format: str, ban: bool = False) -> dict:
    """Return DB table/view names for the standard format."""
    return {
        "events":               "events",
        "standings":            "standings_no_bane" if ban else "standings",
        "decklist_cards":       "decklist_cards",
        "matches":              "matches",
        "mv_leader_stats":      "mv_leader_stats",
        "mv_card_leader_stats": "mv_card_leader_stats",
        "mv_card_copy_matrix":  "mv_card_copy_matrix",
    }

# ── Deck variant helpers ───────────────────────────────────────────────────────
# Some leaders have mono-aspect variant builds (e.g. Lando Buying Time Vigilance vs Heroic).
# The variant label is appended to standings.leader at scrape time. Strip it for card lookups.
_DECK_VARIANTS = ('Vigilance', 'Heroic')

def _canonical_leader(ldr: str) -> str:
    """Return the base leader string without any appended deck variant label."""
    for v in _DECK_VARIANTS:
        if ldr.endswith(' ' + v) and ', ' in ldr:
            return ldr[:-(len(v) + 1)]
    return ldr

# ── World-aware base group helpers ─────────────────────────────────────────────
# A world-specific group_key (e.g. 'vigilance__naboo') is only used when the
# standing's world column matches the world in the key; otherwise the deck falls
# back to the plain aspect bucket (e.g. 'vigilance__plain'). This separates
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
        " WHEN br.group_key ~ '^[a-z]+__(naboo|endor|kashyyyk|tatooine)$'"
        "   THEN regexp_replace(br.group_key, '__(naboo|endor|kashyyyk|tatooine)$', '__plain')"
        " WHEN br.group_key ~ '__plain$'"
        "   THEN COALESCE(br.aspect, {b})"
        " ELSE COALESCE(br.group_key, {b}) END")

def _bg(w: str, b: str, sid: str = "NULL") -> str: return _BG.format(w=w, b=b)
def _bk(w: str, b: str, sid: str = "NULL") -> str: return _BK.format(w=w, b=b)

SWT_JOIN = "LEFT JOIN standing_world_tag swt ON swt.standing_id = s.id"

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

@app.get("/no-bane", include_in_schema=False)
def no_bane():
    content = (FRONTEND_DIR / "index.html").read_text()
    inject = (
        "<script>window.__BAN_BANE=true;</script>"
        "<style>"
        "#ban-banner{display:block!important}"
        "</style>"
    )
    content = content.replace("</head>", inject + "</head>", 1)
    return Response(
        content=content,
        media_type="text/html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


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
def summary(format: str = Query("standard"), meta_id: Optional[str] = Query(None), days: Optional[int] = Query(None), ban: bool = Query(False), min_players: int = Query(0)):
    t = _tnames(format, ban)
    date_sql, date_params = meta_date_filter(meta_id, days)
    ban_s, ban_m = ban_snippets(ban)
    ban_m_alias = ban_m.replace("p1_leader", "m.p1_leader").replace("p2_leader", "m.p2_leader") if ban else ""
    mp_sql    = f"AND (e.player_count IS NULL OR e.player_count > %s)"  if min_players > 0 else ""
    mp_sql_ev = f"AND (ev.player_count IS NULL OR ev.player_count > %s)" if min_players > 0 else ""
    mp_p = [min_players] if min_players > 0 else []

    if date_sql:
        date_sql_ev = date_sql.replace("e.date", "ev.date").replace("e.event_level", "ev.event_level")
        row = db.fetchone(f"""
            SELECT
                (SELECT COUNT(*) FROM {t['events']} ev
                 WHERE 1=1 {date_sql_ev} {mp_sql_ev})                 AS total_events,
                COUNT(DISTINCT s.id)                                    AS total_standings,
                COUNT(DISTINCT s.leader) FILTER (WHERE s.leader IS NOT NULL)
                                                                        AS unique_leaders,
                COUNT(DISTINCT s.id) FILTER (WHERE s.has_decklist)     AS decklists_with_cards,
                MAX(e.date)                                             AS last_event_date,
                (SELECT COUNT(*) FROM {t['matches']} m
                 JOIN {t['events']} e ON e.id = m.event_id
                 WHERE 1=1 {date_sql} {mp_sql} {ban_m_alias})         AS total_matches
            FROM {t['events']} e
            LEFT JOIN {t['standings']} s ON s.event_id = e.id
            WHERE 1=1 {date_sql} AND e.date <= CURRENT_DATE {ban_s} {mp_sql}
        """, date_params + mp_p + date_params + mp_p + date_params + mp_p)
    else:
        ban_m_raw = f"AND m.p1_leader != '{_BL}' AND m.p2_leader != '{_BL}'" if ban else ""
        row = db.fetchone(f"""
            SELECT
                (SELECT COUNT(*) FROM {t['events']} WHERE date <= CURRENT_DATE)
                                                                       AS total_events,
                (SELECT COUNT(*) FROM {t['standings']})
                                                                       AS total_standings,
                (SELECT COUNT(DISTINCT leader) FROM {t['standings']} WHERE leader IS NOT NULL)
                                                                       AS unique_leaders,
                (SELECT COUNT(*) FROM {t['standings']} WHERE has_decklist)
                                                                       AS decklists_with_cards,
                (SELECT MAX(date) FROM {t['events']} WHERE date <= CURRENT_DATE)
                                                                       AS last_event_date,
                (SELECT COUNT(*) FROM {t['matches']} m WHERE 1=1 {ban_m_raw})
                                                                       AS total_matches
        """)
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

    t = _tnames(format)
    date_sql, date_params = meta_date_filter(meta_id, days, event_level)
    tier_sql, tier_params = tier_filter_sql(event_level)

    t8_having_raw = (
        "OR COUNT(DISTINCT s.id) FILTER "
        "(WHERE s.placement <= 8) >= 1"
    ) if or_has_t8 else ""
    t8_having_mv = "OR SUM(top8_count) >= 1" if or_has_t8 else ""

    # When meta filtering is active we need to recompute from raw standings
    # rather than the materialized view (which doesn't have event dates).
    if date_sql:
        rows = db.fetchall(f"""
            SELECT
                s.leader                                                AS leader,
                COUNT(DISTINCT s.id)::INT                               AS total_decks,
                COUNT(DISTINCT s.id) FILTER (
                    WHERE s.placement <= 8
                )::INT                                                  AS top8_count,
                COUNT(DISTINCT s.id) FILTER (
                    WHERE s.placement = 1
                )::INT                                                  AS wins
            FROM {t['standings']} s
            JOIN {t['events']} e ON e.id = s.event_id
            WHERE s.leader IS NOT NULL
              AND s.placement IS NOT NULL
              {date_sql}
            GROUP BY s.leader
            HAVING COUNT(DISTINCT s.id) >= %s {t8_having_raw}
            ORDER BY COUNT(DISTINCT s.id) DESC
        """, date_params + [min_decks])
        mw_rows = db.fetchall(f"""
            SELECT leader,
                SUM(mw)::FLOAT / NULLIF(SUM(mg), 0) AS match_win_rate,
                SUM(mg)::INT                          AS match_games
            FROM (
                SELECT event_id, p1_leader AS leader,
                    COUNT(*) FILTER (WHERE winner='p1')              AS mw,
                    COUNT(*) FILTER (WHERE winner IN ('p1','p2'))    AS mg
                FROM {t['matches']} WHERE p1_leader IS NOT NULL AND winner IN ('p1','p2')
                GROUP BY event_id, p1_leader
                UNION ALL
                SELECT event_id, p2_leader,
                    COUNT(*) FILTER (WHERE winner='p2'),
                    COUNT(*) FILTER (WHERE winner IN ('p1','p2'))
                FROM {t['matches']} WHERE p2_leader IS NOT NULL AND winner IN ('p1','p2')
                GROUP BY event_id, p2_leader
            ) ml
            JOIN {t['events']} e ON e.id = ml.event_id
            WHERE 1=1 {date_sql}
            GROUP BY leader
        """, date_params)
        mw_by_leader = {r['leader']: r for r in mw_rows}
        rows = [
            {**r,
             'match_win_rate': mw_by_leader.get(r['leader'], {}).get('match_win_rate'),
             'match_games':    mw_by_leader.get(r['leader'], {}).get('match_games', 0)}
            for r in rows
        ]
    elif decay:
        # Full dataset with exponential time-decay (half-life 30 days)
        w = decay_weight()
        t8_having_decay = (
            f"OR SUM({w}) FILTER "
            f"(WHERE s.placement <= 8) >= 0.5"
        ) if or_has_t8 else ""
        rows = db.fetchall(f"""
            SELECT
                s.leader,
                SUM({w})                                                    AS total_decks,
                COALESCE(SUM({w}) FILTER (
                    WHERE s.placement <= 8
                ), 0)                                                       AS top8_count,
                COALESCE(SUM({w}) FILTER (WHERE s.placement = 1), 0)       AS wins
            FROM {t['standings']} s
            JOIN {t['events']} e ON e.id = s.event_id
            WHERE s.leader IS NOT NULL
              AND s.placement IS NOT NULL
              AND e.date <= CURRENT_DATE
              {tier_sql}
            GROUP BY s.leader
            HAVING SUM({w}) >= %s {t8_having_decay}
            ORDER BY SUM({w}) DESC
        """, tier_params + [min_decks])
        # Match win rates — separate query to avoid standings×matches cross-join
        mw_rows = db.fetchall(f"""
            SELECT leader,
                SUM({w} * mw)::FLOAT / NULLIF(SUM({w} * mg), 0) AS match_win_rate,
                ROUND(SUM({w} * mg))::INT                        AS match_games
            FROM (
                SELECT event_id, p1_leader AS leader,
                    SUM(CASE WHEN winner='p1' THEN 1 ELSE 0 END) AS mw,
                    COUNT(*) AS mg
                FROM {t['matches']} WHERE p1_leader IS NOT NULL AND winner IN ('p1','p2')
                GROUP BY event_id, p1_leader
                UNION ALL
                SELECT event_id, p2_leader,
                    SUM(CASE WHEN winner='p2' THEN 1 ELSE 0 END),
                    COUNT(*)
                FROM {t['matches']} WHERE p2_leader IS NOT NULL AND winner IN ('p1','p2')
                GROUP BY event_id, p2_leader
            ) ml
            JOIN {t['events']} e ON e.id = ml.event_id
            WHERE e.date <= CURRENT_DATE
              {tier_sql}
            GROUP BY leader
        """, tier_params)
        mw_by_leader = {r['leader']: r for r in mw_rows}
        rows = [
            {**r,
             'match_win_rate': mw_by_leader.get(r['leader'], {}).get('match_win_rate'),
             'match_games':    mw_by_leader.get(r['leader'], {}).get('match_games', 0)}
            for r in rows
        ]
    else:
        # Full dataset, no decay — materialized view (fast path)
        rows = db.fetchall(f"""
            SELECT
                v.leader,
                v.total_decks,
                v.top8_count,
                v.wins,
                ROUND(ms.match_wins::numeric / NULLIF(ms.match_games, 0), 4) AS match_win_rate,
                COALESCE(ms.match_games, 0)::INT AS match_games
            FROM (
                SELECT leader,
                       SUM(total_decks)::INT AS total_decks,
                       SUM(top8_count)::INT  AS top8_count,
                       SUM(wins)::INT        AS wins
                FROM {t['mv_leader_stats']}
                GROUP BY leader
                HAVING SUM(total_decks) >= %s {t8_having_mv}
            ) v
            LEFT JOIN (
                SELECT leader,
                       SUM(mw)::INT AS match_wins,
                       SUM(mg)::INT AS match_games
                FROM (
                    SELECT p1_leader AS leader,
                           COUNT(*) FILTER (WHERE winner = 'p1') AS mw,
                           COUNT(*) FILTER (WHERE winner IN ('p1','p2')) AS mg
                    FROM {t['matches']} WHERE p1_leader IS NOT NULL AND winner IS NOT NULL
                    GROUP BY p1_leader
                    UNION ALL
                    SELECT p2_leader,
                           COUNT(*) FILTER (WHERE winner = 'p2'),
                           COUNT(*) FILTER (WHERE winner IN ('p1','p2'))
                    FROM {t['matches']} WHERE p2_leader IS NOT NULL AND winner IS NOT NULL
                    GROUP BY p2_leader
                ) t2 GROUP BY leader
            ) ms ON ms.leader = v.leader
            ORDER BY v.total_decks DESC
        """, [min_decks])

    if not rows:
        return []

    total_all_decks = sum(r["total_decks"] for r in rows)
    total_all_t8s   = sum(r["top8_count"]  for r in rows)
    meta_t8_rate    = (total_all_t8s / total_all_decks) if total_all_decks else 0

    # Percentile conversions — always from raw standings so both paths get them
    pct_rows = db.fetchall(f"""
        SELECT
            s.leader,
            ROUND(COUNT(DISTINCT s.id) FILTER (
                WHERE s.placement <= GREATEST(CEIL(e.player_count::numeric * 0.50)::INT, 1)
            )::numeric / NULLIF(COUNT(DISTINCT s.id), 0) / 0.50, 3) AS t50_conv,
            ROUND(COUNT(DISTINCT s.id) FILTER (
                WHERE s.placement <= GREATEST(CEIL(e.player_count::numeric * 0.25)::INT, 1)
            )::numeric / NULLIF(COUNT(DISTINCT s.id), 0) / 0.25, 3) AS t25_conv,
            ROUND(COUNT(DISTINCT s.id) FILTER (
                WHERE s.placement <= GREATEST(CEIL(e.player_count::numeric * 0.10)::INT, 1)
            )::numeric / NULLIF(COUNT(DISTINCT s.id), 0) / 0.10, 3) AS t10_conv,
            ROUND(COUNT(DISTINCT s.id) FILTER (
                WHERE s.placement <= GREATEST(CEIL(e.player_count::numeric * 0.01)::INT, 1)
            )::numeric / NULLIF(COUNT(DISTINCT s.id), 0) / 0.01, 3) AS t1_conv
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        WHERE s.leader IS NOT NULL
          AND s.placement IS NOT NULL
          {date_sql}
        GROUP BY s.leader
        HAVING COUNT(DISTINCT s.id) >= %s {t8_having_raw}
    """, date_params + [min_decks])
    pct_by_leader = {r['leader']: r for r in pct_rows}

    # Average HRI Premier rating of players who piloted each leader
    hri_rows = db.fetchall(f"""
        SELECT
            s.leader,
            ROUND(AVG(pi.hri_rating))::INT AS avg_hri_rating
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        JOIN player_id_map m ON m.melee_player_id = s.melee_player_id
            AND m.status != 'rejected'
        JOIN player_identities pi ON pi.id = m.identity_id
        WHERE s.leader IS NOT NULL
          AND s.placement IS NOT NULL
          AND pi.hri_rating IS NOT NULL
          {date_sql}
        GROUP BY s.leader
    """, date_params)
    hri_by_leader = {r['leader']: r['avg_hri_rating'] for r in hri_rows}

    # Avg HRI rating of T8 pilots only — basis for skill floor badge
    hri_t8_rows = db.fetchall(f"""
        SELECT
            s.leader,
            ROUND(AVG(pi.hri_rating))::INT AS avg_hri_rating_t8,
            COUNT(pi.hri_rating)           AS t8_rated_count
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        JOIN player_id_map m ON m.melee_player_id = s.melee_player_id
            AND m.status != 'rejected'
        JOIN player_identities pi ON pi.id = m.identity_id
        WHERE s.leader IS NOT NULL
          AND s.placement IS NOT NULL
          AND pi.hri_rating IS NOT NULL
          AND s.placement <= 8
          {date_sql}
        GROUP BY s.leader
    """, date_params)
    hri_t8_by_leader = {r['leader']: r for r in hri_t8_rows}

    # Global avg HRI across all pilots (leader-selection-agnostic baseline)
    global_hri_row = db.fetchone(f"""
        SELECT ROUND(AVG(pi.hri_rating))::INT AS global_avg_hri
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        JOIN player_id_map m ON m.melee_player_id = s.melee_player_id
            AND m.status != 'rejected'
        JOIN player_identities pi ON pi.id = m.identity_id
        WHERE s.leader IS NOT NULL
          AND s.placement IS NOT NULL
          AND pi.hri_rating IS NOT NULL
          {date_sql}
    """, date_params)
    global_avg_hri = global_hri_row['global_avg_hri'] if global_hri_row else None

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
        t8_rate = r["top8_count"] / r["total_decks"] if r["total_decks"] else 0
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
            "meta_share":        round(r["total_decks"] / total_all_decks, 4) if total_all_decks else 0,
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

    result.sort(key=lambda x: x["total_decks"], reverse=True)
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
    ban:         bool           = Query(False),
    event_level: Optional[str]  = Query(None),
    min_players: int             = Query(0),
):
    """
    Returns stats for each leader+base-group combo.
    Base groups use aspect/ability classification: plain, splash, force, or rare.
    """
    _ck = (meta_id, min_decks, or_has_t8, format, days, decay, ban, event_level, min_players)
    _ce = _by_base_cache.get(_ck)
    if _ce and _time.time() < _ce["ts"] + _LEADERS_TTL:
        return _ce["data"]

    t = _tnames(format, ban)
    date_sql, date_params = meta_date_filter(meta_id, days, event_level)
    tier_sql, tier_params = tier_filter_sql(event_level)
    ban_s, ban_m = ban_snippets(ban)
    mp_sql = f"AND (e.player_count IS NULL OR e.player_count > %s)" if min_players > 0 else ""
    mp_p   = [min_players] if min_players > 0 else []

    t8_having_raw = (
        "OR COUNT(DISTINCT s.id) FILTER "
        "(WHERE s.placement <= 8) >= 1"
    ) if or_has_t8 else ""
    t8_having_mv = "OR SUM(top8_count) >= 1" if or_has_t8 else ""

    if date_sql:
        rows = db.fetchall(f"""
            SELECT s.leader, s.base,
                   {_bg('s.world','s.base')} AS base_group,
                   {_bk('s.world','s.base')} AS base_key,
                   br.aspect     AS base_aspect,
                   COUNT(DISTINCT s.id)::INT AS total_decks,
                   COUNT(DISTINCT s.id) FILTER (
                       WHERE s.placement <= 8
                   )::INT AS top8_count,
                   COUNT(DISTINCT s.id) FILTER (WHERE s.placement = 1)::INT AS wins,
                   COALESCE(MAX(ms.match_wins),  0)::INT AS match_wins,
                   COALESCE(MAX(ms.match_games), 0)::INT AS match_games
            FROM {t['standings']} s
            JOIN {t['events']} e ON e.id = s.event_id
            LEFT JOIN base_reference br ON br.name = s.base
            LEFT JOIN (
                SELECT leader, base,
                       SUM(mw)::INT AS match_wins,
                       SUM(mg)::INT AS match_games
                FROM (
                    SELECT p1_leader AS leader, p1_base AS base,
                           COUNT(*) FILTER (WHERE winner = 'p1') AS mw,
                           COUNT(*) FILTER (WHERE winner IN ('p1','p2')) AS mg
                    FROM {t['matches']}
                    WHERE p1_leader IS NOT NULL AND p1_base IS NOT NULL AND winner IS NOT NULL
                    {ban_m}
                    GROUP BY p1_leader, p1_base
                    UNION ALL
                    SELECT p2_leader, p2_base,
                           COUNT(*) FILTER (WHERE winner = 'p2'),
                           COUNT(*) FILTER (WHERE winner IN ('p1','p2'))
                    FROM {t['matches']}
                    WHERE p2_leader IS NOT NULL AND p2_base IS NOT NULL AND winner IS NOT NULL
                    {ban_m}
                    GROUP BY p2_leader, p2_base
                ) t2 GROUP BY leader, base
            ) ms ON ms.leader = s.leader AND ms.base = s.base
            WHERE s.leader IS NOT NULL AND s.base IS NOT NULL
              AND s.placement IS NOT NULL
              {date_sql} {ban_s} {mp_sql}
            GROUP BY s.leader, s.base, br.label, br.group_key, br.aspect, s.world
            HAVING COUNT(DISTINCT s.id) >= %s {t8_having_raw}
        """, date_params + mp_p + [min_decks])
    elif decay or ban:
        # Full dataset with exponential time-decay (half-life 30 days).
        # Also used when ban=True: MV has stale pre-computed top8_count, so bypass it.
        w = decay_weight()
        t8_having_decay = (
            f"OR SUM({w}) FILTER "
            f"(WHERE s.placement <= 8) >= 0.5"
        ) if or_has_t8 else ""
        rows = db.fetchall(f"""
            SELECT
                s.leader,
                s.base,
                {_bg('s.world','s.base')} AS base_group,
                {_bk('s.world','s.base')} AS base_key,
                br.aspect     AS base_aspect,
                SUM({w})                                                    AS total_decks,
                COALESCE(SUM({w}) FILTER (
                    WHERE s.placement <= 8
                ), 0)                                                       AS top8_count,
                COALESCE(SUM({w}) FILTER (WHERE s.placement = 1), 0)       AS wins
            FROM {t['standings']} s
            JOIN {t['events']} e ON e.id = s.event_id
            LEFT JOIN base_reference br ON br.name = s.base
            WHERE s.leader IS NOT NULL AND s.base IS NOT NULL
              AND s.placement IS NOT NULL
              AND e.date <= CURRENT_DATE
              {tier_sql}
              {ban_s}
            GROUP BY s.leader, s.base, br.label, br.group_key, br.aspect, s.world
            HAVING SUM({w}) >= %s {t8_having_decay}
        """, tier_params + [min_decks])
        # Match win rates by leader+base — separate query
        mw_rows = db.fetchall(f"""
            SELECT leader, base,
                SUM({w} * mw)::FLOAT / NULLIF(SUM({w} * mg), 0) AS match_win_rate,
                ROUND(SUM({w} * mg))::INT                        AS match_games
            FROM (
                SELECT event_id, p1_leader AS leader, p1_base AS base,
                    SUM(CASE WHEN winner='p1' THEN 1 ELSE 0 END) AS mw,
                    COUNT(*) AS mg
                FROM {t['matches']} WHERE p1_leader IS NOT NULL AND p1_base IS NOT NULL AND winner IN ('p1','p2')
                {ban_m}
                GROUP BY event_id, p1_leader, p1_base
                UNION ALL
                SELECT event_id, p2_leader, p2_base,
                    SUM(CASE WHEN winner='p2' THEN 1 ELSE 0 END),
                    COUNT(*)
                FROM {t['matches']} WHERE p2_leader IS NOT NULL AND p2_base IS NOT NULL AND winner IN ('p1','p2')
                {ban_m}
                GROUP BY event_id, p2_leader, p2_base
            ) ml
            JOIN {t['events']} e ON e.id = ml.event_id
            WHERE e.date <= CURRENT_DATE
              {tier_sql}
            GROUP BY leader, base
        """, tier_params)
        mw_by_lb = {(r['leader'], r['base']): r for r in mw_rows}
        rows = [
            {**r,
             'match_wins':  (mw_by_lb.get((r['leader'], r['base']), {}).get('match_win_rate') or 0)
                            * (mw_by_lb.get((r['leader'], r['base']), {}).get('match_games') or 0),
             'match_games': mw_by_lb.get((r['leader'], r['base']), {}).get('match_games', 0)}
            for r in rows
        ]
    else:
        # Full dataset, no decay — materialized view (fast path)
        rows = db.fetchall(f"""
            SELECT v.leader, v.base,
                   {_bg('v.world','v.base')} AS base_group,
                   {_bk('v.world','v.base')} AS base_key,
                   br.aspect     AS base_aspect,
                   v.total_decks, v.top8_count, v.wins,
                   COALESCE(ms.match_wins,  0)::INT AS match_wins,
                   COALESCE(ms.match_games, 0)::INT AS match_games
            FROM (
                SELECT leader, base, world,
                       SUM(total_decks)::INT AS total_decks,
                       SUM(top8_count)::INT  AS top8_count,
                       SUM(wins)::INT        AS wins
                FROM {t['mv_leader_stats']}
                WHERE leader IS NOT NULL AND base IS NOT NULL
                GROUP BY leader, base, world
                HAVING SUM(total_decks) >= %s {t8_having_mv}
            ) v
            LEFT JOIN base_reference br ON br.name = v.base
            LEFT JOIN (
                SELECT leader, base,
                       SUM(mw)::INT AS match_wins,
                       SUM(mg)::INT AS match_games
                FROM (
                    SELECT p1_leader AS leader, p1_base AS base,
                           COUNT(*) FILTER (WHERE winner = 'p1') AS mw,
                           COUNT(*) FILTER (WHERE winner IN ('p1','p2')) AS mg
                    FROM {t['matches']}
                    WHERE p1_leader IS NOT NULL AND p1_base IS NOT NULL AND winner IS NOT NULL
                    {ban_m}
                    GROUP BY p1_leader, p1_base
                    UNION ALL
                    SELECT p2_leader, p2_base,
                           COUNT(*) FILTER (WHERE winner = 'p2'),
                           COUNT(*) FILTER (WHERE winner IN ('p1','p2'))
                    FROM {t['matches']}
                    WHERE p2_leader IS NOT NULL AND p2_base IS NOT NULL AND winner IS NOT NULL
                    {ban_m}
                    GROUP BY p2_leader, p2_base
                ) t2 GROUP BY leader, base
            ) ms ON ms.leader = v.leader AND ms.base = v.base
        """, [min_decks])

    if not rows:
        return []

    # Compute meta-wide T8 rate for conversion denominator
    total_all_decks = sum(r['total_decks'] for r in rows)
    total_all_t8s   = sum(r['top8_count']  for r in rows)
    meta_t8_rate    = (total_all_t8s / total_all_decks) if total_all_decks else 0

    # Avg HRI Premier rating per (leader, base) — weighted into combo groups below
    hri_rows = db.fetchall(f"""
        SELECT
            s.leader,
            s.base,
            ROUND(AVG(pi.hri_rating))::INT AS avg_hri_rating,
            COUNT(pi.hri_rating)           AS rated_count
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        JOIN player_id_map m ON m.melee_player_id = s.melee_player_id
            AND m.status != 'rejected'
        JOIN player_identities pi ON pi.id = m.identity_id
        WHERE s.leader IS NOT NULL AND s.base IS NOT NULL
          AND s.placement IS NOT NULL
          AND pi.hri_rating IS NOT NULL
          {date_sql} {ban_s}
        GROUP BY s.leader, s.base
    """, date_params)
    hri_by_pair = {(r['leader'], r['base']): r for r in hri_rows}

    # Avg HRI rating of T8 pilots per (leader, base) — basis for skill floor badge
    hri_t8_rows = db.fetchall(f"""
        SELECT
            s.leader,
            s.base,
            ROUND(AVG(pi.hri_rating))::INT AS avg_hri_rating_t8,
            COUNT(pi.hri_rating)           AS t8_rated_count
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        JOIN player_id_map m ON m.melee_player_id = s.melee_player_id
            AND m.status != 'rejected'
        JOIN player_identities pi ON pi.id = m.identity_id
        WHERE s.leader IS NOT NULL AND s.base IS NOT NULL
          AND s.placement IS NOT NULL
          AND pi.hri_rating IS NOT NULL
          AND s.placement <= 8
          {date_sql} {ban_s}
        GROUP BY s.leader, s.base
    """, date_params)
    hri_t8_by_pair = {(r['leader'], r['base']): r for r in hri_t8_rows}

    # Global avg HRI across all pilots (leader-selection-agnostic baseline)
    global_hri_row = db.fetchone(f"""
        SELECT ROUND(AVG(pi.hri_rating))::INT AS global_avg_hri
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        JOIN player_id_map m ON m.melee_player_id = s.melee_player_id
            AND m.status != 'rejected'
        JOIN player_identities pi ON pi.id = m.identity_id
        WHERE s.leader IS NOT NULL
          AND s.placement IS NOT NULL
          AND pi.hri_rating IS NOT NULL
          {date_sql} {ban_s}
    """, date_params)
    global_avg_hri = global_hri_row['global_avg_hri'] if global_hri_row else None

    # Aggregate by leader + base group
    groups: dict = {}
    for r in rows:
        grp_key   = r['base_key']   or r['base']
        grp_lbl   = r['base_group'] or r['base']
        aspect    = r['base_aspect'] or 'none'
        # Variant leaders (Lando Heroic/Vigilance) already encode their build:
        # don't split them by base trait group — one row per variant.
        if _canonical_leader(r['leader']) != r['leader']:
            grp_key, grp_lbl = '*', 'All bases'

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
                '_match_wins':      0,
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
        groups[combo_key]['_match_wins']  += r.get('match_wins')  or 0
        groups[combo_key]['_match_games'] += r.get('match_games') or 0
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
        t8_rate = g['top8_count'] / g['total_decks'] if g['total_decks'] else 0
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
            'meta_share':        round(g['total_decks'] / total_all_decks, 4) if total_all_decks else 0,
            't8_rate':           round(t8_rate, 4),
            'conversion':        conversion,
            'match_win_rate':    round(g['_match_wins'] / g['_match_games'], 4) if g['_match_games'] else None,
            'match_games':       g['_match_games'],
            'avg_hri_rating':    avg_hri,
            'avg_hri_rating_t8': avg_hri_t8,
            'skill_delta':       skill_delta,
            'skill_badge':       skill_badge,
        })

    result.sort(key=lambda x: x['total_decks'], reverse=True)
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
):
    """
    Returns [{label, aspect, bases}] for a single leader.
    Used by the frontend to resolve a base_group display label → raw base names
    when routing from a URL that only carries base_group.
    """
    t = _tnames(format)
    date_sql, date_params = meta_date_filter(meta_id, days, event_level)
    tier_sql, tier_params = tier_filter_sql(event_level)

    if date_sql:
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
              {date_sql}
            GROUP BY s.base, br.label, br.group_key, br.aspect, s.world
        """, [leader] + date_params)
    else:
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
              AND e.date <= CURRENT_DATE
              {tier_sql}
            GROUP BY s.base, br.label, br.group_key, br.aspect, s.world
        """, [leader] + tier_params)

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
    base_group: Optional[str] = Query(None, description="Comma-separated base names to filter by"),
    format:      str            = Query("standard"),
    days:        Optional[int]  = Query(None),
    decay:       bool           = Query(True),
    event_level: Optional[str]  = Query(None),
):
    """Hero stats for the leader page header. Supports base group filtering."""
    t = _tnames(format)
    date_sql, date_params = meta_date_filter(meta_id, days, event_level)
    tier_sql, tier_params = tier_filter_sql(event_level)
    base_names = [b.strip() for b in base_group.split('|') if b.strip()] if base_group else []

    if base_names:
        base_filter = "AND s.base = ANY(%s::text[])"
        base_params = [base_names]
    else:
        base_filter = ""
        base_params = []

    if date_sql:
        row = db.fetchone(f"""
            SELECT
                s.leader,
                COUNT(DISTINCT s.id)::INT AS total_decks,
                COUNT(DISTINCT s.id) FILTER (
                    WHERE s.placement <= 8
                )::INT AS top8_count,
                COUNT(DISTINCT s.id) FILTER (
                    WHERE s.placement <= 16
                )::INT AS top16_count,
                COUNT(DISTINCT s.id) FILTER (WHERE s.placement = 1)::INT AS wins
            FROM {t['standings']} s
            JOIN {t['events']} e ON e.id = s.event_id
            WHERE s.leader = %s AND s.placement IS NOT NULL
              {date_sql} {base_filter}
            GROUP BY s.leader
        """, [leader] + date_params + base_params)

        meta = db.fetchone(f"""
            SELECT COUNT(DISTINCT s.id) AS all_decks,
                   COUNT(DISTINCT s.id) FILTER (
                       WHERE s.placement <= 8
                   ) AS all_t8s
            FROM {t['standings']} s
            JOIN {t['events']} e ON e.id = s.event_id
            WHERE s.leader IS NOT NULL AND s.placement IS NOT NULL
              {date_sql}
        """, date_params)
    elif decay:
        w = decay_weight()
        row = db.fetchone(f"""
            SELECT
                s.leader,
                SUM({w})                                                              AS total_decks,
                COALESCE(SUM({w}) FILTER (
                    WHERE s.placement <= 8
                ), 0)                                                                 AS top8_count,
                COALESCE(SUM({w}) FILTER (
                    WHERE s.placement <= 16
                ), 0)                                                                 AS top16_count,
                COALESCE(SUM({w}) FILTER (WHERE s.placement = 1), 0)                 AS wins
            FROM {t['standings']} s
            JOIN {t['events']} e ON e.id = s.event_id
            WHERE s.leader = %s AND s.placement IS NOT NULL AND e.date <= CURRENT_DATE
              {base_filter} {tier_sql}
            GROUP BY s.leader
        """, [leader] + base_params + tier_params)

        meta = db.fetchone(f"""
            SELECT SUM({w}) AS all_decks,
                   COALESCE(SUM({w}) FILTER (
                       WHERE s.placement <= 8
                   ), 0) AS all_t8s
            FROM {t['standings']} s
            JOIN {t['events']} e ON e.id = s.event_id
            WHERE s.leader IS NOT NULL AND s.placement IS NOT NULL AND e.date <= CURRENT_DATE
              {tier_sql}
        """, tier_params)
    else:
        row = db.fetchone(f"""
            SELECT leader,
                   SUM(total_decks)::INT  AS total_decks,
                   SUM(top8_count)::INT   AS top8_count,
                   SUM(top16_count)::INT  AS top16_count,
                   SUM(wins)::INT         AS wins
            FROM {t['mv_leader_stats']}
            WHERE leader = %s
            GROUP BY leader
        """, [leader])

        meta = db.fetchone(f"""
            SELECT SUM(total_decks) AS all_decks, SUM(top8_count) AS all_t8s
            FROM {t['mv_leader_stats']}
        """)

    if not row:
        raise HTTPException(404, f"Leader '{leader}' not found")

    meta_t8_rate = (meta["all_t8s"] / meta["all_decks"]) if meta and meta["all_decks"] else 0
    t8_rate      = row["top8_count"] / row["total_decks"] if row["total_decks"] else 0
    conversion   = round(t8_rate / meta_t8_rate, 3) if meta_t8_rate else None

    pct = db.fetchone(f"""
        SELECT
            ROUND(COUNT(DISTINCT s.id) FILTER (
                WHERE s.placement <= GREATEST(CEIL(e.player_count::numeric * 0.50)::INT, 1)
            )::numeric / NULLIF(COUNT(DISTINCT s.id), 0) / 0.50, 3) AS t50_conv,
            ROUND(COUNT(DISTINCT s.id) FILTER (
                WHERE s.placement <= GREATEST(CEIL(e.player_count::numeric * 0.25)::INT, 1)
            )::numeric / NULLIF(COUNT(DISTINCT s.id), 0) / 0.25, 3) AS t25_conv,
            ROUND(COUNT(DISTINCT s.id) FILTER (
                WHERE s.placement <= GREATEST(CEIL(e.player_count::numeric * 0.10)::INT, 1)
            )::numeric / NULLIF(COUNT(DISTINCT s.id), 0) / 0.10, 3) AS t10_conv,
            ROUND(COUNT(DISTINCT s.id) FILTER (
                WHERE s.placement <= GREATEST(CEIL(e.player_count::numeric * 0.01)::INT, 1)
            )::numeric / NULLIF(COUNT(DISTINCT s.id), 0) / 0.01, 3) AS t1_conv
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        WHERE s.leader = %s
          AND s.placement IS NOT NULL
          {date_sql} {base_filter}
    """, [leader] + date_params + base_params)

    return {
        **row,
        "t8_rate":    round(t8_rate, 4),
        "conversion": conversion,
        "t50_conv":   float(pct['t50_conv']) if pct and pct.get('t50_conv') is not None else None,
        "t25_conv":   float(pct['t25_conv']) if pct and pct.get('t25_conv') is not None else None,
        "t10_conv":   float(pct['t10_conv']) if pct and pct.get('t10_conv') is not None else None,
        "t1_conv":    float(pct['t1_conv'])  if pct and pct.get('t1_conv')  is not None else None,
    }




_bases_cache: dict = {}  # key: (leader, meta_id) → list
_leader_image_cache: dict = {}  # key: leader_name → row

@app.get("/api/leader/{leader}/bases")
def leader_bases(
    leader:  str,
    meta_id: Optional[str] = Query(None),
    format:  str            = Query("standard"),
    days:    Optional[int]  = Query(None),
):
    """
    Returns base groups (not individual bases) for the filter dropdown.
    Each group covers all bases that share the same aspect color, rarity tier,
    and whether they have a special ability, since these are functionally
    interchangeable from a deckbuilding perspective.
    """
    cache_key = (leader, meta_id or '', format, days)
    if cache_key in _bases_cache:
        return _bases_cache[cache_key]

    t = _tnames(format)
    date_sql, date_params = meta_date_filter(meta_id, days)

    # Get individual base counts from standings, with group info from base_reference
    if date_sql:
        rows = db.fetchall(f"""
            SELECT s.base,
                   {_bg('s.world','s.base')} AS base_group,
                   {_bk('s.world','s.base')} AS base_key,
                   br.aspect    AS base_aspect,
                   COUNT(DISTINCT s.id)::INT AS decks,
                   COUNT(DISTINCT s.id) FILTER (
                       WHERE s.placement <= 8
                   )::INT AS top8_count
            FROM {t['standings']} s
            JOIN {t['events']} e ON e.id = s.event_id
            LEFT JOIN base_reference br ON br.name = s.base
            WHERE s.leader = %s AND s.base IS NOT NULL
              AND s.placement IS NOT NULL
              {date_sql}
            GROUP BY s.base, br.label, br.group_key, br.aspect, s.world
        """, [leader] + date_params)
    else:
        rows = db.fetchall(f"""
            SELECT v.base,
                   {_bg('v.world','v.base')} AS base_group,
                   {_bk('v.world','v.base')} AS base_key,
                   br.aspect    AS base_aspect,
                   SUM(v.total_decks)::INT AS decks,
                   SUM(v.top8_count)::INT  AS top8_count
            FROM {t['mv_leader_stats']} v
            LEFT JOIN base_reference br ON br.name = v.base
            WHERE v.leader = %s AND v.base IS NOT NULL
            GROUP BY v.base, v.world, br.label, br.group_key, br.aspect
        """, [leader])

    if not rows:
        return []

    # Aggregate into groups
    groups: dict = {}
    for r in rows:
        base_name = r.get('base')
        if not base_name:
            continue
        key   = r['base_key']   or base_name
        label = r['base_group'] or base_name

        if key not in groups:
            groups[key] = {
                'group_key': key,
                'label':     label,
                'aspect':    r['base_aspect'] or 'none',
                'decks':       0,
                'top8_count':  0,
                'bases':       [],
            }
        groups[key]['decks']      += r['decks']
        groups[key]['top8_count'] += r['top8_count']
        groups[key]['bases'].append(base_name)

    result = sorted(groups.values(), key=lambda g: -g['decks'])
    for g in result:
        total = g['decks']
        g['t8_rate'] = round(g['top8_count'] / total, 4) if total else 0
    _bases_cache[cache_key] = result
    return result


@app.get("/api/leader/{leader}/cards")
def leader_cards(
    leader:       str,
    base_group:   Optional[str]  = Query(None, description="Comma-separated list of base names from a base group"),
    meta_id:      Optional[str]  = Query(None),
    is_sideboard: Optional[bool] = Query(None),
    min_decks:    int             = Query(1),
    top8_only:    bool            = Query(False),
    elo_bucket:   Optional[int]   = Query(None, description="Filter to decks where pilot ELO bucket equals this value"),
    bucket:       int             = Query(100,  description="ELO bucket size used when elo_bucket is set"),
    format:       str             = Query("standard"),
    days:         Optional[int]   = Query(None),
    decay:        bool            = Query(True),
    ban:          bool            = Query(False),
    event_level:  Optional[str]   = Query(None),
):
    """
    Card list for a leader with inclusion %, avg copies, T8 conversion.
    base_group is a comma-separated list of base names (all belonging to the same
    group — same aspect/ability/rarity) so they can be filtered together.
    top8_only restricts the deck universe to only decks that made top 8.
    """
    t = _tnames(format, ban)
    date_sql, date_params = meta_date_filter(meta_id, days, event_level)
    tier_sql, tier_params = tier_filter_sql(event_level)
    base_names  = [b.strip() for b in base_group.split('|') if b.strip()] if base_group else []
    sb_filter   = "" if is_sideboard is None else ("AND dc.is_sideboard = true" if is_sideboard else "AND dc.is_sideboard = false")
    base_filter = "AND s.base = ANY(%s::text[])" if base_names else ""
    base_params = [base_names] if base_names else []
    t8_filter   = "AND s.placement <= 8" if top8_only else ""
    elo_join    = ""
    elo_filter  = ""
    if elo_bucket is not None:
        elo_join   = """
                JOIN player_id_map pm ON pm.melee_player_id = s.melee_player_id AND pm.status != 'rejected'
                JOIN player_identities pi ON pi.id = pm.identity_id"""
        elo_filter = f"AND (FLOOR(pi.hri_rating / {int(bucket)}::float) * {int(bucket)})::INT = {int(elo_bucket)}"

    if date_sql:
        rows = db.fetchall(f"""
            WITH leader_totals AS (
                SELECT
                    COUNT(DISTINCT s.id)::INT                                       AS leader_total_decks,
                    COUNT(DISTINCT s.id) FILTER (
                        WHERE s.placement <= 8
                    )::INT                                                           AS leader_total_t8s
                FROM {t['standings']} s
                JOIN {t['events']} e ON e.id = s.event_id
                JOIN (SELECT DISTINCT standing_id FROM {t['decklist_cards']}) dc_any
                    ON dc_any.standing_id = s.id
                {elo_join}
                WHERE s.leader = %s
                  AND s.placement IS NOT NULL
                  {date_sql} {base_filter} {t8_filter} {elo_filter}
            ),
            card_stats AS (
                SELECT
                    dc.card_name,
                    dc.is_sideboard,
                    COUNT(DISTINCT s.id)::INT                                       AS deck_count,
                    ROUND(SUM(dc.quantity)::numeric / NULLIF(COUNT(DISTINCT s.id),0)::numeric, 2) AS avg_copies,
                    COUNT(DISTINCT s.id) FILTER (
                        WHERE s.placement <= 8
                    )::INT                                                           AS t8_count
                FROM {t['decklist_cards']} dc
                JOIN {t['standings']} s ON s.id = dc.standing_id
                JOIN {t['events']} e ON e.id = s.event_id
                {elo_join}
                WHERE s.leader = %s
                  AND s.placement IS NOT NULL
                  {date_sql} {base_filter} {sb_filter} {t8_filter} {elo_filter}
                GROUP BY dc.card_name, dc.is_sideboard
                HAVING COUNT(DISTINCT s.id) >= %s
            )
            SELECT
                cs.card_name,
                cs.is_sideboard,
                cs.deck_count,
                cs.avg_copies,
                cs.t8_count,
                lt.leader_total_decks,
                lt.leader_total_t8s,
                ROUND(cs.deck_count::numeric / NULLIF(lt.leader_total_decks,0)::numeric, 4) AS inclusion_rate,
                ROUND(cs.t8_count::numeric   / NULLIF(cs.deck_count,0)::numeric, 4)         AS card_t8_rate,
                ROUND(lt.leader_total_t8s::numeric / NULLIF(lt.leader_total_decks,0)::numeric, 4) AS baseline_t8_rate,
                ROUND(
                    (cs.t8_count::numeric / NULLIF(cs.deck_count,0)::numeric)
                    / NULLIF(lt.leader_total_t8s::numeric / NULLIF(lt.leader_total_decks,0)::numeric, 0),
                4) AS conversion,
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
        """, [leader] + date_params + base_params + [leader] + date_params + base_params + [min_decks])

    elif decay:
        w = decay_weight()
        rows = db.fetchall(f"""
            WITH leader_totals AS (
                SELECT
                    SUM({w})                                                              AS leader_total_decks,
                    COALESCE(SUM({w}) FILTER (
                        WHERE s.placement <= 8
                    ), 0)                                                                 AS leader_total_t8s
                FROM {t['standings']} s
                JOIN {t['events']} e ON e.id = s.event_id
                JOIN (SELECT DISTINCT standing_id FROM {t['decklist_cards']}) dc_any
                    ON dc_any.standing_id = s.id
                {elo_join}
                WHERE s.leader = %s AND s.placement IS NOT NULL AND e.date <= CURRENT_DATE
                  {base_filter} {t8_filter} {elo_filter} {tier_sql}
            ),
            card_stats AS (
                SELECT
                    dc.card_name,
                    dc.is_sideboard,
                    COUNT(DISTINCT s.id)                                                  AS raw_deck_count,
                    SUM({w})                                                              AS deck_count,
                    SUM(dc.quantity * {w}) / NULLIF(SUM({w}), 0)                         AS avg_copies,
                    COALESCE(SUM({w}) FILTER (
                        WHERE s.placement <= 8
                    ), 0)                                                                 AS t8_count
                FROM {t['decklist_cards']} dc
                JOIN {t['standings']} s ON s.id = dc.standing_id
                JOIN {t['events']} e ON e.id = s.event_id
                {elo_join}
                WHERE s.leader = %s AND s.placement IS NOT NULL AND e.date <= CURRENT_DATE
                  {base_filter} {sb_filter} {t8_filter} {elo_filter} {tier_sql}
                GROUP BY dc.card_name, dc.is_sideboard
                HAVING COUNT(DISTINCT s.id) >= %s
            )
            SELECT
                cs.card_name,
                cs.is_sideboard,
                ROUND(cs.deck_count::numeric, 1)                                          AS deck_count,
                ROUND(cs.avg_copies::numeric, 2)                                          AS avg_copies,
                ROUND(cs.t8_count::numeric, 1)                                            AS t8_count,
                lt.leader_total_decks,
                lt.leader_total_t8s,
                ROUND((cs.deck_count / NULLIF(lt.leader_total_decks, 0))::numeric, 4)     AS inclusion_rate,
                ROUND((cs.t8_count   / NULLIF(cs.deck_count, 0))::numeric, 4)             AS card_t8_rate,
                ROUND((lt.leader_total_t8s / NULLIF(lt.leader_total_decks, 0))::numeric, 4) AS baseline_t8_rate,
                ROUND(
                    ((cs.t8_count / NULLIF(cs.deck_count, 0))
                    / NULLIF(lt.leader_total_t8s / NULLIF(lt.leader_total_decks, 0), 0))::numeric,
                4)                                                                         AS conversion,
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
        """, [leader] + base_params + tier_params + [leader] + base_params + tier_params + [min_decks])

    else:
        # Fast path: serve from materialized view (no decay)
        params: list = [leader, min_decks]
        filters = "AND leader = %s AND deck_count >= %s"
        if is_sideboard is not None:
            filters += " AND is_sideboard = %s"
            params.append(is_sideboard)
        rows = db.fetchall(f"""
            SELECT
                m.card_name, m.is_sideboard, m.deck_count, m.avg_copies,
                m.t8_count, m.leader_total_decks, m.leader_total_t8s,
                m.inclusion_rate, m.card_t8_rate, m.baseline_t8_rate, m.conversion,
                COALESCE(c.type, 'Unit') AS card_type,
                COALESCE(c.cost, 0)      AS cost,
                c.arena                  AS arena,
                c.aspects                AS aspects
            FROM {t['mv_card_leader_stats']} m
            LEFT JOIN (
                SELECT DISTINCT ON (name, COALESCE(subtitle,''))
                    name, subtitle, type, cost, arena, aspects
                FROM cards
                WHERE variant_type = 'Standard'
                  AND is_leader = false
                  AND is_base   = false
                ORDER BY name, COALESCE(subtitle,''), set_code DESC
            ) c ON c.name = SPLIT_PART(m.card_name, ' | ', 1)
                AND (
                    SPLIT_PART(m.card_name, ' | ', 2) = ''
                    OR c.subtitle = SPLIT_PART(m.card_name, ' | ', 2)
                )
            WHERE 1=1 {filters}
              AND c.type IS NOT NULL
            ORDER BY m.inclusion_rate DESC, m.deck_count DESC
        """, params)

    # Attach per-card match win rate (unweighted — not in the materialized views)
    # Group by is_sideboard so main-deck and sideboard tiles get separate MWR values.
    if rows:
        card_names = list({r['card_name'] for r in rows})
        mwr_rows = db.fetchall(f"""
            SELECT dc.card_name,
                   dc.is_sideboard,
                   SUM(p.mw)::INT AS wins,
                   SUM(p.mg)::INT AS games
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
              {date_sql if date_sql else "AND e.date <= CURRENT_DATE"}
              {base_filter}
            GROUP BY dc.card_name, dc.is_sideboard
        """, [leader, card_names] + (date_params if date_sql else []) + base_params)

        mwr_map = {
            (r['card_name'], r['is_sideboard']): round(r['wins'] / r['games'], 4) if r.get('games') else None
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

        if date_sql:
            _base_rows = db.fetchall(f"""
                SELECT COALESCE(cb.aspects, '{{}}') AS base_asp, COUNT(DISTINCT s.id)::INT AS cnt
                FROM {t['standings']} s
                JOIN {t['events']} e ON e.id = s.event_id
                LEFT JOIN cards cb ON cb.name = s.base AND cb.is_base = TRUE AND cb.variant_type = 'Standard'
                WHERE s.leader = %s AND s.placement IS NOT NULL
                  {date_sql} {base_filter} {t8_filter} {elo_filter}
                GROUP BY cb.aspects
            """, [leader] + date_params + base_params)
        else:
            _w = decay_weight()
            _base_rows = db.fetchall(f"""
                SELECT COALESCE(cb.aspects, '{{}}') AS base_asp, SUM({_w}) AS cnt
                FROM {t['standings']} s
                JOIN {t['events']} e ON e.id = s.event_id
                LEFT JOIN cards cb ON cb.name = s.base AND cb.is_base = TRUE AND cb.variant_type = 'Standard'
                {elo_join}
                WHERE s.leader = %s AND s.placement IS NOT NULL AND e.date <= CURRENT_DATE
                  {base_filter} {t8_filter} {elo_filter} {tier_sql}
                GROUP BY cb.aspects
            """, [leader] + base_params + tier_params)

        for row in rows:
            card_asp = frozenset(row.get('aspects') or [])
            in_color = sum(
                float(br['cnt'])
                for br in _base_rows
                if card_asp <= (leader_asp | frozenset(br['base_asp'] or []))
            )
            row['in_color_total'] = round(in_color, 1)
            raw = float(row['deck_count']) / in_color if in_color else None
            row['in_color_rate']  = round(min(1.0, raw), 4) if raw is not None else None

    return rows


# =============================================================================
#  CARD DETAIL  —  Powers the card modal
# =============================================================================

@app.get("/api/card/{card_name}/by-leader")
def card_by_leader(
    card_name: str,
    format:    str           = Query("standard"),
    meta_id:   Optional[str] = Query(None),
    days:      Optional[int] = Query(None),
    ban:       bool          = Query(False),
):
    """
    For a single card: performance broken down by each leader.
    Used for the 'Conversion by Legend' section in the card modal.
    """
    t = _tnames(format, ban)
    date_sql, date_params = meta_date_filter(meta_id, days)

    rows = db.fetchall(f"""
        WITH leader_totals AS (
            SELECT
                s.leader,
                COALESCE(br.group_key, s.base) AS base_key,
                COALESCE(br.label, s.base)     AS base_group,
                COUNT(*)::INT AS leader_total_decks,
                COUNT(*) FILTER (
                    WHERE s.placement <= 8
                )::INT AS leader_total_t8s
            FROM {t['standings']} s
            JOIN {t['events']} e ON e.id = s.event_id
            LEFT JOIN base_reference br ON br.name = s.base
            WHERE s.leader IS NOT NULL AND s.base IS NOT NULL
              AND s.placement IS NOT NULL AND e.player_count IS NOT NULL
              {date_sql}
            GROUP BY s.leader, COALESCE(br.group_key, s.base), COALESCE(br.label, s.base)
        ),
        card_leader AS (
            SELECT
                s.leader,
                COALESCE(br.group_key, s.base) AS base_key,
                COALESCE(br.label, s.base)     AS base_group,
                COUNT(DISTINCT s.id)::INT AS deck_count,
                COUNT(DISTINCT s.id) FILTER (
                    WHERE s.placement <= 8
                )::INT AS t8_count
            FROM {t['decklist_cards']} dc
            JOIN {t['standings']} s ON s.id = dc.standing_id
            JOIN {t['events']} e ON e.id = s.event_id
            LEFT JOIN base_reference br ON br.name = s.base
            WHERE dc.card_name = %s
              AND s.leader IS NOT NULL AND s.base IS NOT NULL
              AND s.placement IS NOT NULL AND e.player_count IS NOT NULL
              {date_sql}
            GROUP BY s.leader, COALESCE(br.group_key, s.base), COALESCE(br.label, s.base)
        )
        SELECT
            cl.leader,
            cl.base_group,
            cl.deck_count,
            cl.t8_count,
            lt.leader_total_decks,
            lt.leader_total_t8s,
            ROUND(cl.deck_count::numeric / NULLIF(lt.leader_total_decks, 0), 4) AS inclusion_rate,
            ROUND(cl.t8_count::numeric / NULLIF(cl.deck_count, 0), 4) AS card_t8_rate,
            ROUND(lt.leader_total_t8s::numeric / NULLIF(lt.leader_total_decks, 0), 4) AS baseline_t8_rate,
            ROUND(
                (cl.t8_count::numeric / NULLIF(cl.deck_count, 0))
                / NULLIF(lt.leader_total_t8s::numeric / NULLIF(lt.leader_total_decks, 0), 0),
            4) AS conversion
        FROM card_leader cl
        JOIN leader_totals lt ON lt.leader = cl.leader AND lt.base_key = cl.base_key
        WHERE cl.deck_count >= 3
          AND cl.leader != ''
          AND EXISTS (
              SELECT 1 FROM cards c
              WHERE c.is_leader = true AND cl.leader ILIKE c.name || '%%'
          )
        ORDER BY cl.deck_count DESC
    """, date_params + [card_name] + date_params)

    return rows


@app.get("/api/card/{card_name}/copy-matrix")
def card_copy_matrix(
    card_name: str,
    format:    str           = Query("standard"),
    meta_id:   Optional[str] = Query(None),
    days:      Optional[int] = Query(None),
    ban:       bool          = Query(False),
):
    """
    For a single card: the MD-copies × SB-copies conversion matrix,
    broken down per leader + base combination.
    """
    t = _tnames(format, ban)
    date_sql, date_params = meta_date_filter(meta_id, days)
    # Variant leaders (Lando Heroic/Vigilance) already encode their aspect build,
    # so don't split them further by base trait group: one panel per variant.
    _var = "s.leader ~ ' (Vigilance|Heroic)$'"
    _bk  = f"CASE WHEN {_var} THEN '*' ELSE COALESCE(br.group_key, s.base) END"
    _bl  = f"CASE WHEN {_var} THEN 'All bases' ELSE COALESCE(br.label, s.base) END"

    rows = db.fetchall(f"""
        WITH leader_baselines AS (
            SELECT
                s.leader,
                {_bk} AS base_key,
                {_bl} AS base_group,
                COUNT(*)::INT AS total_decks,
                COUNT(*) FILTER (
                    WHERE s.placement <= 8
                )::INT AS total_t8s
            FROM {t['standings']} s
            JOIN {t['events']} e ON e.id = s.event_id
            LEFT JOIN base_reference br ON br.name = s.base
            WHERE s.leader IS NOT NULL AND s.base IS NOT NULL
              AND s.placement IS NOT NULL AND e.player_count IS NOT NULL
              {date_sql}
            GROUP BY s.leader, {_bk}, {_bl}
        ),
        deck_config AS (
            SELECT
                s.leader,
                {_bk} AS base_key,
                {_bl} AS base_group,
                s.placement,
                e.player_count,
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
              {date_sql}
        )
        SELECT
            dc.leader,
            dc.base_group,
            dc.md_copies,
            dc.sb_copies,
            COUNT(*)::INT AS deck_count,
            COUNT(*) FILTER (
                WHERE dc.placement <= 8
            )::INT AS t8_count,
            ROUND(COUNT(*) FILTER (
                WHERE dc.placement <= 8
            )::numeric / NULLIF(COUNT(*), 0), 4) AS t8_rate,
            ROUND(
                COUNT(*) FILTER (
                    WHERE dc.placement <= 8
                )::numeric / NULLIF(COUNT(*), 0)
                / NULLIF(lb.total_t8s::numeric / NULLIF(lb.total_decks, 0), 0),
            4) AS conversion,
            lb.total_decks,
            lb.total_t8s
        FROM deck_config dc
        JOIN leader_baselines lb ON lb.leader = dc.leader AND lb.base_key = dc.base_key
        WHERE dc.leader != ''
          AND EXISTS (
              SELECT 1 FROM cards c
              WHERE c.is_leader = true AND dc.leader ILIKE c.name || '%%'
          )
        GROUP BY dc.leader, dc.base_group, dc.md_copies, dc.sb_copies, lb.total_decks, lb.total_t8s
        ORDER BY dc.leader, dc.base_group, dc.md_copies, dc.sb_copies
    """, date_params + [card_name, card_name] + date_params)

    # Pivot into { "leader|||base_group": { "md_X_sb_Y": { deck_count, conversion, ... } } }
    by_leader: dict = {}
    best_config: dict = {}
    combo_totals: dict = {}

    for r in rows:
        combo = f"{r['leader']}|||{r['base_group'] or ''}"
        if combo not in by_leader:
            by_leader[combo] = {}
        cell_key = f"{r['md_copies']}m_{r['sb_copies']}s"
        by_leader[combo][cell_key] = {
            "md_copies":  r["md_copies"],
            "sb_copies":  r["sb_copies"],
            "deck_count": r["deck_count"],
            "t8_count":   r["t8_count"],
            "conversion": r["conversion"],
        }
        combo_totals[combo] = {"total_decks": r["total_decks"], "total_t8s": r["total_t8s"]}

    # Compute 0/0 control cell — decks that don't play the card at all
    for combo, cells in by_leader.items():
        totals = combo_totals.get(combo, {})
        total_d  = totals.get("total_decks") or 0
        total_t8 = totals.get("total_t8s")   or 0
        playing_d  = sum(c["deck_count"] for c in cells.values())
        playing_t8 = sum(c["t8_count"]   for c in cells.values())
        no_card_d  = total_d  - playing_d
        no_card_t8 = total_t8 - playing_t8
        if no_card_d > 0 and total_d > 0:
            baseline_rate  = total_t8 / total_d
            no_card_t8_rate = no_card_t8 / no_card_d
            conv = round(no_card_t8_rate / baseline_rate, 4) if baseline_rate > 0 else None
            cells["0m_0s"] = {
                "md_copies":  0,
                "sb_copies":  0,
                "deck_count": no_card_d,
                "t8_count":   no_card_t8,
                "conversion": conv,
            }

    # Best config: highest conversion across ALL cells (including 0/0)
    for combo, cells in by_leader.items():
        for cell in cells.values():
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
    ban:       bool          = Query(False),
):
    """
    All non-leader non-base cards with meta-wide conversion stats:
    deck_count, t8_count, inclusion_rate, conversion vs. meta baseline.
    Aspects, traits, keywords are returned for client-side filtering.
    """
    t = _tnames(format, ban)
    date_sql, date_params = meta_date_filter(meta_id, days)

    rows = db.fetchall(f"""
        WITH totals AS (
            SELECT
                COUNT(DISTINCT s.id)::INT AS total_decks,
                COUNT(DISTINCT s.id) FILTER (
                    WHERE s.placement <= 8
                )::INT AS total_t8s
            FROM {t['standings']} s
            JOIN {t['events']} e ON e.id = s.event_id
            WHERE s.placement IS NOT NULL
              AND s.leader IS NOT NULL
              {date_sql}
        ),
        card_stats AS (
            SELECT
                dc.card_name,
                COUNT(DISTINCT s.id)::INT AS deck_count,
                ROUND(SUM(dc.quantity)::numeric / NULLIF(COUNT(DISTINCT s.id),0)::numeric, 2) AS avg_copies,
                COUNT(DISTINCT s.id) FILTER (
                    WHERE s.placement <= 8
                )::INT AS t8_count
            FROM {t['decklist_cards']} dc
            JOIN {t['standings']} s ON s.id = dc.standing_id
            JOIN {t['events']} e ON e.id = s.event_id
            WHERE s.placement IS NOT NULL
              AND dc.is_sideboard = false
              {date_sql}
            GROUP BY dc.card_name
            HAVING COUNT(DISTINCT s.id) >= %s
        )
        SELECT
            cs.card_name,
            cs.deck_count,
            cs.avg_copies,
            cs.t8_count,
            tot.total_decks,
            tot.total_t8s,
            ROUND(cs.deck_count::numeric / NULLIF(tot.total_decks,0)::numeric, 4) AS inclusion_rate,
            ROUND(cs.t8_count::numeric / NULLIF(cs.deck_count,0)::numeric, 4) AS card_t8_rate,
            ROUND(tot.total_t8s::numeric / NULLIF(tot.total_decks,0)::numeric, 4) AS baseline_t8_rate,
            ROUND(
                (cs.t8_count::numeric / NULLIF(cs.deck_count,0)::numeric)
                / NULLIF(tot.total_t8s::numeric / NULLIF(tot.total_decks,0)::numeric, 0),
            4) AS conversion,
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
    """, date_params + date_params + [min_decks])

    if rows:
        in_color_rows = db.fetchall(f"""
            WITH deck_aspects AS (
                SELECT
                    s.id,
                    ARRAY(SELECT DISTINCT unnest(
                        COALESCE(cl.aspects,'{{}}') || COALESCE(cb.aspects,'{{}}')
                    )) AS avail
                FROM {t['standings']} s
                JOIN {t['events']} e ON e.id = s.event_id
                LEFT JOIN cards cl ON cl.name = SPLIT_PART(s.leader, ', ', 1)
                                   AND cl.subtitle = REGEXP_REPLACE(
                                       SUBSTRING(s.leader FROM LENGTH(SPLIT_PART(s.leader, ', ', 1)) + 3),
                                       ' (Vigilance|Heroic)$', '')
                                   AND cl.is_leader = TRUE AND cl.variant_type = 'Standard'
                LEFT JOIN cards cb ON cb.name = s.base AND cb.is_base = TRUE AND cb.variant_type = 'Standard'
                WHERE s.placement IS NOT NULL AND s.leader IS NOT NULL {date_sql}
            )
            SELECT avail, COUNT(DISTINCT id)::INT AS cnt
            FROM deck_aspects
            GROUP BY avail
        """, date_params)

        for row in rows:
            card_asp = frozenset(row.get('aspects') or [])
            in_color = sum(
                ic['cnt'] for ic in in_color_rows
                if card_asp <= frozenset(ic['avail'] or [])
            )
            row['in_color_total'] = in_color
            raw = row['deck_count'] / in_color if in_color else None
            row['in_color_rate'] = round(min(1.0, raw), 4) if raw is not None else None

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

@app.get("/api/leader/{leader}/matchups")
def leader_matchups(
    leader:     str,
    meta_id:    Optional[str] = Query(None),
    base_group: Optional[str] = Query(None),
    min_matches: int            = Query(1),
    top8_only:   bool           = Query(False),
    format:      str            = Query("standard"),
    days:        Optional[int]  = Query(None),
    decay:       bool           = Query(True),
    ban:         bool           = Query(False),
):
    """
    Win/loss record for a leader against each opponent leader+base combo.
    base_group filters to only matches where THIS leader used those bases.
    top8_only restricts to matches where at least one player made top 8.
    """
    t = _tnames(format, ban)
    date_sql, date_params = meta_date_filter(meta_id, days)
    _, ban_m = ban_snippets(ban)
    ban_m_a = ban_m.replace("p1_leader", "m.p1_leader").replace("p2_leader", "m.p2_leader")
    own_bases = [b.strip() for b in base_group.split('|') if b.strip()] if base_group else []

    own_as_p1  = "AND m.p1_base = ANY(%s::text[])" if own_bases else ""
    own_as_p2  = "AND m.p2_base = ANY(%s::text[])" if own_bases else ""
    own_param  = [own_bases] if own_bases else []

    top8_join  = ""
    top8_where = ""
    if top8_only:
        top8_join  = f"""
            LEFT JOIN {t['standings']} s1t ON s1t.id = m.p1_standing_id
            LEFT JOIN {t['standings']} s2t ON s2t.id = m.p2_standing_id"""
        top8_where = """
            AND (
                s1t.placement <= 8
                OR
                s2t.placement <= 8
            )"""

    if decay and not date_sql:
        w = decay_weight()
        rows = db.fetchall(f"""
            WITH as_p1 AS (
                SELECT m.p2_leader AS opponent,
                       m.p2_base   AS opponent_base,
                       SUM({w})                                             AS matches,
                       COALESCE(SUM({w}) FILTER (WHERE m.winner = 'p1'), 0) AS wins,
                       COALESCE(SUM({w}) FILTER (WHERE m.winner = 'p2'), 0) AS losses
                FROM {t['matches']} m
                JOIN {t['events']} e ON e.id = m.event_id
                {top8_join}
                WHERE m.p1_leader = %s AND m.p2_leader IS NOT NULL AND m.p2_base IS NOT NULL
                  AND NOT (m.p1_leader = m.p2_leader AND m.p1_base = m.p2_base)
                  AND m.winner IS NOT NULL
                  AND e.date <= CURRENT_DATE {own_as_p1} {top8_where} {ban_m_a}
                GROUP BY m.p2_leader, m.p2_base
            ),
            as_p2 AS (
                SELECT m.p1_leader AS opponent,
                       m.p1_base   AS opponent_base,
                       SUM({w})                                             AS matches,
                       COALESCE(SUM({w}) FILTER (WHERE m.winner = 'p2'), 0) AS wins,
                       COALESCE(SUM({w}) FILTER (WHERE m.winner = 'p1'), 0) AS losses
                FROM {t['matches']} m
                JOIN {t['events']} e ON e.id = m.event_id
                {top8_join}
                WHERE m.p2_leader = %s AND m.p1_leader IS NOT NULL AND m.p1_base IS NOT NULL
                  AND NOT (m.p1_leader = m.p2_leader AND m.p1_base = m.p2_base)
                  AND m.winner IS NOT NULL
                  AND e.date <= CURRENT_DATE {own_as_p2} {top8_where} {ban_m_a}
                GROUP BY m.p1_leader, m.p1_base
            )
            SELECT t.opponent, t.opponent_base,
                   br.label     AS base_group,
                   br.group_key AS base_key,
                   SUM(t.matches) AS matches,
                   SUM(t.wins)    AS wins,
                   SUM(t.losses)  AS losses
            FROM (SELECT * FROM as_p1 UNION ALL SELECT * FROM as_p2) t
            LEFT JOIN base_reference br ON br.name = t.opponent_base
            GROUP BY t.opponent, t.opponent_base, br.label, br.group_key
            ORDER BY SUM(t.matches) DESC
        """, [leader] + own_param + [leader] + own_param)
    else:
        rows = db.fetchall(f"""
            WITH as_p1 AS (
                SELECT m.p2_leader AS opponent,
                       m.p2_base   AS opponent_base,
                       COUNT(*)::INT AS matches,
                       COUNT(*) FILTER (WHERE m.winner = 'p1')::INT AS wins,
                       COUNT(*) FILTER (WHERE m.winner = 'p2')::INT AS losses
                FROM {t['matches']} m
                JOIN {t['events']} e ON e.id = m.event_id
                {top8_join}
                WHERE m.p1_leader = %s AND m.p2_leader IS NOT NULL AND m.p2_base IS NOT NULL
                  AND NOT (m.p1_leader = m.p2_leader AND m.p1_base = m.p2_base)
                  AND m.winner IS NOT NULL
                  AND e.date <= CURRENT_DATE {date_sql} {own_as_p1} {top8_where} {ban_m_a}
                GROUP BY m.p2_leader, m.p2_base
            ),
            as_p2 AS (
                SELECT m.p1_leader AS opponent,
                       m.p1_base   AS opponent_base,
                       COUNT(*)::INT AS matches,
                       COUNT(*) FILTER (WHERE m.winner = 'p2')::INT AS wins,
                       COUNT(*) FILTER (WHERE m.winner = 'p1')::INT AS losses
                FROM {t['matches']} m
                JOIN {t['events']} e ON e.id = m.event_id
                {top8_join}
                WHERE m.p2_leader = %s AND m.p1_leader IS NOT NULL AND m.p1_base IS NOT NULL
                  AND NOT (m.p1_leader = m.p2_leader AND m.p1_base = m.p2_base)
                  AND m.winner IS NOT NULL
                  AND e.date <= CURRENT_DATE {date_sql} {own_as_p2} {top8_where} {ban_m_a}
                GROUP BY m.p1_leader, m.p1_base
            )
            SELECT t.opponent, t.opponent_base,
                   br.label     AS base_group,
                   br.group_key AS base_key,
                   SUM(t.matches)::INT AS matches,
                   SUM(t.wins)::INT    AS wins,
                   SUM(t.losses)::INT  AS losses
            FROM (SELECT * FROM as_p1 UNION ALL SELECT * FROM as_p2) t
            LEFT JOIN base_reference br ON br.name = t.opponent_base
            GROUP BY t.opponent, t.opponent_base, br.label, br.group_key
            ORDER BY SUM(t.matches) DESC
        """, [leader] + date_params + own_param + [leader] + date_params + own_param)

    if not rows:
        return []

    groups: dict = {}
    for r in rows:
        grp_key = r['base_key']   or r['opponent_base'] or ''
        grp_lbl = r['base_group'] or r['opponent_base'] or ''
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
            }
        if r['opponent_base'] not in groups[combo]['bases']:
            groups[combo]['bases'].append(r['opponent_base'])
        groups[combo]['matches'] += r['matches']
        groups[combo]['wins']    += r['wins']
        groups[combo]['losses']  += r['losses']

    result = []
    for g in groups.values():
        total = g['wins'] + g['losses']
        if total >= min_matches:
            result.append({
                **g,
                'matches': round(g['matches']),
                'wins':    round(g['wins']),
                'losses':  round(g['losses']),
                'win_rate': round(g['wins'] / total, 4) if total > 0 else None,
            })

    result.sort(key=lambda x: (-x['matches'], -(x['win_rate'] or 0)))
    return result


@app.get("/api/leader/{leader}/matchup-cards")
def leader_matchup_cards(
    leader:         str,
    opponent:       str,
    opponent_bases: str            = Query("", description="Comma-separated opponent base names"),
    base_group:     Optional[str]  = Query(None, description="Comma-separated base names for this leader"),
    meta_id:        Optional[str]  = Query(None),
    min_matches:    int             = Query(1),
    top8_only:      bool            = Query(False),
    format:         str             = Query("standard"),
    days:           Optional[int]   = Query(None),
    ban:            bool            = Query(False),
):
    """
    Cards that over/underperform for {leader} vs {opponent}+bases.
    win_rate per card vs baseline_win_rate; sorted by delta DESC.
    """
    t = _tnames(format, ban)
    date_sql, date_params = meta_date_filter(meta_id, days)

    own_bases = [b.strip() for b in base_group.split('|') if b.strip()] if base_group else []
    opp_bases = [b.strip() for b in opponent_bases.split('|') if b.strip()] if opponent_bases else []

    own_as_p1  = "AND m.p1_base = ANY(%s::text[])" if own_bases else ""
    own_as_p2  = "AND m.p2_base = ANY(%s::text[])" if own_bases else ""
    opp_as_p1  = "AND m.p2_base = ANY(%s::text[])" if opp_bases else ""
    opp_as_p2  = "AND m.p1_base = ANY(%s::text[])" if opp_bases else ""
    own_param  = [own_bases] if own_bases else []
    opp_param  = [opp_bases] if opp_bases else []

    _, ban_m = ban_snippets(ban)
    ban_m_a = ban_m.replace("p1_leader", "m.p1_leader").replace("p2_leader", "m.p2_leader")

    top8_join  = ""
    top8_where = ""
    if top8_only:
        top8_join  = f"""
            LEFT JOIN {t['standings']} s1t ON s1t.id = m.p1_standing_id
            LEFT JOIN {t['standings']} s2t ON s2t.id = m.p2_standing_id"""
        top8_where = """
            AND (
                s1t.placement <= 8
                OR
                s2t.placement <= 8
            )"""

    branch_params = [leader, opponent] + date_params + own_param + opp_param

    rows = db.fetchall(f"""
        WITH matchup_games AS (
            SELECT m.p1_standing_id AS standing_id,
                   (m.winner = 'p1') AS won
            FROM {t['matches']} m
            JOIN {t['events']} e ON e.id = m.event_id
            {top8_join}
            WHERE m.p1_leader = %s AND m.p2_leader = %s
              AND m.winner IS NOT NULL
              AND e.date <= CURRENT_DATE {date_sql} {own_as_p1} {opp_as_p1} {top8_where} {ban_m_a}
            UNION ALL
            SELECT m.p2_standing_id AS standing_id,
                   (m.winner = 'p2') AS won
            FROM {t['matches']} m
            JOIN {t['events']} e ON e.id = m.event_id
            {top8_join}
            WHERE m.p2_leader = %s AND m.p1_leader = %s
              AND m.winner IS NOT NULL
              AND e.date <= CURRENT_DATE {date_sql} {own_as_p2} {opp_as_p2} {top8_where} {ban_m_a}
        ),
        totals AS (
            SELECT COUNT(*)::INT AS total_matches,
                   SUM(CASE WHEN won THEN 1 ELSE 0 END)::INT AS total_wins
            FROM matchup_games
        ),
        card_stats AS (
            SELECT dc.card_name,
                   COUNT(*)::INT AS match_count,
                   SUM(CASE WHEN mg.won THEN 1 ELSE 0 END)::INT AS card_wins
            FROM matchup_games mg
            JOIN {t['decklist_cards']} dc ON dc.standing_id = mg.standing_id
            WHERE dc.is_sideboard = false
              AND NOT EXISTS (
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
               ROUND(cs.card_wins::numeric / NULLIF(cs.match_count, 0), 4) AS win_rate,
               t.total_matches,
               t.total_wins,
               ROUND(t.total_wins::numeric / NULLIF(t.total_matches, 0), 4) AS baseline_win_rate,
               ROUND(
                   cs.card_wins::numeric / NULLIF(cs.match_count, 0)
                   - t.total_wins::numeric / NULLIF(t.total_matches, 0),
               4) AS delta
        FROM card_stats cs, totals t
        ORDER BY delta DESC
    """, branch_params + branch_params + [min_matches])

    return rows


@app.get("/api/matchups")
def matchup_matrix(
    meta_id:     Optional[str] = Query(None),
    min_matches: int            = Query(1),
    days:        Optional[int]  = Query(None),
):
    """
    Full symmetric matchup matrix: every leader vs every leader.
    Returns flattened list of {leader, opponent, matches, wins, losses, win_rate}.
    """
    date_sql, date_params = meta_date_filter(meta_id, days)

    if date_sql:
        rows = db.fetchall(f"""
            WITH raw AS (
                SELECT m.p1_leader AS leader, m.p2_leader AS opponent,
                       COUNT(*)::INT AS matches,
                       COUNT(*) FILTER (WHERE m.winner = 'p1')::INT AS wins,
                       COUNT(*) FILTER (WHERE m.winner = 'p2')::INT AS losses
                FROM matches m
                JOIN events e ON e.id = m.event_id
                WHERE m.p1_leader IS NOT NULL AND m.p2_leader IS NOT NULL
                  AND m.p1_leader != m.p2_leader AND m.winner IS NOT NULL
                  {date_sql}
                GROUP BY m.p1_leader, m.p2_leader
            ),
            sym AS (
                SELECT leader, opponent, matches, wins, losses FROM raw
                UNION ALL
                SELECT opponent, leader, matches, losses, wins FROM raw
            )
            SELECT leader, opponent,
                   SUM(matches)::INT AS matches,
                   SUM(wins)::INT    AS wins,
                   SUM(losses)::INT  AS losses,
                   ROUND(SUM(wins)::numeric / NULLIF(SUM(wins)+SUM(losses),0), 4) AS win_rate
            FROM sym
            GROUP BY leader, opponent
            HAVING SUM(matches) >= %s
            ORDER BY leader, SUM(matches) DESC
        """, date_params + [min_matches])
    else:
        rows = db.fetchall("""
            WITH sym AS (
                SELECT leader, opponent, matches, wins, losses FROM mv_leader_matchups
                UNION ALL
                SELECT opponent, leader, matches, losses, wins FROM mv_leader_matchups
            )
            SELECT leader, opponent,
                   SUM(matches)::INT AS matches,
                   SUM(wins)::INT    AS wins,
                   SUM(losses)::INT  AS losses,
                   ROUND(SUM(wins)::numeric / NULLIF(SUM(wins)+SUM(losses),0), 4) AS win_rate
            FROM sym
            GROUP BY leader, opponent
            HAVING SUM(matches) >= %s
            ORDER BY leader, SUM(matches) DESC
        """, [min_matches])

    return rows


# =============================================================================
#  CARD SYNERGY PAIRS
# =============================================================================

@app.get("/api/leader/{leader}/synergy")
def leader_synergy(
    leader:     str,
    min_co:     int   = Query(10, description="Minimum co-occurrence count"),
    min_lift:   float = Query(1.1, description="Minimum lift (1.0 = independent)"),
    limit:      int   = Query(30),
    base_group: Optional[str] = Query(None),
):
    """
    Card synergy pairs for a leader.
    When base_group is provided, runs a live query filtered to those bases.
    Otherwise serves from the materialized view.
    lift > 1 = positively correlated (played together more than chance).
    """
    base_names = [b.strip() for b in base_group.split('|') if b.strip()] if base_group else []

    # Shared query template — pre-materialize standing IDs and leader cards
    # to avoid repeated standings joins in the self-join step.
    if base_names:
        ph = ','.join(['%s'] * len(base_names))
        base_filter = f"AND s.base IN ({ph})"
        base_params = base_names
    else:
        base_filter = ""
        base_params = []

    rows = db.fetchall(f"""
        WITH leader_sids AS (
            SELECT s.id
            FROM standings s
            WHERE s.leader = %s AND s.has_decklist = TRUE {base_filter}
        ),
        leader_cards AS (
            SELECT dc.standing_id, dc.card_name
            FROM decklist_cards dc
            WHERE dc.standing_id IN (SELECT id FROM leader_sids)
              AND dc.is_sideboard = FALSE
        ),
        leader_decks AS (
            SELECT COUNT(DISTINCT standing_id)::INT AS total_decks FROM leader_cards
        ),
        card_incl AS (
            SELECT card_name, COUNT(DISTINCT standing_id)::INT AS deck_count
            FROM leader_cards
            GROUP BY card_name
        ),
        pairs AS (
            SELECT a.card_name AS card_a, b.card_name AS card_b,
                   COUNT(DISTINCT a.standing_id)::INT AS co_occur
            FROM leader_cards a
            JOIN leader_cards b ON b.standing_id = a.standing_id AND b.card_name > a.card_name
            GROUP BY a.card_name, b.card_name
            HAVING COUNT(DISTINCT a.standing_id) >= %s
        )
        SELECT p.card_a, p.card_b, p.co_occur,
               ca.deck_count AS incl_a, cb.deck_count AS incl_b,
               ld.total_decks,
               ROUND(p.co_occur::numeric
                 / NULLIF((ca.deck_count::numeric * cb.deck_count::numeric)
                          / NULLIF(ld.total_decks, 0), 0), 3) AS lift
        FROM pairs p
        JOIN card_incl ca ON ca.card_name = p.card_a
        JOIN card_incl cb ON cb.card_name = p.card_b
        CROSS JOIN leader_decks ld
        WHERE ROUND(p.co_occur::numeric
                 / NULLIF((ca.deck_count::numeric * cb.deck_count::numeric)
                          / NULLIF(ld.total_decks, 0), 0), 3) >= %s
        ORDER BY lift DESC, co_occur DESC
        LIMIT %s
    """, [leader] + base_params + [min_co, min_lift, limit])
    return rows


# =============================================================================
#  LEADER WEAKNESSES — cards with high win rates against a leader+base
# =============================================================================

@app.get("/api/leader/{leader}/weaknesses")
def leader_weaknesses(
    leader:     str,
    base_group: Optional[str] = Query(None),
    format:     str           = Query("standard"),
    meta_id:    Optional[str] = Query(None),
    min_matches: int           = Query(1),
    limit:       int           = Query(60),
    sort:        str           = Query("count"),  # "count" | "delta"
    days:       Optional[int] = Query(None),
    decay:      bool          = Query(True),
    ban:        bool          = Query(False),
):
    """
    Cards with the highest win rates when played against this leader+base combo,
    regardless of the opponent deck/leader they're played in.
    """
    t = _tnames(format, ban)
    date_sql, date_params = meta_date_filter(meta_id, days)

    base_names = [b.strip() for b in base_group.split('|') if b.strip()] if base_group else []
    base_as_p1 = "AND m.p1_base = ANY(%s::text[])" if base_names else ""
    base_as_p2 = "AND m.p2_base = ANY(%s::text[])" if base_names else ""
    base_param = [base_names] if base_names else []

    _, ban_m = ban_snippets(ban)
    ban_m_a = ban_m.replace("p1_leader", "m.p1_leader").replace("p2_leader", "m.p2_leader")

    if decay and not date_sql:
        w = decay_weight()
        rows = db.fetchall(f"""
            WITH target_matches AS (
                SELECT m.p2_standing_id AS standing_id,
                       {w}              AS weight,
                       (m.winner = 'p2') AS won
                FROM {t['matches']} m
                JOIN {t['events']} e ON e.id = m.event_id
                WHERE m.p1_leader = %s AND m.winner IS NOT NULL
                  AND m.p1_leader != m.p2_leader
                  AND e.date <= CURRENT_DATE {base_as_p1} {ban_m_a}
                UNION ALL
                SELECT m.p1_standing_id AS standing_id,
                       {w}              AS weight,
                       (m.winner = 'p1') AS won
                FROM {t['matches']} m
                JOIN {t['events']} e ON e.id = m.event_id
                WHERE m.p2_leader = %s AND m.winner IS NOT NULL
                  AND m.p1_leader != m.p2_leader
                  AND e.date <= CURRENT_DATE {base_as_p2} {ban_m_a}
            ),
            totals AS (
                SELECT SUM(weight) AS total_matches,
                       SUM(weight) FILTER (WHERE won) AS total_wins
                FROM target_matches
            ),
            card_stats AS (
                SELECT dc.card_name,
                       COUNT(*)          AS raw_match_count,
                       SUM(tm.weight)    AS match_count,
                       SUM(tm.weight) FILTER (WHERE tm.won) AS wins
                FROM target_matches tm
                JOIN {t['decklist_cards']} dc ON dc.standing_id = tm.standing_id
                WHERE dc.is_sideboard = false
                  AND NOT EXISTS (
                      SELECT 1 FROM cards c
                      WHERE c.name = SPLIT_PART(dc.card_name, ' | ', 1)
                        AND (c.is_leader = true OR c.is_base = true)
                  )
                GROUP BY dc.card_name
                HAVING COUNT(*) >= %s
            )
            SELECT cs.card_name,
                   ROUND(cs.match_count::numeric, 1) AS match_count,
                   ROUND(cs.wins::numeric, 1)        AS wins,
                   ROUND((cs.wins / NULLIF(cs.match_count, 0))::numeric, 4) AS win_rate,
                   ROUND(t.total_matches::numeric, 1) AS total_matches,
                   ROUND(t.total_wins::numeric, 1)    AS total_wins,
                   ROUND((t.total_wins / NULLIF(t.total_matches, 0))::numeric, 4) AS baseline_win_rate,
                   ROUND(
                       (cs.wins / NULLIF(cs.match_count, 0)
                       - t.total_wins / NULLIF(t.total_matches, 0))::numeric,
                   4) AS delta
            FROM card_stats cs, totals t
            ORDER BY {'cs.match_count DESC' if sort == 'count' else 'delta DESC'}, cs.match_count DESC
            LIMIT %s
        """, [leader] + base_param + [leader] + base_param + [min_matches, limit])
    else:
        rows = db.fetchall(f"""
            WITH target_matches AS (
                SELECT m.p2_standing_id AS standing_id,
                       (m.winner = 'p2') AS won
                FROM {t['matches']} m
                JOIN {t['events']} e ON e.id = m.event_id
                WHERE m.p1_leader = %s AND m.winner IS NOT NULL
                  AND m.p1_leader != m.p2_leader
                  AND e.date <= CURRENT_DATE {date_sql} {base_as_p1} {ban_m_a}
                UNION ALL
                SELECT m.p1_standing_id AS standing_id,
                       (m.winner = 'p1') AS won
                FROM {t['matches']} m
                JOIN {t['events']} e ON e.id = m.event_id
                WHERE m.p2_leader = %s AND m.winner IS NOT NULL
                  AND m.p1_leader != m.p2_leader
                  AND e.date <= CURRENT_DATE {date_sql} {base_as_p2} {ban_m_a}
            ),
            totals AS (
                SELECT COUNT(*)::INT AS total_matches,
                       SUM(CASE WHEN won THEN 1 ELSE 0 END)::INT AS total_wins
                FROM target_matches
            ),
            card_stats AS (
                SELECT dc.card_name,
                       COUNT(*)::INT AS match_count,
                       SUM(CASE WHEN tm.won THEN 1 ELSE 0 END)::INT AS wins
                FROM target_matches tm
                JOIN {t['decklist_cards']} dc ON dc.standing_id = tm.standing_id
                WHERE dc.is_sideboard = false
                  AND NOT EXISTS (
                      SELECT 1 FROM cards c
                      WHERE c.name = SPLIT_PART(dc.card_name, ' | ', 1)
                        AND (c.is_leader = true OR c.is_base = true)
                  )
                GROUP BY dc.card_name
                HAVING COUNT(*) >= %s
            )
            SELECT cs.card_name,
                   cs.match_count,
                   cs.wins,
                   ROUND(cs.wins::numeric / NULLIF(cs.match_count, 0), 4) AS win_rate,
                   t.total_matches,
                   t.total_wins,
                   ROUND(t.total_wins::numeric / NULLIF(t.total_matches, 0), 4) AS baseline_win_rate,
                   ROUND(
                       cs.wins::numeric / NULLIF(cs.match_count, 0)
                       - t.total_wins::numeric / NULLIF(t.total_matches, 0),
                   4) AS delta
            FROM card_stats cs, totals t
            ORDER BY {'match_count DESC' if sort == 'count' else 'win_rate ASC'}, match_count DESC
            LIMIT %s
        """, [leader] + date_params + base_param +
             [leader] + date_params + base_param +
             [min_matches, limit])

    return rows


# =============================================================================
#  LEADER MIRROR-BREAKERS — cards with high win rates in the mirror matchup
# =============================================================================

@app.get("/api/leader/{leader}/mirror-breakers")
def leader_mirror_breakers(
    leader:      str,
    base_group:  Optional[str] = Query(None),
    format:      str           = Query("standard"),
    meta_id:     Optional[str] = Query(None),
    min_matches: int           = Query(1),
    limit:       int           = Query(60),
    sort:        str           = Query("count"),  # "count" | "delta"
    days:        Optional[int] = Query(None),
    decay:       bool          = Query(True),
    ban:         bool          = Query(False),
):
    """
    Cards with the highest win rates when played in the mirror matchup
    (both players running the same leader). The baseline is always ~50%.
    """
    t = _tnames(format, ban)
    date_sql, date_params = meta_date_filter(meta_id, days)

    base_names  = [b.strip() for b in base_group.split('|') if b.strip()] if base_group else []
    base_as_p1  = "AND m.p1_base = ANY(%s::text[])" if base_names else ""
    base_as_p2  = "AND m.p2_base = ANY(%s::text[])" if base_names else ""
    base_param  = [base_names] if base_names else []

    _, ban_m = ban_snippets(ban)
    ban_m_a = ban_m.replace("p1_leader", "m.p1_leader").replace("p2_leader", "m.p2_leader")

    if decay and not date_sql:
        w = decay_weight()
        rows = db.fetchall(f"""
            WITH mirror_matches AS (
                SELECT m.p1_standing_id AS standing_id,
                       {w}              AS weight,
                       (m.winner = 'p1') AS won
                FROM {t['matches']} m
                JOIN {t['events']} e ON e.id = m.event_id
                WHERE m.p1_leader = %s AND m.p2_leader = %s
                  AND m.winner IS NOT NULL
                  AND e.date <= CURRENT_DATE {base_as_p1} {ban_m_a}
                UNION ALL
                SELECT m.p2_standing_id AS standing_id,
                       {w}              AS weight,
                       (m.winner = 'p2') AS won
                FROM {t['matches']} m
                JOIN {t['events']} e ON e.id = m.event_id
                WHERE m.p1_leader = %s AND m.p2_leader = %s
                  AND m.winner IS NOT NULL
                  AND e.date <= CURRENT_DATE {base_as_p2} {ban_m_a}
            ),
            totals AS (
                SELECT SUM(weight)                                    AS total_matches,
                       COALESCE(SUM(weight) FILTER (WHERE won), 0)   AS total_wins
                FROM mirror_matches
            ),
            card_stats AS (
                SELECT dc.card_name,
                       COUNT(*)                                                   AS raw_match_count,
                       SUM(mm.weight)                                             AS match_count,
                       COALESCE(SUM(mm.weight) FILTER (WHERE mm.won), 0)          AS wins
                FROM mirror_matches mm
                JOIN {t['decklist_cards']} dc ON dc.standing_id = mm.standing_id
                WHERE dc.is_sideboard = false
                  AND NOT EXISTS (
                      SELECT 1 FROM cards c
                      WHERE c.name = SPLIT_PART(dc.card_name, ' | ', 1)
                        AND (c.is_leader = true OR c.is_base = true)
                  )
                GROUP BY dc.card_name
                HAVING COUNT(*) >= %s
            )
            SELECT cs.card_name,
                   ROUND(cs.match_count::numeric, 1)                        AS match_count,
                   ROUND(cs.wins::numeric, 1)                               AS wins,
                   ROUND((cs.wins / NULLIF(cs.match_count, 0))::numeric, 4) AS win_rate,
                   ROUND(t.total_matches::numeric, 1)                       AS total_matches,
                   ROUND(t.total_wins::numeric, 1)                          AS total_wins,
                   ROUND((t.total_wins / NULLIF(t.total_matches, 0))::numeric, 4) AS baseline_win_rate,
                   ROUND(
                       (cs.wins / NULLIF(cs.match_count, 0)
                       - t.total_wins / NULLIF(t.total_matches, 0))::numeric,
                   4) AS delta
            FROM card_stats cs, totals t
            ORDER BY {'cs.match_count DESC' if sort == 'count' else 'delta DESC'}, cs.match_count DESC
            LIMIT %s
        """, [leader, leader] + base_param + [leader, leader] + base_param + [min_matches, limit])
    else:
        rows = db.fetchall(f"""
            WITH mirror_matches AS (
                SELECT m.p1_standing_id AS standing_id,
                       (m.winner = 'p1') AS won
                FROM {t['matches']} m
                JOIN {t['events']} e ON e.id = m.event_id
                WHERE m.p1_leader = %s AND m.p2_leader = %s
                  AND m.winner IS NOT NULL
                  AND e.date <= CURRENT_DATE {date_sql} {base_as_p1} {ban_m_a}
                UNION ALL
                SELECT m.p2_standing_id AS standing_id,
                       (m.winner = 'p2') AS won
                FROM {t['matches']} m
                JOIN {t['events']} e ON e.id = m.event_id
                WHERE m.p1_leader = %s AND m.p2_leader = %s
                  AND m.winner IS NOT NULL
                  AND e.date <= CURRENT_DATE {date_sql} {base_as_p2} {ban_m_a}
            ),
            totals AS (
                SELECT COUNT(*)::INT                                      AS total_matches,
                       SUM(CASE WHEN won THEN 1 ELSE 0 END)::INT         AS total_wins
                FROM mirror_matches
            ),
            card_stats AS (
                SELECT dc.card_name,
                       COUNT(*)::INT                                      AS match_count,
                       SUM(CASE WHEN mm.won THEN 1 ELSE 0 END)::INT      AS wins
                FROM mirror_matches mm
                JOIN {t['decklist_cards']} dc ON dc.standing_id = mm.standing_id
                WHERE dc.is_sideboard = false
                  AND NOT EXISTS (
                      SELECT 1 FROM cards c
                      WHERE c.name = SPLIT_PART(dc.card_name, ' | ', 1)
                        AND (c.is_leader = true OR c.is_base = true)
                  )
                GROUP BY dc.card_name
                HAVING COUNT(*) >= %s
            )
            SELECT cs.card_name,
                   cs.match_count,
                   cs.wins,
                   ROUND(cs.wins::numeric / NULLIF(cs.match_count, 0), 4)  AS win_rate,
                   t.total_matches,
                   t.total_wins,
                   ROUND(t.total_wins::numeric / NULLIF(t.total_matches, 0), 4) AS baseline_win_rate,
                   ROUND(
                       cs.wins::numeric / NULLIF(cs.match_count, 0)
                       - t.total_wins::numeric / NULLIF(t.total_matches, 0),
                   4) AS delta
            FROM card_stats cs, totals t
            ORDER BY {'match_count DESC' if sort == 'count' else 'delta DESC'}, match_count DESC
            LIMIT %s
        """, [leader, leader] + date_params + base_param +
             [leader, leader] + date_params + base_param +
             [min_matches, limit])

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
    bucket:     int           = Query(100, ge=50, le=200),
):
    """Performance stats bucketed by player HRI Premier rating."""
    t = _tnames(format)
    date_sql, date_params = meta_date_filter(meta_id, days)

    base_names = [b.strip() for b in base_group.split('|') if b.strip()] if base_group else []
    base_sql   = "AND s.base = ANY(%s::text[])" if base_names else ""
    base_param = [base_names] if base_names else []

    rows = db.fetchall(f"""
        SELECT
            (FLOOR(pi.hri_rating / %s::float) * %s)::INT AS elo_bucket,
            COUNT(DISTINCT s.id)::INT                     AS deck_count,
            COUNT(DISTINCT s.id) FILTER (
                WHERE s.placement <= 8
            )::INT                                        AS top8_count,
            SUM(s.match_wins)::INT                        AS match_wins,
            (SUM(s.match_wins) + SUM(s.match_losses))::INT AS match_games
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        JOIN player_id_map pm ON pm.melee_player_id = s.melee_player_id
            AND pm.status != 'rejected'
        JOIN player_identities pi ON pi.id = pm.identity_id
        WHERE s.leader = %s
          AND s.placement IS NOT NULL
          AND pi.hri_rating IS NOT NULL
          {date_sql}
          {base_sql}
        GROUP BY elo_bucket
        ORDER BY elo_bucket
    """, [bucket, bucket, leader] + date_params + base_param)

    result = []
    for r in rows:
        mwr = round(r['match_wins'] / r['match_games'], 4) if r['match_games'] else None
        t8r = round(r['top8_count'] / r['deck_count'], 4) if r['deck_count'] else None
        result.append({
            'elo_bucket':  r['elo_bucket'],
            'deck_count':  r['deck_count'],
            'top8_count':  r['top8_count'],
            'match_wins':  r['match_wins'],
            'match_games': r['match_games'],
            'mwr':         mwr,
            't8_rate':     t8r,
        })
    return result


# =============================================================================
#  LEADER+BASE MATCHUP MATRIX
# =============================================================================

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
    ban:         bool           = Query(False),
):
    """
    Win-rate matrix of top leader+base combos vs each other.
    Rows = player's deck, columns = opponent's deck.
    win_rate > 0.5 means the row deck wins more than 50%% vs that column.
    """
    t = _tnames(format, ban)
    date_sql, date_params = meta_date_filter(meta_id, days)
    ban_s, ban_m = ban_snippets(ban)

    # Step 1: get the top combos by deck count, with group info from base_reference
    combos_raw = db.fetchall(f"""
        SELECT s.leader, s.base,
               br.label     AS base_group,
               br.group_key AS base_key,
               COUNT(DISTINCT s.id)::INT AS decks
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        LEFT JOIN base_reference br ON br.name = s.base
        WHERE s.leader IS NOT NULL AND s.leader != ''
          AND s.base   IS NOT NULL AND s.base   != ''
          AND e.date <= CURRENT_DATE {date_sql} {ban_s}
        GROUP BY s.leader, s.base, br.label, br.group_key
        HAVING COUNT(DISTINCT s.id) >= %s
        ORDER BY decks DESC
        LIMIT %s
    """, date_params + [min_decks, top_n * 3])

    if not combos_raw:
        return {"combos": [], "matrix": []}

    # Aggregate into leader+base_group combos
    groups: dict = {}
    for r in combos_raw:
        grp_key = r["base_key"]   or r["base"]
        grp_lbl = r["base_group"] or r["base"]
        combo   = f"{r['leader']}|||{grp_key}"
        if combo not in groups:
            groups[combo] = {
                "leader":     r["leader"],
                "base_group": grp_lbl,
                "base_key":   grp_key,
                "bases":      [],
                "decks":      0,
            }
        groups[combo]["decks"]  += r["decks"]
        if r["base"] not in groups[combo]["bases"]:
            groups[combo]["bases"].append(r["base"])

    # Sort by decks, take top_n
    combos = sorted(groups.values(), key=lambda x: -x["decks"])[:top_n]
    if not combos:
        return {"combos": [], "matrix": []}

    # Step 2: H2H win rates — use denorm leader/base columns directly (no standings join)
    all_leaders = list({c["leader"] for c in combos})
    ldr_ph = ','.join(['%s'] * len(all_leaders))

    extra_join   = ""
    extra_select = ""
    extra_where  = ""
    if top8_only:
        extra_join  = f"""
            LEFT JOIN {t['standings']} s1t ON s1t.id = m.p1_standing_id
            LEFT JOIN {t['standings']} s2t ON s2t.id = m.p2_standing_id
            LEFT JOIN {t['events']}    et  ON et.id  = m.event_id"""
        extra_where = """
            AND (
                s1t.placement <= 8
                OR
                s2t.placement <= 8
            )"""
    elif min_elo > 0 or opp_min_elo > 0:
        extra_join  = f"""
            LEFT JOIN {t['standings']} s1e ON s1e.id = m.p1_standing_id
            LEFT JOIN player_id_map pm1e  ON pm1e.melee_player_id = s1e.melee_player_id AND pm1e.status != 'rejected'
            LEFT JOIN player_identities pi1e ON pi1e.id = pm1e.identity_id
            LEFT JOIN {t['standings']} s2e ON s2e.id = m.p2_standing_id
            LEFT JOIN player_id_map pm2e  ON pm2e.melee_player_id = s2e.melee_player_id AND pm2e.status != 'rejected'
            LEFT JOIN player_identities pi2e ON pi2e.id = pm2e.identity_id"""
        extra_select = ", pi1e.hri_rating AS p1_elo, pi2e.hri_rating AS p2_elo"

    ban_m_alias = ban_m.replace("p1_leader", "m.p1_leader").replace("p2_leader", "m.p2_leader") if ban else ""
    matches = db.fetchall(f"""
        SELECT m.p1_leader, m.p1_base, m.p2_leader, m.p2_base, m.winner{extra_select}
        FROM {t['matches']} m
        JOIN {t['events']} e ON e.id = m.event_id
        {extra_join}
        WHERE m.winner IS NOT NULL
          AND m.p1_leader IS NOT NULL AND m.p2_leader IS NOT NULL
          AND m.p1_leader IN ({ldr_ph}) AND m.p2_leader IN ({ldr_ph})
          AND m.p1_leader != m.p2_leader
          AND e.date <= CURRENT_DATE {date_sql}
          {ban_m_alias}
          {extra_where}
    """, all_leaders + all_leaders + date_params)

    # Map base -> combo_key for fast lookup
    base_to_combo: dict = {}
    for c in combos:
        for b in c["bases"]:
            base_to_combo[f"{c['leader']}||{b}"] = f"{c['leader']}|||{c['base_key']}"

    # Accumulate W/L per ordered combo pair.
    # When min_elo is set, only record a direction if the row player meets the threshold.
    pair_stats: dict = defaultdict(lambda: {"wins": 0, "matches": 0})

    for m in matches:
        p1_key = base_to_combo.get(f"{m['p1_leader']}||{m['p1_base']}")
        p2_key = base_to_combo.get(f"{m['p2_leader']}||{m['p2_base']}")
        if not p1_key or not p2_key or p1_key == p2_key:
            continue
        p1_elo = m.get("p1_elo") or 0
        p2_elo = m.get("p2_elo") or 0
        if (not min_elo or p1_elo >= min_elo) and (not opp_min_elo or p2_elo >= opp_min_elo):
            pair_stats[(p1_key, p2_key)]["matches"] += 1
            if m["winner"] == "p1":
                pair_stats[(p1_key, p2_key)]["wins"] += 1
        if (not min_elo or p2_elo >= min_elo) and (not opp_min_elo or p1_elo >= opp_min_elo):
            pair_stats[(p2_key, p1_key)]["matches"] += 1
            if m["winner"] == "p2":
                pair_stats[(p2_key, p1_key)]["wins"] += 1

    # Build matrix rows
    matrix = []
    for row_c in combos:
        row_key  = f"{row_c['leader']}|||{row_c['base_key']}"
        row_cells = []
        for col_c in combos:
            col_key = f"{col_c['leader']}|||{col_c['base_key']}"
            if row_key == col_key:
                row_cells.append(None)  # diagonal
                continue
            stat = pair_stats.get((row_key, col_key), {"wins": 0, "matches": 0})
            if stat["matches"] < min_matches:
                row_cells.append(None)
            else:
                row_cells.append({
                    "wins":    stat["wins"],
                    "matches": stat["matches"],
                    "wr":      round(stat["wins"] / stat["matches"], 4),
                })
        matrix.append(row_cells)

    # Compute overall win rate for each combo by summing across all opponents.
    # Diagonal entries (mirror matchups) are skipped since a combo can't play itself.
    overall = []
    for ri, row_c in enumerate(combos):
        row_key = f"{row_c['leader']}|||{row_c['base_key']}"
        total_wins = total_matches = 0
        for col_c in combos:
            col_key = f"{col_c['leader']}|||{col_c['base_key']}"
            if row_key == col_key:
                continue
            stat = pair_stats.get((row_key, col_key), {"wins": 0, "matches": 0})
            total_wins    += stat["wins"]
            total_matches += stat["matches"]
        overall.append({
            "wins":    total_wins,
            "matches": total_matches,
            "wr":      round(total_wins / total_matches, 4) if total_matches >= min_matches else None,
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
    ban:           bool           = Query(False),
    min_players:   int            = Query(0, description="Only events with more than this many players"),
):
    """
    Ranks leader+base combos by field EV: expected win rate against the current
    meta field, weighted by each opponent's meta share.
    field_ev > 0.5 = positive expectation vs the field.
    """
    _ck = (meta_id, min_decks, min_matches, min_opponents, qualify_top_n, top_n, format, days, ban, min_players)
    _ce = _meta_call_cache.get(_ck)
    if _ce and _time.time() < _ce["ts"] + _LEADERS_TTL:
        return _ce["data"]

    t = _tnames(format, ban)
    date_sql, date_params = meta_date_filter(meta_id, days)
    ban_s, ban_m = ban_snippets(ban)
    ban_m_a = ban_m.replace("p1_leader", "m.p1_leader").replace("p2_leader", "m.p2_leader")
    mp_sql = "AND (e.player_count IS NULL OR e.player_count > %s)" if min_players > 0 else ""
    mp_p   = [min_players] if min_players > 0 else []

    # Use scanned_marker (1 or NULL) instead of standing_id so GROUP BY
    # aggregates multiple decklists per leader+base+world rather than
    # splitting every standing into its own group.
    combos_raw = db.fetchall(f"""
        SELECT s.leader, s.base,
               {_bg('s.world','s.base')} AS base_group,
               {_bk('s.world','s.base')} AS base_key,
               br.aspect    AS base_aspect,
               COUNT(DISTINCT s.id)::INT AS decks
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        LEFT JOIN base_reference br ON br.name = s.base
        WHERE s.leader IS NOT NULL AND s.leader != ''
          AND s.base   IS NOT NULL AND s.base   != ''
          AND e.date <= CURRENT_DATE {date_sql} {mp_sql} {ban_s}
        GROUP BY s.leader, s.base, br.label, br.group_key, br.aspect, s.world
        HAVING COUNT(DISTINCT s.id) >= %s
        ORDER BY decks DESC
        LIMIT %s
    """, date_params + mp_p + [min_decks, top_n * 3])

    if not combos_raw:
        return {"decks": [], "total_decks": 0}

    # Variant labels (e.g. "… Heroic") aren't card names: look up the canonical leader
    all_leader_names = list({_canonical_leader(r["leader"]) for r in combos_raw})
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

    groups: dict = {}
    for r in combos_raw:
        grp_key = r["base_key"]   or r["base"]
        grp_lbl = r["base_group"] or r["base"]
        combo   = f"{r['leader']}|||{grp_key}"
        if combo not in groups:
            groups[combo] = {"leader": r["leader"], "base_group": grp_lbl,
                             "base_key": grp_key, "base_aspect": r["base_aspect"] or "none",
                             "leader_aspect": leader_aspect_map.get(_canonical_leader(r["leader"]), "none"),
                             "bases": [], "decks": 0}
        groups[combo]["decks"] += r["decks"]
        if r["base"] not in groups[combo]["bases"]:
            groups[combo]["bases"].append(r["base"])

    combos = sorted(groups.values(), key=lambda x: -x["decks"])[:top_n]
    total_decks = sum(c["decks"] for c in combos)
    if not combos or not total_decks:
        return {"decks": [], "total_decks": 0}

    all_leaders = list({c["leader"] for c in combos})
    ldr_ph = ','.join(['%s'] * len(all_leaders))

    matches = db.fetchall(f"""
        SELECT m.p1_leader, m.p1_base, m.p2_leader, m.p2_base, m.winner
        FROM {t['matches']} m
        JOIN {t['events']} e ON e.id = m.event_id
        WHERE m.winner IS NOT NULL
          AND m.p1_leader IS NOT NULL AND m.p2_leader IS NOT NULL
          AND m.p1_leader IN ({ldr_ph}) AND m.p2_leader IN ({ldr_ph})
          AND m.p1_leader != m.p2_leader
          AND e.date <= CURRENT_DATE {date_sql} {mp_sql} {ban_m_a}
    """, all_leaders + all_leaders + date_params + mp_p)

    base_to_combo: dict = {}
    for c in combos:
        for b in c["bases"]:
            base_to_combo[f"{c['leader']}||{b}"] = f"{c['leader']}|||{c['base_key']}"

    pair_stats: dict = defaultdict(lambda: {"wins": 0, "matches": 0})
    for m in matches:
        p1_key = base_to_combo.get(f"{m['p1_leader']}||{m['p1_base']}")
        p2_key = base_to_combo.get(f"{m['p2_leader']}||{m['p2_base']}")
        if not p1_key or not p2_key or p1_key == p2_key:
            continue
        pair_stats[(p1_key, p2_key)]["matches"] += 1
        pair_stats[(p2_key, p1_key)]["matches"] += 1
        if m["winner"] == "p1":
            pair_stats[(p1_key, p2_key)]["wins"] += 1
        else:
            pair_stats[(p2_key, p1_key)]["wins"] += 1

    # Keys of top-N decks used to qualify entries (by meta share)
    top_qual_keys = {f"{c['leader']}|||{c['base_key']}" for c in combos[:qualify_top_n]}

    result = []
    for deck in combos:
        deck_key   = f"{deck['leader']}|||{deck['base_key']}"
        deck_share = deck["decks"] / total_decks

        # Require data against min_opponents of the top qualify_top_n decks
        qual_count = sum(
            1 for opp_key in top_qual_keys
            if opp_key != deck_key
            and pair_stats.get((deck_key, opp_key), {}).get("matches", 0) >= min_matches
        )
        if qual_count < min_opponents:
            continue

        ev_num      = 0.0
        ev_den      = 0.0
        matchups    = []

        for opp in combos:
            opp_key   = f"{opp['leader']}|||{opp['base_key']}"
            if opp_key == deck_key:
                continue
            opp_share = opp["decks"] / total_decks
            stat      = pair_stats.get((deck_key, opp_key), {"wins": 0, "matches": 0})
            if stat["matches"] < min_matches:
                continue
            wr = stat["wins"] / stat["matches"]
            ev_num += opp_share * wr
            ev_den += opp_share
            matchups.append({
                "opponent":            opp["leader"],
                "opponent_base_group": opp["base_group"],
                "opponent_base_key":   opp["base_key"],
                "opponent_share":      round(opp_share, 4),
                "win_rate":            round(wr, 4),
                "matches":             stat["matches"],
            })

        field_ev = round(ev_num / ev_den, 4) if ev_den > 0 else None
        matchups.sort(key=lambda x: -x["win_rate"])

        result.append({
            "leader":        deck["leader"],
            "base_group":    deck["base_group"],
            "base_key":      deck["base_key"],
            "base_aspect":   deck["base_aspect"],
            "leader_aspect": deck["leader_aspect"],
            "bases":         deck["bases"],
            "decks":      deck["decks"],
            "meta_share": round(deck_share, 4),
            "field_ev":   field_ev,
            "coverage":   round(ev_den, 4),
            "matchups":   matchups,
        })

    result.sort(key=lambda x: (-(x["field_ev"] or 0), -x["decks"]))
    out = {"decks": result, "total_decks": total_decks}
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


@app.get("/api/events/{event_id}/top8")
def event_top8(event_id: int):
    """Top 8 standings for a single event with player name, leader, base, decklist URL."""
    rows = db.fetchall("""
        SELECT
            s.id,
            s.placement,
            s.player_name,
            s.leader,
            s.base,
            s.decklist_url,
            s.has_decklist,
            s.match_wins,
            s.match_losses
        FROM standings s
        WHERE s.event_id = %s
          AND s.placement <= 8
          AND s.placement IS NOT NULL
        ORDER BY s.placement
    """, [event_id, event_id])
    return rows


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
        out = di.suggest(parsed["main"], parsed["leader"], parsed["base"], body.get("meta_id"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    out["deck_name"] = parsed.get("name")
    out["unrecognized"] = parsed["unknown"]
    return out


@app.get("/api/deck/analyze")
def analyze_deck(url: str = Query(...)):
    """
    Fetch a deck from a swudb.com link and compare it to meta stats.
    e.g. url=https://swudb.com/deck/xcMDHCSSPxG
    """
    import requests as req

    # Extract deck ID from URL
    m = re.search(r'swudb\.com/deck/([A-Za-z0-9]+)', url)
    if not m:
        raise HTTPException(status_code=400, detail="Invalid swudb.com deck URL. Expected format: https://swudb.com/deck/DECKID")
    deck_id = m.group(1)

    # Fetch deck JSON from swudb
    try:
        resp = req.get(f"https://swudb.com/api/getDeckJson/{deck_id}", timeout=10,
                       headers={"User-Agent": "Mozilla/5.0"})
        resp.raise_for_status()
        deck_json = resp.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Could not fetch deck from swudb: {e}")

    leader_entry  = deck_json.get("leader") or {}
    base_entry    = deck_json.get("base")   or {}
    deck_entries  = deck_json.get("deck",      [])
    sb_entries    = deck_json.get("sideboard", [])
    leader_id     = leader_entry.get("id", "")
    base_id       = base_entry.get("id", "")

    if not leader_id:
        raise HTTPException(status_code=400, detail="Deck has no leader")

    # Resolve card IDs (format: SET_NUMBER e.g. LAW_006) to card names
    def parse_card_id(card_id):
        parts = card_id.split("_", 1)
        if len(parts) != 2: return None, None
        return parts[0], parts[1].lstrip("0") or "0"

    all_entries = deck_entries + sb_entries + [leader_entry, base_entry]
    all_ids = list({e["id"] for e in all_entries if e.get("id")})

    # Build query: match by set_code + number extracted from image URL
    # URL pattern: card_{set_prefix}{number_6digit}_EN_... 
    # e.g. LAW_006 -> set_code=LAW, number=6 -> image contains '010006'
    id_clauses, id_params = [], []
    for cid in all_ids:
        set_code, num = parse_card_id(cid)
        if set_code and num:
            padded = num.zfill(3)
            id_clauses.append("(set_code = %s AND front_image_url LIKE %s)")
            id_params.extend([set_code.upper(), f"%{padded}_%"])

    if not id_clauses:
        raise HTTPException(status_code=400, detail="Could not parse card IDs")

    rows = db.fetchall(f"""
        SELECT DISTINCT ON (set_code, name, subtitle)
            set_code,
            front_image_url,
            name,
            COALESCE(subtitle, '') AS subtitle,
            type   AS card_type,
            cost,
            arena,
            is_leader,
            is_base
        FROM cards
        WHERE variant_type = 'Standard'
          AND ({" OR ".join(id_clauses)})
        ORDER BY set_code, name, subtitle, set_code DESC
    """, id_params)

    # Build SET_NNN -> card lookup
    id_map = {}
    for r in rows:
        url_val = r.get("front_image_url") or ""
        m2 = re.search(r'card_\d{2}(\d{3})(\d{3})_', url_val)
        if m2:
            num = str(int(m2.group(2)))
            key = f"{r['set_code']}_{num.zfill(3)}"
            subtitle = r['subtitle']
            full_name = r['name'] + (' | ' + subtitle if subtitle else '')
            id_map[key] = {**r, "full_name": full_name}

    # Resolve leader and base
    leader_card = id_map.get(leader_id)
    base_card   = id_map.get(base_id)

    if not leader_card:
        raise HTTPException(status_code=400, detail=f"Could not find leader: {leader_id}")

    leader_lookup = leader_card["name"] + (", " + leader_card["subtitle"] if leader_card["subtitle"] else "")
    base_name     = base_card["name"] if base_card else None

    # Get base label
    base_label = None
    if base_name:
        br = db.fetchone("SELECT label FROM base_reference WHERE name = %s", (base_name,))
        if br:
            base_label = br["label"]

    # Fetch archetype stats
    stats_rows = db.fetchall("""
        WITH cs AS (
            SELECT dc.card_name, dc.is_sideboard,
                   COUNT(DISTINCT s.id)::INT   AS deck_count,
                   ROUND(AVG(dc.quantity), 2)  AS avg_copies,
                   COUNT(DISTINCT s.id) FILTER (
                       WHERE s.placement <= 8
                   )::INT AS t8_count
            FROM decklist_cards dc
            JOIN standings s ON s.id = dc.standing_id
            JOIN events e ON e.id = s.event_id
            WHERE s.leader = %s AND s.base = %s AND e.player_count IS NOT NULL
            GROUP BY dc.card_name, dc.is_sideboard
            HAVING COUNT(DISTINCT s.id) >= 3
        ),
        lt AS (
            SELECT
                COUNT(DISTINCT s.id)::INT AS total,
                COUNT(DISTINCT s.id) FILTER (
                    WHERE s.placement <= 8
                )::INT AS total_t8s
            FROM standings s JOIN events e ON e.id = s.event_id
            WHERE s.leader = %s AND s.base = %s AND e.player_count IS NOT NULL
        )
        SELECT cs.*, lt.total AS leader_total, lt.total_t8s AS leader_total_t8s,
               ROUND(cs.deck_count::numeric / NULLIF(lt.total, 0), 4) AS inclusion_rate,
               ROUND(
                   (cs.t8_count::numeric / NULLIF(cs.deck_count, 0))
                   / NULLIF(lt.total_t8s::numeric / NULLIF(lt.total, 0), 0)
               , 4) AS conversion
        FROM cs, lt
        ORDER BY inclusion_rate DESC
    """, [leader_lookup, base_name, leader_lookup, base_name])

    stats_by_name = {(r['card_name'], r['is_sideboard']): r for r in stats_rows}
    leader_total  = stats_rows[0]["leader_total"] if stats_rows else 0

    def enrich(entries, is_sb):
        out = []
        for e in entries:
            card = id_map.get(e["id"])
            if not card:
                out.append({"card_id": e["id"], "count": e["count"], "name": e["id"], "found": False})
                continue
            name  = card["full_name"]
            stats = stats_by_name.get((name, is_sb)) or stats_by_name.get((name, not is_sb))
            out.append({
                "card_id":        e["id"],
                "count":          e["count"],
                "name":           name,
                "card_type":      card["card_type"],
                "cost":           card["cost"],
                "arena":          card["arena"],
                "found":          True,
                "inclusion_rate": float(stats["inclusion_rate"]) if stats else None,
                "conversion":     float(stats["conversion"])     if stats and stats["conversion"] else None,
                "avg_copies":     float(stats["avg_copies"])     if stats else None,
                "t8_count":       stats["t8_count"]              if stats else None,
                "deck_count":     stats["deck_count"]            if stats else None,
                "leader_total":   leader_total,
            })
        return out

    deck_cards = enrich(deck_entries, False)
    sb_cards   = enrich(sb_entries,   True)

    all_names = {c["name"] for c in deck_cards + sb_cards if c["found"]}
    missing = [
        {
            "name":           r["card_name"],
            "inclusion_rate": float(r["inclusion_rate"]),
            "conversion":     float(r["conversion"]) if r["conversion"] else None,
            "avg_copies":     float(r["avg_copies"]),
            "deck_count":     r["deck_count"],
            "leader_total":   leader_total,
            "t8_count":       r["t8_count"],
        }
        for r in stats_rows
        if r["card_name"] not in all_names and not r["is_sideboard"]
    ]

    return {
        "leader":       leader_lookup,
        "base":         base_name,
        "base_label":   base_label,
        "leader_total": leader_total,
        "deck_name":    deck_json.get("metadata", {}).get("name", ""),
        "deck":         deck_cards,
        "sideboard":    sb_cards,
        "missing":      missing[:20],
    }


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


# =============================================================================
#  META OVERVIEW — Weekly wins + meta share with trend
# =============================================================================

@app.get("/api/meta-counter")
def meta_counter(
    weeks:  int = Query(2, description="Number of recent weeks to show"),
    format: str = Query("standard"),
):
    """
    Weekly meta overview: wins and deck share per leader per week,
    with week-on-week trend.
    Returns weeks most-recent-first, each with per-leader stats.
    """
    try:
        return _meta_counter_inner(weeks, format=format)
    except Exception as e:
        return {"error": str(e), "trace": traceback.format_exc()}


def _meta_counter_inner(weeks: int = 2, format: str = "standard"):
    t = _tnames(format)
    # Get distinct tournament weekends (Saturday-anchored), most recent first.
    # DOW: 0=Sunday,1=Monday,...,6=Saturday in PostgreSQL EXTRACT.
    # To find the Saturday of each event's weekend:
    #   - if the event is Saturday (DOW=6), use that date
    #   - if Sunday (DOW=0), go back 1 day to Saturday
    #   - otherwise snap forward to next Saturday
    # Simplest: Saturday = date - ((DOW + 1) % 7) gives the preceding/same Saturday.
    week_rows = db.fetchall(f"""
        SELECT DISTINCT
            (date::date - (((EXTRACT(DOW FROM date::timestamp)::int + 1) %% 7)) * INTERVAL '1 day')::date
                AS week_start,
            COUNT(DISTINCT id)::INT AS events
        FROM {t['events']}
        WHERE date IS NOT NULL
        GROUP BY week_start
        ORDER BY week_start DESC
        LIMIT %s
    """, [weeks + 1])  # fetch one extra to compute trend vs prior week

    if not week_rows:
        return {"weeks": []}

    week_starts = [r["week_start"] for r in week_rows]

    # For each weekend window (Sat–Sun) get per-leader stats
    result_weeks = []
    for i, ws in enumerate(week_starts[:weeks]):
        week_end = ws + timedelta(days=1)  # Saturday + 1 = Sunday

        rows = db.fetchall(f"""
            SELECT
                s.leader,
                s.base,
                COALESCE(c.aspects[1], 'none') AS base_aspect,
                COUNT(*)::INT                                          AS total_decks,
                COUNT(*) FILTER (WHERE s.placement = 1)::INT           AS wins,
                COUNT(*) FILTER (WHERE s.placement <= 8)::INT AS top8s,
                ROUND(COUNT(*)::numeric /
                    NULLIF(SUM(COUNT(*)) OVER (), 0), 4)               AS meta_share
            FROM {t['standings']} s
            JOIN {t['events']} e ON e.id = s.event_id
            LEFT JOIN LATERAL (
                SELECT aspects FROM cards
                WHERE name = s.base AND is_base = true AND variant_type = 'Standard'
                ORDER BY set_code DESC LIMIT 1
            ) c ON true
            WHERE s.leader IS NOT NULL AND s.leader != ''
              AND s.base IS NOT NULL AND s.base != ''
              AND e.date BETWEEN %s AND %s
            GROUP BY s.leader, s.base, c.aspects
            HAVING COUNT(*) >= 2
            ORDER BY wins DESC, top8s DESC, total_decks DESC
        """, [ws, week_end])

        result_weeks.append({
            "week_start":  str(ws),
            "week_end":    str(week_end),
            "event_count": next((r["events"] for r in week_rows if r["week_start"] == ws), 0),
            "leaders":     [{"leader": r["leader"], "base": r["base"],
                             "base_aspect": r["base_aspect"] or "none",
                             "wins": int(r["wins"]),
                             "top8s": int(r["top8s"]), "total_decks": int(r["total_decks"]),
                             "meta_share": float(r["meta_share"] or 0)}
                            for r in rows],
        })

    # Compute week-on-week delta if we have 2+ weeks
    if len(result_weeks) >= 2:
        def _combo_key(r): return r["leader"] + "|||" + (r.get("base") or "")
        last_week = {_combo_key(r): r for r in result_weeks[1]["leaders"]}
        for row in result_weeks[0]["leaders"]:
            prev = last_week.get(_combo_key(row))
            row["wins_delta"]       = row["wins"]       - (prev["wins"]       if prev else 0)
            row["top8s_delta"]      = row["top8s"]      - (prev["top8s"]      if prev else 0)
            row["meta_share_delta"] = round(row["meta_share"] - (prev["meta_share"] if prev else 0), 4)

    return {"weeks": result_weeks}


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



@app.get("/api/sealed/pool-stats")
def sealed_pool_stats():
    """Pool-based sealed stats using OCR data only (no melee match required)."""
    total_pools = db.fetchone("SELECT COUNT(*) AS n FROM sealed_pools")["n"]

    leaders = db.fetchall("""
        SELECT
            spc.card_name,
            c.back_image_url   AS art_url,
            c.aspects,
            COUNT(DISTINCT CASE WHEN spc.pool_count > 0 OR spc.played_count > 0
                           THEN spc.pool_id END)           AS times_in_pool,
            COUNT(DISTINCT CASE WHEN spc.played_count > 0
                           THEN spc.pool_id END)           AS times_chosen,
            LEAST(
              ROUND(100.0 *
                COUNT(DISTINCT CASE WHEN spc.played_count > 0 THEN spc.pool_id END)::numeric /
                NULLIF(COUNT(DISTINCT CASE WHEN spc.pool_count > 0 OR spc.played_count > 0
                             THEN spc.pool_id END), 0), 1),
              100
            )                                              AS pick_rate
        FROM sealed_pool_cards spc
        LEFT JOIN cards c
            ON c.is_leader = TRUE
            AND c.set_code = 'LAW'
            AND c.name = split_part(spc.card_name, ',', 1)
        WHERE spc.section = 'leader'
        GROUP BY spc.card_name, c.back_image_url, c.aspects
        ORDER BY pick_rate DESC NULLS LAST, times_chosen DESC
    """)

    cards = db.fetchall("""
        SELECT
            spc.card_name,
            spc.section,
            MIN(spc.card_number)                                                     AS card_number,
            COUNT(DISTINCT CASE WHEN spc.pool_count > 0 THEN spc.pool_id END)        AS pools_opened,
            COUNT(DISTINCT CASE WHEN spc.played_count > 0 THEN spc.pool_id END)      AS pools_played,
            ROUND(100.0 * COUNT(DISTINCT CASE WHEN spc.pool_count > 0
                           THEN spc.pool_id END)::numeric / %s, 1)                   AS pool_rate,
            LEAST(
              ROUND(100.0 *
                COUNT(DISTINCT CASE WHEN spc.played_count > 0 THEN spc.pool_id END)::numeric /
                NULLIF(COUNT(DISTINCT CASE WHEN spc.pool_count > 0 THEN spc.pool_id END), 0), 1),
              100
            )                                                                         AS play_rate
        FROM sealed_pool_cards spc
        WHERE spc.section NOT IN ('leader', 'base')
        GROUP BY spc.card_name, spc.section
        ORDER BY play_rate DESC NULLS LAST, pools_played DESC
    """, (total_pools,))

    section_pools = {
        r["section"]: r["pool_count"]
        for r in db.fetchall("""
            SELECT section, COUNT(DISTINCT pool_id) AS pool_count
            FROM sealed_pool_cards
            WHERE section NOT IN ('leader','base')
            GROUP BY section
        """)
    }

    return {
        "total_pools":  total_pools,
        "section_pools": section_pools,
        "leaders":      [dict(r) for r in leaders],
        "cards":        [dict(r) for r in cards],
    }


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
):
    """
    Generate a starting-point deck estimate for a leader.

    Algorithm:
    1. Find the top N standings (by combined win-rate + placement score) that have decklists.
       When placement_cutoff is set, only standings finishing in that position or better are used.
    2. Aggregate main deck cards from those standings, weighted by deck score.
    3. Build a main deck greedily by card score (inclusion rate × avg copies); target size derived from reference decks.
    4. Build a 10-card sideboard the same way from sideboard cards.
    5. Return meta context: reference deck count, avg win rate, top opponents by meta share.
    """
    t = _tnames(format)
    date_sql, date_params = meta_date_filter(meta_id)

    base_names  = [b.strip() for b in base_group.split('|') if b.strip()] if base_group else []
    base_filter = "AND s.base = ANY(%s::text[])" if base_names else ""
    base_params = [base_names] if base_names else []

    # For world-specific base groups (e.g. "Cunning Naboo" → group_key "cunning__naboo"),
    # require standings.world = that world — only decks that actually play world indicator
    # cards are included. Decks that just use the base without the trait are excluded.
    _WORLD_GK = re.compile(r'^[a-z]+__(naboo|endor|kashyyyk|tatooine)$')
    _expected_world: Optional[str] = None
    if base_names:
        # Collect worlds for all bases; only use a world filter when every base
        # maps to the same world (e.g. a pure "Vigilance Naboo" group).  When
        # bases span different worlds (e.g. "Vigilance" = Dune Sea + Great Grass
        # Plains) _expected_world stays None → plain filter (s.world IS NULL).
        _br_rows = db.fetchall(
            "SELECT group_key FROM base_reference WHERE name = ANY(%s::text[])",
            [base_names],
        )
        _worlds = {_WORLD_GK.match(r.get('group_key') or '').group(1)
                   for r in _br_rows
                   if _WORLD_GK.match(r.get('group_key') or '')}
        if len(_worlds) == 1:
            _expected_world = _worlds.pop()

    swt_join     = ""
    # World base group: require matching world indicator cards.
    # Plain base group (base_names set, no world expected): exclude world decklists so
    # world-base decklists (e.g. Great Grass Plains Naboo builds) don't bleed into a
    # plain Vigilance pool now that both map to vigilance__plain.
    # No base group at all: no world filter — use all decklists.
    world_filter = ("AND LOWER(s.world) = %s" if _expected_world
                    else ("AND s.world IS NULL"  if base_names else ""))
    world_params = [_expected_world] if _expected_world else []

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

    # Apply the PQ+ tier filter only when placement_cutoff is set and no
    # explicit meta/date filter is already in play (meta_date_filter already
    # appends a tier filter when meta_id or days is specified).
    _tier_sql, _tier_params = tier_filter_sql()      # default → PQ+
    extra_tier_sql    = _tier_sql    if (placement_cutoff and not date_sql) else ""
    extra_tier_params = _tier_params if (placement_cutoff and not date_sql) else []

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
            )                                                          AS deck_score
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
    score_by_id    = {r["standing_id"]: float(r["deck_score"]) for r in ref_rows}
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
        SELECT s.id, (s.placement <= 8) AS is_t8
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
                "card_score":   inc_rate * best_qty,
                "inc_rate_raw": inc_rate,
                "rate_3":       qc.get(3, 0) / n_ref,
                "rate_2":       qc.get(2, 0) / n_ref,
            })

        # Fill order: highest card_score (inc_rate × copies) first; rate_3/rate_2 break ties
        for bucket in type_buckets.values():
            bucket.sort(key=lambda x: (-x["card_score"], -x["rate_3"], -x["rate_2"]))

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
            displace_pool = sorted(
                [r for r in result
                 if r["name"] != e["card_name"]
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
        min_sb_rate = max(0.3, 5.0 / n_ref)
        entries = []
        for (name, is_sb), d in card_data.items():
            if not is_sb:
                continue
            already  = main_copies.get(name, 0)
            max_more = 3 - already
            if max_more <= 0:
                continue
            inc_rate  = d["deck_count"] / n_ref
            if inc_rate < min_sb_rate:
                continue
            best_qty  = min(_best_copies(d), max_more)
            entries.append({
                "card_name": name,
                "inc_rate":  inc_rate,
                "best_qty":  best_qty,
                "card_score": inc_rate * best_qty,
                "max_more":  max_more,
            })

        entries.sort(key=lambda x: x["card_score"], reverse=True)

        result, total = [], 0
        for e in entries:
            if total >= target:
                break
            copies = max(1, e["best_qty"])
            copies = min(copies, e["max_more"], target - total)
            if copies <= 0:
                continue
            result.append({"name": e["card_name"], "count": copies,
                           "incRate": round(e["inc_rate"], 3)})
            total += copies

        return result

    main_deck_entries = build_main_deck(target=target_main)
    main_copies       = {e["name"]: e["count"] for e in main_deck_entries}
    sideboard_entries = build_sideboard(main_copies, target=10)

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
        cn = row['collector_number']
        # Older sets (SOR/SHD/TWI) use 7-char format with 3-digit card numbers;
        # all others (including IC27/IBH with alpha prefixes) use 8+ chars with 4-digit.
        num_part = cn[-4:] if len(cn) >= 8 else cn[-3:]
        return f"{row['set_code']}_{int(num_part):03d}"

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
            COUNT(*) * 1.0 / SUM(COUNT(*)) OVER ()      AS meta_share
        FROM {t['standings']} s
        JOIN {t['events']} e ON e.id = s.event_id
        WHERE s.leader IS NOT NULL
          AND s.leader != %s
          AND e.player_count >= 16
          {date_sql}
        GROUP BY s.leader
        ORDER BY total_decks DESC
        LIMIT 8
    """, [leader, *date_params])

    # ── Step 5: build deckbuilder-importable JSON ─────────────────────────────
    leader_id = make_id(leader_row) if leader_row else None
    base_id   = make_id(base_row)   if base_row   else resolve_id(suggested_base)

    leader_short     = leader.split(",")[0].strip()
    deck_base_label  = base_label or (base_names[0] if base_names else None)

    return {
        "metadata": {
            "name":   f"{leader_short}{' - ' + deck_base_label if deck_base_label else ''} - Generated at swu.guru",
            "author": "swu.guru",
        },
        "leader": {"id": leader_id, "count": 1} if leader_id else None,
        "base":   {"id": base_id,   "count": 1} if base_id   else None,
        "deck": [
            {"id": resolve_id(e["name"]), "count": e["count"], "_name": e["name"], "_incRate": e["incRate"]}
            for e in main_deck_entries
            if resolve_id(e["name"])
        ],
        "sideboard": [
            {"id": resolve_id(e["name"]), "count": e["count"], "_name": e["name"], "_incRate": e["incRate"]}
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
# The official calendar embeds PQ tables as static CMS HTML for all upcoming
# sets. The event-search API only has events once stores register individually.
# We serve both merged: API entry wins when both exist (it has reg URL + cost).
# Results are cached 4 h; store coordinates are cached for the process lifetime.

_PQ_CACHE: dict = {"ts": 0.0, "data": None}
_PQ_LOC_CACHE: dict = {}  # store_id -> {lat, lon, name, address, country}
_PQ_CACHE_TTL = 4 * 3600

_SWU_CALENDAR   = "https://starwarsunlimited.com/organized-play-calendar"
_SWU_EVENTS_API = "https://admin.starwarsunlimited.com/api/event-search"
_SWU_LOC_API    = "https://admin.starwarsunlimited.com/api/locations"


def _parse_pq_date(text: str) -> str | None:
    """'Saturday, November 7, 2026' -> '2026-11-07'"""
    if "," in text:
        _, text = text.split(",", 1)
    try:
        return datetime.strptime(text.strip(), "%B %d, %Y").strftime("%Y-%m-%d")
    except ValueError:
        return None


async def _calendar_events(client: httpx.AsyncClient) -> list[dict]:
    resp = await client.get(_SWU_CALENDAR, timeout=20, follow_redirects=True)
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', resp.text, re.DOTALL)
    if not m:
        return []
    page_data = json.loads(m.group(1))
    content   = page_data["props"]["pageProps"]["content"]
    pq_block  = next((c for c in content if c.get("heading") == "Planetary Qualifiers"), None)
    if not pq_block:
        return []

    events = []
    for block in re.findall(r"<details>(.*?)</details>", pq_block["body"], re.DOTALL):
        for row in re.findall(r"<tr>(.*?)</tr>", block, re.DOTALL):
            cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.DOTALL)
            if len(cells) < 4:
                continue
            store_m  = re.search(r"/search\?(?:&amp;)?store=(\d+)", cells[1])
            store_id = store_m.group(1) if store_m else None
            clean    = [re.sub(r"<[^>]+>", "", c).strip().replace("\xa0", "") for c in cells]
            date     = _parse_pq_date(clean[0])
            if not date or clean[0].lower() == "date":
                continue
            events.append({
                "store_id":   store_id,
                "date":       date,
                "store_name": clean[1] if len(clean) > 1 else "",
                "format":     clean[2] if len(clean) > 2 else "",
                "city":       clean[3] if len(clean) > 3 else "",
                "country":    clean[5] if len(clean) > 5 else "",
            })
    return events


async def _api_events(client: httpx.AsyncClient) -> list[dict]:
    now_ms, page, events = int(_time.time() * 1000), 1, []
    while True:
        resp = await client.get(_SWU_EVENTS_API, params={
            "locale": "en", "populate[0]": "*",
            "pagination[pageSize]": 100, "pagination[page]": page,
            "filters[$and][0][type][id][$eq]": 4,
            "filters[startDate][$gte]": now_ms,
            "sort[0]": "startDate:asc",
        }, timeout=15)
        data  = resp.json()
        for item in data.get("data", []):
            a        = item["attributes"]
            loc_data = (a.get("location") or {}).get("data") or {}
            loc_id   = str(loc_data.get("id", ""))
            loc_a    = loc_data.get("attributes", {})
            addr     = loc_a.get("address", {})
            fmt_name = (((a.get("format") or {}).get("data") or {}).get("attributes") or {}).get("name", "")
            events.append({
                "store_id":   loc_id,
                "date":       a.get("startDate", "")[:10],
                "name":       a.get("name", ""),
                "cost":       a.get("cost", ""),
                "url":        a.get("url", ""),
                "format":     fmt_name,
                "store_name": loc_a.get("name", ""),
                "lat":        addr.get("latitude"),
                "lon":        addr.get("longitude"),
                "address":    addr,
                "country":    addr.get("country", ""),
            })
        pg = data.get("meta", {}).get("pagination", {})
        if page >= pg.get("pageCount", 1):
            break
        page += 1
    return events


async def _resolve_location(client: httpx.AsyncClient, store_id: str) -> None:
    if store_id in _PQ_LOC_CACHE:
        return
    try:
        resp  = await client.get(f"{_SWU_LOC_API}/{store_id}?populate=address", timeout=10)
        attrs = (resp.json().get("data") or {}).get("attributes", {})
        addr  = attrs.get("address", {})
        _PQ_LOC_CACHE[store_id] = {
            "lat":     addr.get("latitude"),
            "lon":     addr.get("longitude"),
            "name":    attrs.get("name", ""),
            "address": addr,
            "country": addr.get("country", ""),
        }
    except Exception:
        _PQ_LOC_CACHE[store_id] = {"lat": None, "lon": None, "name": "", "address": {}, "country": ""}


@app.get("/api/pq-finder")
async def pq_finder():
    now = _time.time()
    if _PQ_CACHE["data"] is not None and now < _PQ_CACHE["ts"] + _PQ_CACHE_TTL:
        return _PQ_CACHE["data"]

    async with httpx.AsyncClient() as client:
        cal, api = await asyncio.gather(
            _calendar_events(client),
            _api_events(client),
        )

    # API events keyed by (store_id, date) for deduplication
    api_keys = {(e["store_id"], e["date"]) for e in api if e["store_id"]}

    # Resolve coordinates for calendar-only stores in parallel batches of 20
    uncached = list({
        e["store_id"] for e in cal
        if e.get("store_id")
        and (e["store_id"], e["date"]) not in api_keys
        and e["store_id"] not in _PQ_LOC_CACHE
    })
    if uncached:
        async with httpx.AsyncClient() as client:
            for i in range(0, len(uncached), 20):
                await asyncio.gather(*[_resolve_location(client, sid) for sid in uncached[i:i+20]])

    # Build merged result — API entries first (richer data), then calendar-only
    seen, result = set(), []

    for e in api:
        key = (e["store_id"], e["date"])
        seen.add(key)
        result.append({
            "storeName": e["store_name"],
            "storeId":   e["store_id"],
            "name":      e["name"],
            "startDate": e["date"],
            "cost":      e["cost"],
            "url":       e["url"],
            "format":    e["format"],
            "lat":       e["lat"],
            "lon":       e["lon"],
            "address":   e["address"],
            "country":   e["country"],
        })

    for e in cal:
        key = (e.get("store_id", ""), e["date"])
        if key in seen:
            continue
        seen.add(key)
        loc  = _PQ_LOC_CACHE.get(e["store_id"], {}) if e.get("store_id") else {}
        addr = loc.get("address") or {"city": e.get("city", ""), "country": e.get("country", "")}
        result.append({
            "storeName": loc.get("name") or e["store_name"],
            "storeId":   e.get("store_id", ""),
            "name":      e["store_name"],
            "startDate": e["date"],
            "cost":      "",
            "url":       "",
            "format":    e["format"],
            "lat":       loc.get("lat"),
            "lon":       loc.get("lon"),
            "address":   addr,
            "country":   e.get("country", ""),
        })

    result.sort(key=lambda x: x["startDate"])
    out = {"events": result, "total": len(result)}
    _PQ_CACHE.update({"ts": now, "data": out})
    return out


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


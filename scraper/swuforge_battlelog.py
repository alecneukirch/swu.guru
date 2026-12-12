"""
Poll a swuforge.com team battle log and store new games in team_battle_log.
New games are also posted to a Discord webhook (with a user mention).

Env:
  SWUFORGE_SESSION           value of the __Secure-authjs.session-token cookie
  SWUFORGE_TEAM_ID           team id from the battle-log URL
  DISCORD_BATTLELOG_WEBHOOK  optional; Discord webhook URL for new-game posts
  DISCORD_BATTLELOG_USER_ID  optional; Discord user id to @mention

Usage:
  python -m scraper.swuforge_battlelog              # poll (cron, every 2 min)
  python -m scraper.swuforge_battlelog --no-notify  # store only, no Discord

The first run (empty table) backfills the full history without posting.
"""
import argparse
import json
import os
import sys
import time

import requests

import db

API = "https://swuforge.com/api/karabast/teams/{team}/buckets"
UA = "Mozilla/5.0 (swu.guru battle-log poller)"
MAX_PAGES = 200


def ensure_table():
    db.execute("""
        CREATE TABLE IF NOT EXISTS team_battle_log (
            game_id            TEXT PRIMARY KEY,
            team_id            TEXT NOT NULL,
            lobby_id           TEXT,
            lobby_name         TEXT,
            game_number        INT,
            played_at          TIMESTAMPTZ,
            result             TEXT,
            rounds             INT,
            is_team_mirror     BOOLEAN,
            pilot_name         TEXT,
            pilot_user_id      TEXT,
            profile_id         TEXT,
            my_leader          TEXT,
            my_leader_title    TEXT,
            my_base            TEXT,
            my_base_title      TEXT,
            my_base_label      TEXT,
            my_aspects         TEXT[],
            deck_id            TEXT,
            deck_name          TEXT,
            opp_name           TEXT,
            opp_leader         TEXT,
            opp_leader_title   TEXT,
            opp_base           TEXT,
            opp_base_title     TEXT,
            opp_base_label     TEXT,
            opp_aspects        TEXT[],
            opp_deck_name      TEXT,
            tags               TEXT[],
            raw                JSONB,
            first_seen_at      TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS team_battle_log_played_idx ON team_battle_log (played_at DESC)")
    db.execute("""
        CREATE TABLE IF NOT EXISTS team_battle_log_state (
            team_id    TEXT PRIMARY KEY,
            auth_ok    BOOLEAN NOT NULL DEFAULT true,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)


class AuthError(RuntimeError):
    pass


def replay_url(rec: dict, team: str) -> str | None:
    if not (rec.get("lobby_id") and rec.get("profile_id") and rec.get("game_id")):
        return None
    return (f"https://swuforge.com/battle-log/m/{rec['lobby_id']}/{rec['profile_id']}/{rec['game_id']}"
            f"?from=%2Fteams%2F{team}%2Fbattle-log")


def set_auth_state(team: str, ok: bool, webhook: str | None, user_id: str | None):
    """Ping Discord once when the cookie stops working, and once when it works again."""
    row = db.fetchone("SELECT auth_ok FROM team_battle_log_state WHERE team_id = %s", [team])
    prev = True if row is None else row["auth_ok"]
    db.execute("""
        INSERT INTO team_battle_log_state (team_id, auth_ok, updated_at) VALUES (%s, %s, now())
        ON CONFLICT (team_id) DO UPDATE SET auth_ok = EXCLUDED.auth_ok, updated_at = now()
    """, [team, ok])
    if prev == ok or not webhook:
        return
    if ok:
        msg = "✅ swuforge battle-log poller is working again."
    else:
        msg = ("⚠️ swuforge session cookie expired — battle-log polling is paused. "
               "Grab a fresh `__Secure-authjs.session-token` and update `SWUFORGE_SESSION` in `.env`, "
               "then `docker compose up -d scheduler`.")
    content = (f"<@{user_id}> " if user_id else "") + msg
    try:
        requests.post(webhook, json={"content": content,
                                     "allowed_mentions": {"users": [user_id] if user_id else []}},
                      timeout=15).raise_for_status()
    except Exception as e:
        print("  [warn] discord auth alert failed:", e)


def fetch_page(session: requests.Session, team: str, cursor: str | None) -> dict:
    params = {"period": "all", "mode": "chronological"}
    if cursor:
        params["cursor"] = cursor
    r = session.get(API.format(team=team), params=params, timeout=30, allow_redirects=False)
    if r.status_code in (301, 302, 303, 307, 401, 403):
        raise AuthError(f"swuforge auth failed (HTTP {r.status_code}) — SWUFORGE_SESSION cookie expired?")
    r.raise_for_status()
    return r.json()


def _aspects(lst) -> list[str]:
    return [a.get("name") for a in (lst or []) if a.get("name")]


def to_record(row: dict, team: str) -> dict:
    m = row.get("match") or {}
    raw = dict(row)
    if isinstance(raw.get("match"), dict):
        raw["match"] = {k: v for k, v in raw["match"].items() if k != "recordedByImage"}
    return {
        "game_id":          row["gameId"],
        "team_id":          team,
        "lobby_id":         row.get("lobbyId"),
        "lobby_name":       m.get("lobbyName"),
        "game_number":      row.get("gameNumber"),
        "played_at":        row.get("playedAt"),
        "result":           row.get("result"),
        "rounds":           row.get("rounds"),
        "is_team_mirror":   row.get("isTeamMirror"),
        "pilot_name":       m.get("recordedByName"),
        "pilot_user_id":    m.get("recordedByUserId"),
        "profile_id":       row.get("profileId"),
        "my_leader":        row.get("myLeader"),
        "my_leader_title":  row.get("myLeaderTitle") or row.get("myLeaderName"),
        "my_base":          row.get("myBase"),
        "my_base_title":    row.get("myBaseTitle"),
        "my_base_label":    row.get("myBaseLabel"),
        "my_aspects":       _aspects(row.get("myAspects")),
        "deck_id":          m.get("deckId"),
        "deck_name":        m.get("deckName") or m.get("karabastDeckName"),
        "opp_name":         row.get("opponentName"),
        "opp_leader":       row.get("opponentLeader"),
        "opp_leader_title": row.get("opponentLeaderTitle") or row.get("opponentLeaderName"),
        "opp_base":         row.get("opponentBase"),
        "opp_base_title":   row.get("opponentBaseTitle"),
        "opp_base_label":   row.get("opponentBaseLabel"),
        "opp_aspects":      _aspects(row.get("opponentAspects")),
        "opp_deck_name":    row.get("opponentDeckName"),
        "tags":             [t.get("name") if isinstance(t, dict) else str(t) for t in (m.get("appliedTags") or [])],
        "raw":              json.dumps(raw),
    }


COLS = list(to_record({"gameId": "x"}, "x").keys())


def insert(rec: dict) -> bool:
    ph = ", ".join(["%s::jsonb" if c == "raw" else "%s" for c in COLS])
    row = db.fetchone(
        f"INSERT INTO team_battle_log ({', '.join(COLS)}) VALUES ({ph}) "
        f"ON CONFLICT (game_id) DO NOTHING RETURNING game_id",
        [rec[c] for c in COLS],
    )
    return row is not None


def discord_post(webhook: str, user_id: str | None, rec: dict, team: str):
    res = (rec["result"] or "?").lower()
    icon, color = {"win": ("✅", 0x22C55E), "loss": ("❌", 0xEF4444)}.get(res, ("➖", 0x94A3B8))
    mine = rec["my_leader_title"] or rec["my_leader"] or "?"
    if rec["my_base_title"]:
        mine += f" · {rec['my_base_title']}"
    opp = rec["opp_leader_title"] or rec["opp_leader"] or "?"
    if rec["opp_base_title"]:
        opp += f" · {rec['opp_base_title']}"
    fields = [
        {"name": "Pilot", "value": rec["pilot_name"] or "?", "inline": True},
        {"name": "Game", "value": f"G{rec['game_number'] or '?'} · {rec['rounds'] or '?'} rounds", "inline": True},
        {"name": "Lobby", "value": rec["lobby_name"] or "—", "inline": True},
        {"name": "Deck", "value": mine + (f"\n*{rec['deck_name']}*" if rec["deck_name"] else ""), "inline": False},
        {"name": "Opponent", "value": opp + (f"\n{rec['opp_name']}" if rec["opp_name"] else ""), "inline": False},
    ]
    url = replay_url(rec, team)
    if url:
        fields.append({"name": "Replay", "value": f"[Watch on swuforge]({url})", "inline": False})
    payload = {
        "content": f"<@{user_id}>" if user_id else None,
        "allowed_mentions": {"users": [user_id] if user_id else []},
        "embeds": [{
            "title": f"{icon} {res.title()} vs {rec['opp_leader_title'] or '?'}",
            "color": color,
            "url": url,
            "fields": fields,
            "timestamp": rec["played_at"],
        }],
    }
    for _ in range(3):
        r = requests.post(webhook, json=payload, timeout=15)
        if r.status_code == 429:
            time.sleep(float((r.json() or {}).get("retry_after", 2)))
            continue
        r.raise_for_status()
        return
    print("  [warn] discord rate-limited, giving up on", rec["game_id"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-notify", action="store_true")
    args = ap.parse_args()

    token = os.environ.get("SWUFORGE_SESSION")
    team = os.environ.get("SWUFORGE_TEAM_ID")
    if not token or not team:
        print("[battlelog] SWUFORGE_SESSION / SWUFORGE_TEAM_ID not set")
        sys.exit(1)
    webhook = os.environ.get("DISCORD_BATTLELOG_WEBHOOK")
    user_id = os.environ.get("DISCORD_BATTLELOG_USER_ID")

    ensure_table()
    backfill = db.fetchone("SELECT 1 AS x FROM team_battle_log WHERE team_id = %s LIMIT 1", [team]) is None
    known = {r["game_id"] for r in db.fetchall("SELECT game_id FROM team_battle_log WHERE team_id = %s", [team])}

    s = requests.Session()
    s.headers["User-Agent"] = UA
    s.cookies.set("__Secure-authjs.session-token", token, domain="swuforge.com")

    new_recs, cursor = [], None
    try:
        first = fetch_page(s, team, None)
    except AuthError as e:
        print("[battlelog]", e)
        set_auth_state(team, False, webhook, user_id)
        sys.exit(1)
    set_auth_state(team, True, webhook, user_id)

    for page in range(MAX_PAGES):
        data = first if page == 0 else fetch_page(s, team, cursor)
        rows = data.get("rows") or []
        fresh = [r for r in rows if r.get("gameId") and r["gameId"] not in known]
        new_recs += [to_record(r, team) for r in fresh]
        known.update(r["gameId"] for r in fresh)
        cursor = data.get("nextCursor")
        # Stop once a page brings nothing new (unless backfilling everything)
        if not cursor or not rows or (not fresh and not backfill):
            break

    # Oldest first, so Discord posts read in order
    new_recs.sort(key=lambda r: r["played_at"] or "")
    inserted = [r for r in new_recs if insert(r)]
    print(f"[battlelog] {len(inserted)} new game(s){' (backfill, not posted)' if backfill else ''}")

    if webhook and not backfill and not args.no_notify:
        for rec in inserted:
            try:
                discord_post(webhook, user_id, rec, team)
            except Exception as e:
                print("  [warn] discord post failed:", e)
            time.sleep(0.6)


if __name__ == "__main__":
    main()

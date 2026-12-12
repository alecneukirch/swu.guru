"""
scraper/deck_insights.py
~~~~~~~~~~~~~~~~~~~~~~~~
Analyzes decklists from a Premier meta and stores what separates winning
decks from losing ones, so a submitted decklist can later be compared
against them (see `deck_features()` + the deck_insight_* tables).

Win rate = match win rate (draws = half), weighted by matches played.
Everything is measured *within* a leader+base (or leader, all bases),
because archetypes differ far more from each other than decks within one
archetype do: comparing a Hemlock deck to a Wicket deck says nothing about
whether a Hemlock deck should run more units.

Tables (all keyed by meta_id, rebuilt on each run):
  deck_features              one row per decklist: structural features
  deck_insight_archetype     per leader+base (base='*' = all bases):
                             typical structure (p25/p50/p75) and the
                             structure of decks that beat the archetype's WR
  deck_insight_card          per leader+base (and base='*'): each card's
                             play rate, usual copy count, WR with vs without
  deck_insight_card_global   cards that help across many archetypes
  deck_insight_feature       per scope (all / deploy<=5 / deploy>=6):
                             how each structural stat moves WR within an archetype

Usage:
    python -m scraper.deck_insights              # current Premier meta
    python -m scraper.deck_insights --meta IC27
"""

import argparse
import json
import logging
import math
from collections import Counter, defaultdict

import db

log = logging.getLogger("deck_insights")

# Shrinkage: pseudo-matches added to the smaller side of a with/without
# comparison, pulling small-sample lifts toward 0.
SHRINK_GAMES = 20
MIN_ARCH_DECKS = 8      # archetype needs this many decks to get card stats
MIN_GAMES = 3           # deck needs this many matches to count
MIN_MAIN = 45           # ignore incomplete decklists

FEATURES = [
    "size", "units", "events", "upgrades", "ground", "space", "avg_cost",
    "off_aspect", "c0_1", "c2", "c3", "c4", "c5", "c6p",
]


# ── Card reference ───────────────────────────────────────────────────────────

def _card_key(name, subtitle):
    return f"{name} | {subtitle}" if subtitle else name


def load_card_ref():
    """Return (cards, leaders, bases) lookups keyed the way standings/decklists name them."""
    cards, leaders, bases = {}, {}, {}
    for c in db.fetchall(
        "SELECT name, subtitle, type, cost, arena, aspects FROM cards"
    ):
        if c["type"] == "Leader":
            leaders[f"{c['name']}, {c['subtitle'] or ''}"] = c
        elif c["type"] == "Base":
            bases.setdefault(c["name"], c)
        else:
            cards.setdefault(_card_key(c["name"], c["subtitle"]), c)
    return cards, leaders, bases


def deck_features(main: dict, leader: str, base: str, ref=None) -> dict | None:
    """
    Structural features of a main deck. `main` maps card name
    ("Name | Subtitle" for units) -> quantity. Leader/base rows are ignored.
    Returns None if the leader is unknown.
    """
    cards, leaders, bases = ref or load_card_ref()
    lc = leaders.get(leader)
    if not lc:
        return None
    bc = bases.get(base) or {}
    have = Counter(lc["aspects"] or []) + Counter(bc.get("aspects") or [])
    f = Counter()
    unknown = []
    cost_sum = 0
    for name, q in main.items():
        c = cards.get(name)
        if not c:
            if name not in leaders and name not in bases:
                unknown.append(name)
            continue
        f["size"] += q
        t = c["type"]
        if t == "Unit":
            f["units"] += q
            f["ground" if c["arena"] == "Ground" else "space"] += q
        elif t == "Event":
            f["events"] += q
        elif t == "Upgrade":
            f["upgrades"] += q
        cost = c["cost"] or 0
        cost_sum += cost * q
        bucket = "c0_1" if cost <= 1 else ("c6p" if cost >= 6 else f"c{cost}")
        f[bucket] += q
        need = Counter(c["aspects"] or [])
        if any(v > have[a] for a, v in need.items()):
            f["off_aspect"] += q
    out = {k: f[k] for k in FEATURES if k != "avg_cost"}
    out["avg_cost"] = round(cost_sum / f["size"], 3) if f["size"] else 0
    out["deploy_cost"] = lc["cost"]
    out["unknown_cards"] = unknown
    return out


# ── Small stats helpers (no numpy in the images) ─────────────────────────────

def _wmean(xs, ws):
    tw = sum(ws)
    return sum(x * w for x, w in zip(xs, ws)) / tw if tw else 0.0


def _pct(xs, p):
    s = sorted(xs)
    if not s:
        return None
    k = (len(s) - 1) * p
    lo, hi = math.floor(k), math.ceil(k)
    return round(s[lo] + (s[hi] - s[lo]) * (k - lo), 2)


def _wcorr_slope(x, y, w):
    mx, my = _wmean(x, w), _wmean(y, w)
    sxy = sum(wi * (a - mx) * (b - my) for a, b, wi in zip(x, y, w))
    sxx = sum(wi * (a - mx) ** 2 for a, wi in zip(x, w))
    syy = sum(wi * (b - my) ** 2 for b, wi in zip(y, w))
    if sxx == 0 or syy == 0:
        return None, None
    return sxy / math.sqrt(sxx * syy), sxy / sxx


# ── Schema ───────────────────────────────────────────────────────────────────

SCHEMA = """
CREATE TABLE IF NOT EXISTS deck_features (
    standing_id  integer PRIMARY KEY,
    meta_id      text NOT NULL,
    leader       text NOT NULL,
    base         text NOT NULL,
    win_rate     numeric NOT NULL,
    games        integer NOT NULL,
    top8         boolean NOT NULL,
    features     jsonb NOT NULL,
    cards        jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS deck_features_arch ON deck_features (meta_id, leader, base);

CREATE TABLE IF NOT EXISTS deck_insight_archetype (
    meta_id        text NOT NULL,
    leader         text NOT NULL,
    base           text NOT NULL,          -- '*' = all bases for this leader
    deploy_cost    integer,
    n_decks        integer NOT NULL,
    games          integer NOT NULL,
    win_rate       numeric NOT NULL,
    top8           integer NOT NULL,
    profile        jsonb NOT NULL,         -- feature -> {p25, p50, p75, mean}
    winner_profile jsonb NOT NULL,         -- feature -> mean among decks above archetype WR
    feature_effects jsonb NOT NULL,        -- feature -> {r, slope}  (WR per +1 card)
    computed_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (meta_id, leader, base)
);

CREATE TABLE IF NOT EXISTS deck_insight_card (
    meta_id      text NOT NULL,
    leader       text NOT NULL,
    base         text NOT NULL,            -- '*' = all bases for this leader
    card_name    text NOT NULL,
    n_with       integer NOT NULL,
    play_rate    numeric NOT NULL,         -- share of archetype decks running it
    avg_qty      numeric NOT NULL,         -- among decks running it
    qty_dist     jsonb NOT NULL,           -- {"1": n, "2": n, "3": n}
    wr_with      numeric,
    wr_without   numeric,
    lift         numeric,                  -- shrunk (wr_with - wr_without)
    lift_raw     numeric,
    PRIMARY KEY (meta_id, leader, base, card_name)
);

CREATE TABLE IF NOT EXISTS deck_insight_card_global (
    meta_id       text NOT NULL,
    card_name     text NOT NULL,
    lift          numeric NOT NULL,        -- pooled within-archetype lift, shrunk
    n_decks       integer NOT NULL,
    n_archetypes  integer NOT NULL,
    n_leaders     integer NOT NULL,
    PRIMARY KEY (meta_id, card_name)
);

CREATE TABLE IF NOT EXISTS deck_insight_feature (
    meta_id   text NOT NULL,
    scope     text NOT NULL,               -- all | deploy_le5 | deploy_ge6
    feature   text NOT NULL,
    r         numeric,
    slope     numeric,                     -- WR change per +1 (card or cost point)
    se_r      numeric,
    n_decks   integer NOT NULL,
    PRIMARY KEY (meta_id, scope, feature)
);
"""


# ── Build ────────────────────────────────────────────────────────────────────

def resolve_meta(meta_id):
    if meta_id:
        m = db.fetchone("SELECT * FROM metas WHERE id = %s", (meta_id,))
    else:
        m = db.fetchone(
            "SELECT * FROM metas WHERE is_current AND format = 'premiere' "
            "ORDER BY start_date DESC LIMIT 1"
        )
    if not m:
        raise SystemExit(f"meta not found: {meta_id or 'current premiere'}")
    return m


def load_decks(meta, ref):
    standings = db.fetchall(
        """SELECT s.id, s.leader, s.base, s.placement, s.match_wins, s.match_losses,
                  s.match_draws, e.player_count
             FROM standings s JOIN events e ON e.id = s.event_id
            WHERE e.set_code = %s AND e.date >= %s
              AND (%s::date IS NULL OR e.date < %s::date)
              AND s.has_decklist AND s.leader IS NOT NULL AND s.base IS NOT NULL""",
        (meta["set_code"], meta["start_date"], meta["end_date"], meta["end_date"]),
    )
    ids = [s["id"] for s in standings]
    main = defaultdict(dict)
    if ids:
        for r in db.fetchall(
            "SELECT standing_id, card_name, quantity FROM decklist_cards "
            "WHERE standing_id = ANY(%s) AND NOT is_sideboard",
            (ids,),
        ):
            main[r["standing_id"]][r["card_name"]] = r["quantity"]

    decks = []
    for s in standings:
        gp = (s["match_wins"] or 0) + (s["match_losses"] or 0) + (s["match_draws"] or 0)
        if gp < MIN_GAMES:
            continue
        f = deck_features(main[s["id"]], s["leader"], s["base"], ref)
        if not f or f["size"] < MIN_MAIN:
            continue
        cards = {k: v for k, v in main[s["id"]].items() if k in ref[0]}
        decks.append(dict(
            sid=s["id"], leader=s["leader"], base=s["base"], f=f, cards=cards, gp=gp,
            wr=((s["match_wins"] or 0) + 0.5 * (s["match_draws"] or 0)) / gp,
            top8=bool((s["placement"] or 999) <= 8 and (s["player_count"] or 0) >= 16),
        ))
    return decks


def _group_stats(v):
    w = [d["gp"] for d in v]
    wr = _wmean([d["wr"] for d in v], w)
    profile = {}
    winner = {}
    effects = {}
    above = [d for d in v if d["wr"] > wr]
    for k in FEATURES:
        xs = [d["f"][k] for d in v]
        profile[k] = {"p25": _pct(xs, .25), "p50": _pct(xs, .5), "p75": _pct(xs, .75),
                      "mean": round(sum(xs) / len(xs), 2)}
        winner[k] = round(_wmean([d["f"][k] for d in above], [d["gp"] for d in above]), 2) if above else None
        r, b = _wcorr_slope(xs, [d["wr"] for d in v], w)
        effects[k] = {"r": None if r is None else round(r, 3), "slope": None if b is None else round(b, 4)}
    return wr, profile, winner, effects


def _card_rows(v, wr_all):
    """Per-card with/without comparison inside one archetype group."""
    n = len(v)
    tot_g = sum(d["gp"] for d in v)
    tot_w = sum(d["wr"] * d["gp"] for d in v)
    agg = defaultdict(lambda: [0, 0.0, 0, Counter()])  # games, wins, decks, qty
    for d in v:
        for c, q in d["cards"].items():
            a = agg[c]
            a[0] += d["gp"]; a[1] += d["wr"] * d["gp"]; a[2] += 1; a[3][min(q, 3)] += 1
    rows = []
    for c, (g1, w1, k, qd) in agg.items():
        g0 = tot_g - g1
        wr1 = w1 / g1
        wr0 = (tot_w - w1) / g0 if g0 else None
        raw = (wr1 - wr0) if wr0 is not None else None
        nmin = min(g1, g0)
        lift = raw * nmin / (nmin + SHRINK_GAMES) if raw is not None else None
        rows.append(dict(card=c, n=k, rate=k / n, qty=sum(q * m for q, m in qd.items()) / k,
                         qd={str(q): m for q, m in sorted(qd.items())},
                         wr1=wr1, wr0=wr0, raw=raw, lift=lift, g=nmin))
    return rows


def build(meta_id=None):
    meta = resolve_meta(meta_id)
    mid = meta["id"]
    ref = load_card_ref()
    decks = load_decks(meta, ref)
    log.info("meta %s: %d decks", mid, len(decks))

    groups = defaultdict(list)
    for d in decks:
        groups[(d["leader"], d["base"])].append(d)
        groups[(d["leader"], "*")].append(d)

    # Within-archetype residuals (leader+base level) for pooled analyses
    arch_wr = {}
    for (l, b), v in groups.items():
        if b != "*":
            arch_wr[(l, b)] = _wmean([d["wr"] for d in v], [d["gp"] for d in v])

    arch_rows, card_rows = [], []
    for (l, b), v in groups.items():
        wr, profile, winner, effects = _group_stats(v)
        arch_rows.append((mid, l, b, v[0]["f"]["deploy_cost"], len(v), sum(d["gp"] for d in v),
                          round(wr, 4), sum(d["top8"] for d in v), json.dumps(profile),
                          json.dumps(winner), json.dumps(effects)))
        if len(v) >= MIN_ARCH_DECKS:
            for r in _card_rows(v, wr):
                card_rows.append((mid, l, b, r["card"], r["n"], round(r["rate"], 4), round(r["qty"], 2),
                                  json.dumps(r["qd"]), round(r["wr1"], 4),
                                  None if r["wr0"] is None else round(r["wr0"], 4),
                                  None if r["lift"] is None else round(r["lift"], 4),
                                  None if r["raw"] is None else round(r["raw"], 4)))

    # Global card lift: pool leader+base comparisons where the card is a real
    # choice (10–90% play rate), weighted by the smaller side's games.
    pooled = defaultdict(lambda: [0.0, 0.0, 0, 0, set()])
    for (l, b), v in groups.items():
        if b == "*" or len(v) < MIN_ARCH_DECKS:
            continue
        for r in _card_rows(v, arch_wr[(l, b)]):
            if r["raw"] is None or not (0.1 <= r["rate"] <= 0.9):
                continue
            p = pooled[r["card"]]
            p[0] += r["raw"] * r["g"]; p[1] += r["g"]; p[2] += r["n"]; p[3] += 1; p[4].add(l)
    global_rows = [
        (mid, c, round(p[0] / (p[1] + 3 * SHRINK_GAMES), 4), p[2], p[3], len(p[4]))
        for c, p in pooled.items() if p[2] >= 10
    ]

    # Structural feature effects, demeaned within leader+base
    scopes = {"all": lambda c: True, "deploy_le5": lambda c: c <= 5, "deploy_ge6": lambda c: c >= 6}
    feat_rows = []
    for scope, cond in scopes.items():
        xs = defaultdict(list); ys = []; ws = []
        for (l, b), v in groups.items():
            if b == "*" or len(v) < MIN_ARCH_DECKS or not cond(v[0]["f"]["deploy_cost"]):
                continue
            w = [d["gp"] for d in v]
            ym = arch_wr[(l, b)]
            ys += [d["wr"] - ym for d in v]; ws += w
            for k in FEATURES:
                m = _wmean([d["f"][k] for d in v], w)
                xs[k] += [d["f"][k] - m for d in v]
        for k in FEATURES:
            r, s = _wcorr_slope(xs[k], ys, ws) if ys else (None, None)
            feat_rows.append((mid, scope, k, None if r is None else round(r, 4),
                              None if s is None else round(s, 5),
                              round(1 / math.sqrt(len(ys)), 4) if ys else None, len(ys)))

    deck_rows = [(d["sid"], mid, d["leader"], d["base"], round(d["wr"], 4), d["gp"], d["top8"],
                  json.dumps({k: v for k, v in d["f"].items() if k != "unknown_cards"}),
                  json.dumps(d["cards"])) for d in decks]

    with db.DB() as conn, conn.cursor() as cur:
        cur.execute(SCHEMA)
        for t in ("deck_features", "deck_insight_archetype", "deck_insight_card",
                  "deck_insight_card_global", "deck_insight_feature"):
            cur.execute(f"DELETE FROM {t} WHERE meta_id = %s", (mid,))
        cur.executemany("INSERT INTO deck_features VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                        "ON CONFLICT (standing_id) DO UPDATE SET meta_id=EXCLUDED.meta_id, "
                        "win_rate=EXCLUDED.win_rate, games=EXCLUDED.games, top8=EXCLUDED.top8, "
                        "features=EXCLUDED.features, cards=EXCLUDED.cards", deck_rows)
        cur.executemany("INSERT INTO deck_insight_archetype (meta_id, leader, base, deploy_cost, n_decks, "
                        "games, win_rate, top8, profile, winner_profile, feature_effects) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", arch_rows)
        cur.executemany("INSERT INTO deck_insight_card VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", card_rows)
        cur.executemany("INSERT INTO deck_insight_card_global VALUES (%s,%s,%s,%s,%s,%s)", global_rows)
        cur.executemany("INSERT INTO deck_insight_feature VALUES (%s,%s,%s,%s,%s,%s,%s)", feat_rows)

    log.info("stored %d decks, %d archetype rows, %d card rows, %d global cards",
             len(deck_rows), len(arch_rows), len(card_rows), len(global_rows))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--meta", help="meta id (default: current premiere)")
    build(ap.parse_args().meta)

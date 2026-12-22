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
import re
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


# Leaders the site splits into mono-aspect build variants ("<leader> Vigilance",
# "<leader> Heroic", "<leader> Cunning", ...). Lando Full Sabacc names an aspect
# and gains a credit when the discarded top card matches, so his decks are built
# almost entirely in the aspect he calls. Single source of truth for the rule:
# scraper/melee.py tags standings.leader with variant_for_copies().
VARIANT_LEADERS = {"Lando Calrissian, Full Sabacc"}
VARIANT_LABELS = {"Vigilance": "Vigilance", "Heroism": "Heroic", "Cunning": "Cunning",
                  "Command": "Command", "Aggression": "Aggression", "Villainy": "Villainous"}
VARIANT_SUFFIXES = tuple(" " + v for v in VARIANT_LABELS.values())
# Variants whose world cards are splashed, not a build: they get no world, so every
# world base of an aspect joins its plain bucket (Heroic Lando on Vigilance Naboo /
# Tatooine / Endor = "Vigilance"); rare bases, Splash and Force keep their own groups.
VARIANT_NO_WORLD = {"Heroic"}
VARIANT_MAX_MISSES = 8    # main-deck copies outside the called aspect (neutral cards miss too)
VARIANT_MIN_CARDS = 30    # don't classify partial decklists


def variant_for_copies(copies) -> str | None:
    """copies: iterable of (quantity, aspects) for main-deck cards (leader/base
    and unrecognised cards excluded). Returns the variant label for the aspect
    the most copies share, if at most VARIANT_MAX_MISSES copies lack it; ties
    with Heroism go to the other aspect (Heroism is on Lando himself)."""
    total, per = 0, Counter()
    for q, aspects in copies:
        total += q
        for a in set(aspects or ()):
            if a in VARIANT_LABELS:
                per[a] += q
    if total < VARIANT_MIN_CARDS or not per:
        return None
    best = max(per, key=lambda a: (per[a], a != "Heroism"))
    return VARIANT_LABELS[best] if total - per[best] <= VARIANT_MAX_MISSES else None


def leader_card(leader: str, leaders: dict):
    """Leader card for a standings leader label, ignoring a build-variant suffix."""
    if leader in leaders:
        return leaders[leader]
    for suf in VARIANT_SUFFIXES:
        if leader.endswith(suf) and leader[: -len(suf)] in leaders:
            return leaders[leader[: -len(suf)]]
    return None


def deck_variant_leader(main: dict, leader: str, ref) -> str:
    """Apply the variant rule to a submitted deck: returns the archetype leader label."""
    if leader not in VARIANT_LEADERS:
        return leader
    cards = ref[0]
    v = variant_for_copies((q, cards[n]["aspects"]) for n, q in main.items() if n in cards)
    return f"{leader} {v}" if v else leader


def deck_features(main: dict, leader: str, base: str, ref=None) -> dict | None:
    """
    Structural features of a main deck. `main` maps card name
    ("Name | Subtitle" for units) -> quantity. Leader/base rows are ignored.
    Returns None if the leader is unknown.
    """
    cards, leaders, bases = ref or load_card_ref()
    lc = leader_card(leader, leaders)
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
    base         text NOT NULL,            -- '*' = all bases, '@Aspect' = bases of that aspect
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

def base_group_key(base, ref):
    """Pooled-base key: '@Vigilance', '@Neutral', ... (bases of one aspect play alike)."""
    asp = (ref[2].get(base) or {}).get("aspects") or []
    return "@" + (asp[0] if asp else "Neutral")


def _pooled(b):
    return b == "*" or b.startswith("@")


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
        groups[(d["leader"], base_group_key(d["base"], ref))].append(d)
        groups[(d["leader"], "*")].append(d)

    # Within-archetype residuals (leader+base level) for pooled analyses
    arch_wr = {}
    for (l, b), v in groups.items():
        if not _pooled(b):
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
        if _pooled(b) or len(v) < MIN_ARCH_DECKS:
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
            if _pooled(b) or len(v) < MIN_ARCH_DECKS or not cond(v[0]["f"]["deploy_cost"]):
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


# ── Decklist parsing (pasted text) ───────────────────────────────────────────

_ref_cache = {"t": 0, "ref": None, "names": None}


def cached_ref():
    """Card reference + a normalized-name index, cached for an hour."""
    import time
    if _ref_cache["ref"] is None or time.time() - _ref_cache["t"] > 3600:
        ref = load_card_ref()
        _ref_cache.update(t=time.time(), ref=ref, names=_build_name_index(ref))
    return _ref_cache["ref"], _ref_cache["names"]


def _norm(s):
    s = s.lower().replace("’", "'").replace("‘", "'")
    s = re.sub(r"\s*\|\s*", "|", s)
    return re.sub(r"\s+", " ", s).strip()


def _build_name_index(ref):
    """normalized text -> list of (kind, canonical key) where kind is card/leader/base."""
    cards, leaders, bases = ref
    idx = defaultdict(list)
    bare = defaultdict(set)

    def add(kind, canon, name, sub):
        keys = [name]
        if sub:
            keys = [f"{name}|{sub}", f"{name}, {sub}", f"{name} - {sub}"]
            bare[(kind, _norm(name))].add(canon)
        for k in keys:
            if (kind, canon) not in idx[_norm(k)]:
                idx[_norm(k)].append((kind, canon))

    for k, c in cards.items():
        add("card", k, c["name"], c["subtitle"])
    for k, c in leaders.items():
        add("leader", k, c["name"], c["subtitle"])
    for k, c in bases.items():
        add("base", k, c["name"], c["subtitle"])
    # Bare name (no subtitle) resolves only when it is unambiguous
    for (kind, n), canons in bare.items():
        if len(canons) == 1 and not idx.get(n):
            idx[n].append((kind, next(iter(canons))))
    return idx


_SECTION_RE = re.compile(r"^(leaders?|bases?|main ?deck|main|deck|side ?board|sideboard)\s*:?\s*(\(\d+\))?$", re.I)
_LINE_RE = re.compile(r"^(?:(\d+)\s*x?\s*[|:\-]?\s+)?(.+?)\s*$", re.I)


def parse_text_deck(text):
    """
    Parse a pasted decklist: one card per line, "3 Name | Subtitle",
    "3x Name", "3 | Name | Subtitle", optional Leader/Base/Main/Sideboard headers.
    Returns dict(leader, base, main, side, unknown).
    """
    _, idx = cached_ref()
    section = None
    leader = base = None
    main, side, unknown = Counter(), Counter(), []
    for raw in text.splitlines():
        line = raw.strip().lstrip("-•*").strip()
        if not line or line.startswith("//") or line.startswith("#"):
            continue
        m = _SECTION_RE.match(line)
        if m:
            w = m.group(1).lower().replace(" ", "")
            section = "leader" if w.startswith("leader") else "base" if w.startswith("base") \
                else "side" if w.startswith("side") else "main"
            continue
        m = _LINE_RE.match(line)
        qty = int(m.group(1)) if m.group(1) else 1
        hits = idx.get(_norm(m.group(2)))
        if not hits:
            unknown.append(m.group(2))
            continue
        pref = {"leader": "leader", "base": "base"}.get(section, "card")
        kind, canon = next((h for h in hits if h[0] == pref), hits[0])
        if kind == "leader":
            leader = leader or canon
        elif kind == "base":
            base = base or canon
        elif section == "side":
            side[canon] += qty
        else:
            main[canon] += qty
    return dict(leader=leader, base=base, main=dict(main), side=dict(side), unknown=unknown)


# ── Decklist links / JSON (swudb.com, swuforge.com) ──────────────────────────

_id_cache = {"t": 0, "idx": None}


def _id_index():
    """(SET, number) -> (kind, canonical key). Number = last 3 digits of collector_number."""
    import time
    if _id_cache["idx"] is None or time.time() - _id_cache["t"] > 3600:
        idx = {}
        for c in db.fetchall("SELECT set_code, collector_number, name, subtitle, type FROM cards "
                             "WHERE collector_number ~ '[0-9]{3}$'"):
            num = int(c["collector_number"][-3:])
            if c["type"] == "Leader":
                v = ("leader", f"{c['name']}, {c['subtitle'] or ''}")
            elif c["type"] == "Base":
                v = ("base", c["name"])
            else:
                v = ("card", _card_key(c["name"], c["subtitle"]))
            idx.setdefault((c["set_code"].upper(), num), v)
        _id_cache.update(t=time.time(), idx=idx)
    return _id_cache["idx"]


def fetch_deck_json(url):
    """Fetch swudb-format deck JSON from a swudb.com or swuforge.com deck link."""
    import httpx
    m = re.search(r"swudb\.com/deck/(?:view/)?([A-Za-z0-9_-]+)", url)
    if m:
        api = f"https://swudb.com/api/getDeckJson/{m.group(1)}"
    else:
        m = re.search(r"swuforge\.com/decks?/([A-Za-z0-9_-]+)", url)
        if not m:
            raise ValueError("Link must be a swudb.com/deck/… or swuforge.com/decks/… URL")
        api = f"https://swuforge.com/api/decks/{m.group(1)}/json"
    r = httpx.get(api, timeout=10, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"})
    if r.status_code != 200:
        raise LookupError(f"Could not fetch deck ({r.status_code}) — is it public?")
    return r.json()


def parse_json_deck(d):
    """Parse swudb-format JSON ({leader:{id}, base:{id}, deck:[{id,count}], sideboard:[...]})."""
    idx = _id_index()
    unknown = []

    def look(e):
        cid = (e or {}).get("id") or ""
        m = re.match(r"^([A-Za-z0-9]+)_0*(\d+)$", cid)
        hit = idx.get((m.group(1).upper(), int(m.group(2)))) if m else None
        if not hit and cid:
            unknown.append(cid)
        return hit

    def entries(key):
        out = Counter()
        for e in d.get(key) or []:
            hit = look(e)
            if hit:
                out[hit[1]] += int(e.get("count") or 1)
        return dict(out)

    leader = look(d.get("leader"))
    base = look(d.get("base"))
    return dict(leader=leader[1] if leader else None, base=base[1] if base else None,
                main=entries("deck"), side=entries("sideboard"), unknown=unknown,
                name=(d.get("metadata") or {}).get("name"))


def parse_any(text):
    """Link, JSON, or plain-text decklist -> parsed deck dict."""
    t = (text or "").strip()
    if not t:
        raise ValueError("Paste a deck link, JSON, or a card list")
    if t.startswith("{"):
        return parse_json_deck(json.loads(t))
    if re.match(r"^https?://", t) or re.match(r"^(www\.)?(swudb|swuforge)\.com/", t):
        return parse_json_deck(fetch_deck_json(t))
    return parse_text_deck(t)


# ── Suggestions ──────────────────────────────────────────────────────────────

FEATURE_LABELS = {
    "size": "Main deck size", "units": "Units", "events": "Events", "upgrades": "Upgrades",
    "ground": "Ground units", "space": "Space units", "avg_cost": "Average cost",
    "off_aspect": "Off-aspect cards", "c0_1": "0–1 cost", "c2": "2 cost", "c3": "3 cost",
    "c4": "4 cost", "c5": "5 cost", "c6p": "6+ cost",
}
LOW_SAMPLE = 10   # fewer decks than this on either side = treat lift as a hint


def _f(x):
    return None if x is None else float(x)


def insight_meta(meta_id=None):
    """meta_id if it has insights, else the most recently computed meta."""
    if meta_id and db.fetchone("SELECT 1 FROM deck_insight_archetype WHERE meta_id = %s LIMIT 1", (meta_id,)):
        return meta_id
    r = db.fetchone("SELECT meta_id FROM deck_insight_archetype GROUP BY meta_id "
                    "ORDER BY max(computed_at) DESC LIMIT 1")
    return r["meta_id"] if r else None


def _sideboard_stats(mid, leader, arch_base, ref):
    """Sideboard usage in one archetype (same leader/base scope as the card stats):
    {card: {"n": lists that sideboard it, "qty": Counter of copies}}, n_lists."""
    meta = db.fetchone("SELECT * FROM metas WHERE id = %s", (mid,))
    if not meta:
        return {}, 0
    if arch_base == "*":
        bases = None
    elif arch_base.startswith("@"):
        bases = [b for b in ref[2] if base_group_key(b, ref) == arch_base]
    else:
        bases = [arch_base]
    rows = db.fetchall(
        """SELECT d.standing_id, d.card_name, d.quantity
             FROM decklist_cards d
             JOIN standings s ON s.id = d.standing_id
             JOIN events e    ON e.id = s.event_id
            WHERE d.is_sideboard AND s.has_decklist AND s.leader = %s
              AND (%s::text[] IS NULL OR s.base = ANY(%s::text[]))
              AND e.set_code = %s AND e.date >= %s
              AND (%s::date IS NULL OR e.date < %s::date)""",
        (leader, bases, bases, meta["set_code"], meta["start_date"], meta["end_date"], meta["end_date"]),
    )
    out, lists = {}, set()
    for r in rows:
        lists.add(r["standing_id"])
        c = out.setdefault(r["card_name"], {"n": 0, "qty": Counter()})
        c["n"] += 1
        c["qty"][min(r["quantity"] or 1, 3)] += 1
    return out, len(lists)


def suggest(main: dict, leader: str, base: str, meta_id=None, side: dict | None = None) -> dict:
    ref, _ = cached_ref()
    cards, leaders, bases = ref
    mid = insight_meta(meta_id)
    leader = deck_variant_leader(main, leader, ref)
    feats = deck_features(main, leader, base, ref)
    if feats is None:
        raise ValueError(f"unknown leader: {leader}")
    lc = leader_card(leader, leaders)
    have = Counter(lc["aspects"] or []) + Counter((bases.get(base) or {}).get("aspects") or [])

    def off_aspect(c):
        return any(v > have[a] for a, v in Counter(c.get("aspects") or []).items())

    # Pick the most specific archetype with enough decks
    arch, level = None, "none"
    for b, lvl in ((base, "leader+base"), (base_group_key(base, ref), "leader+base aspect"), ("*", "leader")):
        a = db.fetchone("SELECT * FROM deck_insight_archetype WHERE meta_id=%s AND leader=%s AND base=%s",
                        (mid, leader, b))
        if a and a["n_decks"] >= MIN_ARCH_DECKS:
            arch, level = a, lvl
            break

    deploy = feats["deploy_cost"]
    scope = "deploy_le5" if deploy <= 5 else "deploy_ge6"
    effects = {r["feature"]: r for r in db.fetchall(
        "SELECT * FROM deck_insight_feature WHERE meta_id=%s AND scope=%s", (mid, scope))}

    structure, notes = [], []
    for k in FEATURES:
        e = effects.get(k) or {}
        r, se, slope = _f(e.get("r")), _f(e.get("se_r")), _f(e.get("slope"))
        matters = r is not None and se and abs(r) >= 1.5 * se
        row = dict(feature=k, label=FEATURE_LABELS[k], yours=feats[k], matters=bool(matters),
                   slope=slope, p25=None, p50=None, p75=None, winners=None, status="ok")
        if arch:
            p = arch["profile"][k]
            row.update(p25=p["p25"], p50=p["p50"], p75=p["p75"], winners=arch["winner_profile"].get(k))
            if feats[k] < p["p25"]:
                row["status"] = "low"
            elif feats[k] > p["p75"]:
                row["status"] = "high"
        structure.append(row)
        if matters and slope and row["status"] != "ok":
            helps = (row["status"] == "low") == (slope > 0)
            if helps:
                per = abs(slope) * 100
                unit = "pp per +1.0 avg cost" if k == "avg_cost" else "pp per card"
                direction = ("higher" if slope > 0 else "lower") if k == "avg_cost" \
                    else ("more" if slope > 0 else "fewer")
                notes.append(f"{FEATURE_LABELS[k]}: {feats[k]} is {row['status']} for this archetype "
                             f"(typical {row['p25']}–{row['p75']}). Across deploy-cost-"
                             f"{'≤5' if deploy <= 5 else '6+'} leaders, {direction} is better "
                             f"(about {per:.1f}{unit}).")

    # Off-aspect cards are judged like any other card (play rate + win-rate lift
    # in the archetype): some archetypes run them on purpose. No warning.
    off = [n for n in main if n in cards and off_aspect(cards[n])]
    if feats["size"] < 50:
        notes.append(f"Main deck is {feats['size']} cards; Premier requires at least 50.")

    stats = {}
    if arch:
        stats = {r["card_name"]: r for r in db.fetchall(
            "SELECT * FROM deck_insight_card WHERE meta_id=%s AND leader=%s AND base=%s",
            (mid, leader, arch["base"]))}
    n_arch = arch["n_decks"] if arch else 0

    def typical_qty(s):
        qd = s["qty_dist"] or {}
        return int(max(qd.items(), key=lambda kv: kv[1])[0]) if qd else None

    def lift_low_sample(s):
        return s["n_with"] < LOW_SAMPLE or n_arch - s["n_with"] < LOW_SAMPLE

    deck_rows, cuts = [], []
    for name, q in sorted(main.items(), key=lambda kv: ((cards.get(kv[0]) or {}).get("cost") or 0, kv[0])):
        c = cards.get(name) or {}
        s = stats.get(name)
        row = dict(name=name, qty=q, type=c.get("type"), cost=c.get("cost"), off_aspect=name in off,
                   play_rate=_f(s["play_rate"]) if s else 0.0, typical_qty=typical_qty(s) if s else None,
                   lift=_f(s["lift"]) if s else None, n_with=s["n_with"] if s else 0,
                   low_sample=lift_low_sample(s) if s else True, flags=[])
        if arch:
            if not s or row["play_rate"] < 0.05:
                row["flags"].append("unusual")
            if s and row["play_rate"] >= 0.5 and row["typical_qty"] and row["typical_qty"] != min(q, 3):
                row["flags"].append(f"most run {row['typical_qty']}")
            if s and row["lift"] is not None and row["lift"] <= -0.03 and s["n_with"] >= 5:
                row["flags"].append("underperforms")
                cuts.append(dict(name=name, qty=q, play_rate=row["play_rate"], lift=row["lift"],
                                 n_with=row["n_with"], low_sample=row["low_sample"],
                                 reason=f"{row['lift']*100:+.1f}pp win rate in decks that run it"))
        deck_rows.append(row)
    cuts.sort(key=lambda r: r["lift"])

    adds = []
    for name, s in stats.items():
        if name in main or name not in cards:
            continue
        pr, lift = _f(s["play_rate"]), _f(s["lift"])
        base_row = dict(name=name, type=cards[name]["type"], cost=cards[name]["cost"], play_rate=pr,
                        typical_qty=typical_qty(s), lift=lift, n_with=s["n_with"],
                        low_sample=lift_low_sample(s))
        if pr >= 0.6 and (lift is None or lift > -0.02):
            adds.append({**base_row, "kind": "staple", "reason": f"in {pr*100:.0f}% of lists"})
        elif pr >= 0.15 and lift is not None and lift >= 0.03 and s["n_with"] >= 5:
            adds.append({**base_row, "kind": "edge", "reason": f"{lift*100:+.1f}pp win rate in decks that run it"})
    adds.sort(key=lambda r: (r["kind"] != "staple", -(r["play_rate"] if r["kind"] == "staple" else r["lift"])))

    seen = set(main) | {a["name"] for a in adds}
    global_adds = []
    for r in db.fetchall("SELECT * FROM deck_insight_card_global WHERE meta_id=%s AND lift >= 0.03 "
                         "AND n_leaders >= 3 ORDER BY lift DESC", (mid,)):
        c = cards.get(r["card_name"])
        if not c or r["card_name"] in seen or off_aspect(c):
            continue
        global_adds.append(dict(name=r["card_name"], type=c["type"], cost=c["cost"], lift=_f(r["lift"]),
                                n_decks=r["n_decks"], n_leaders=r["n_leaders"]))
        if len(global_adds) >= 6:
            break

    if not arch:
        notes.insert(0, "Not enough decks with this leader in the meta to compare card choices; "
                        "showing structure and cross-archetype cards only.")

    # Sideboard: your sideboard vs. what this archetype sideboards
    side = side or {}
    sb_stats, sb_lists = _sideboard_stats(mid, leader, arch["base"], ref) if arch else ({}, 0)

    def sb_row(name, q=None):
        c, st = cards.get(name) or {}, sb_stats.get(name)
        return dict(name=name, qty=q, type=c.get("type"), cost=c.get("cost"),
                    sb_rate=round(st["n"] / sb_lists, 4) if st and sb_lists else 0.0,
                    typical_qty=st["qty"].most_common(1)[0][0] if st else None,
                    main_rate=_f(stats[name]["play_rate"]) if name in stats else 0.0,
                    in_your_main=name in main)
    sb_yours = sorted((sb_row(n, q) for n, q in side.items()),
                      key=lambda r: ((r["cost"] or 0), r["name"]))
    sb_common = sorted((sb_row(n) for n, st in sb_stats.items()
                        if n not in side and n in cards and sb_lists and st["n"] / sb_lists >= 0.15),
                       key=lambda r: -r["sb_rate"])[:12]
    sideboard = dict(n_lists=sb_lists, size=sum(side.values()), yours=sb_yours, common=sb_common)

    return dict(
        meta_id=mid, leader=leader, base=base, base_group=base_group_key(base, ref), deploy_cost=deploy,
        sample=dict(level=level, n_decks=n_arch,
                    win_rate=_f(arch["win_rate"]) if arch else None,
                    top8=arch["top8"] if arch else None),
        features={k: v for k, v in feats.items() if k != "unknown_cards"},
        unknown_cards=feats["unknown_cards"],
        structure=structure, notes=notes, deck=deck_rows,
        adds=adds[:12], cuts=cuts[:10], global_adds=global_adds, sideboard=sideboard,
    )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--meta", help="meta id (default: current premiere)")
    build(ap.parse_args().meta)

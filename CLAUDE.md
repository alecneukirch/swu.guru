# swu.guru — Claude Instructions

Star Wars Unlimited competitive stats and tools site. Single-server, self-hosted.

---

## Workflow (do this automatically after every change)

1. `git add <files> && git commit -m "..." && git push`
2. `docker compose up -d --build app`

Both steps every time — don't wait to be asked. `frontend/index.html` and `api/main.py` are baked into the Docker image, so edits don't take effect until rebuilt.

---

## Architecture

| Layer | File(s) | Notes |
|---|---|---|
| Frontend | `frontend/index.html` | Single-file SPA — all HTML, CSS, and JS in one file. No build step, no framework. |
| API | `api/main.py` | FastAPI. Also serves `index.html` as a catch-all. ~5800 lines. |
| DB helper | `db.py` | Use `db.fetchall(sql)`, `db.fetchone(sql)`, `db.execute(sql)` — no raw psycopg2. |
| Scrapers | `scraper/` | Run as cron jobs inside the `swuguru-scheduler` container. |
| Cron schedule | `cron/crontab` | Baked into the scheduler image — rebuild with `docker compose up -d --build scheduler` after edits. |
| Infra | `docker-compose.yml` | App (`swuguru`), scheduler (`swuguru-scheduler`), Traefik, Prometheus, Grafana, Falco. |

Postgres runs **externally** — connection via `.env` (`DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASS`).
Live database is `swu_guru` (since 2026-12-20; tournament data re-scraped from IC27 on). Every object in it is owned by the app user `swu_user`, so schema migrations run as the app user. The previous database `swu_cards` is kept untouched as a fallback (switch back = change `DB_NAME`). `swu_tracker` on the same server belongs to something else — leave it alone.

---

## Key files

- `api/main.py` — all API endpoints, organized into named sections with `# ===` banners
- `frontend/index.html` — SPA with JS section starting around line 3900 (`// ── Config`)
- `scraper/melee.py` — event list from the hub page's embedded JSON (premier, current set, HUB_LEVELS), then melee.gg standings/matches/decklists. Events get `complete` once every round is done and lists are stored; complete events are never re-fetched (`hub_url`, `rounds_done` on `events`)
- `scraper/swuapi.py` — syncs card/set/meta reference data from api.swuapi.com
- `scraper/hri.py` — syncs HRI (Holocron Rating Index) player ratings from hri.gg
- `scraper/validate.py` — Monday 2am job: re-scrapes stale events, fixes placements, flags drift
- `migrate_swustats.sql` — schema migrations

---

## Pages (frontend)

Navigation pages (shown in nav bar): **Leaders** (`home`), **Meta** (`meta`; old `#picks` links redirect), **Deck Check** (`deckcheck`), **Cards** (`cards`), **Find PQs** (`pqfinder`). The Matrix, Events (+ event detail) and Players pages were removed from the frontend (2026-12-22); their API endpoints remain.

The player merge review modal (admin) opens at `#merges`.

Detail pages (opened programmatically): `leader`

Hidden/admin pages (not in nav): `decklists`, `leagueLAW`, `leagueHMW`, `confirm`, `correct`, `karabast`

---

## API sections (`api/main.py`)

| Section | Key endpoints |
|---|---|
| Summary | `/api/summary` — home page stats bar |
| Leaders | `/api/leaders`, `/api/leaders/by-base` — grid + tier view |
| Leader detail | `/api/leader/{leader}/stats`, `/cards`, `/matchups`, `/weaknesses`, `/mirror-breakers`, `/elo-breakdown`, `/base-groups` |
| Card detail | `/api/card/{name}/by-leader`, `/copy-matrix` |
| Cards | `/api/cards`, `/api/cards/stats` — global cards page |
| Top decklists | `/api/top-decklists` — best decklisted finishes for a leader (+ base group) and/or a card; leader page Decklists tab + card modal Advanced Stats; rows open the right-half viewer fed by `/api/standing/{id}/decklist` |
| Events | `/api/events`, `/api/events/recent-top8`, `/api/events/{id}/leader-stats` (no frontend page) |
| Meta | `/api/meta-call` — field EV (expected win rate vs field, weighted by opponent meta share); `gauntlet` = top `gauntlet_n` (12) decks by field meta share, each with its best decklists by finish percentile (field window, then whole meta) and swudb `deck_json` |
| Matrix | `/api/matrix` — full head-to-head matchup matrix (no frontend page) |
| Matchups | `/api/leader/{leader}/matchups`, `/api/leader/{leader}/matchup-cards` |
| Players | `/api/players`, `/api/players/{id}` (no frontend page) |
| Generate Deck | `/api/leader/{leader}/generate-deck` — builds a decklist from top-cut reference decklists |
| Sealed League | `/api/sealed-league/*` — local sealed league tracker |
| HMW League | `/api/hmw-league/*` — Homeworlds weekly league tracker |
| PQ Finder | `/api/pq-finder` — merges SWU calendar HTML + official event-search API |
| Admin | `/api/admin/player-merges/*` |

---

## Data sources

- **melee.gg** — tournament standings, match results, decklists (scraped)
- **swu-competitivehub.com** — hub of Premier events (used as event list source)
- **admin.starwarsunlimited.com/api/event-search** — official PQ/event list (preferred source)
- **api.swuapi.com** — card data, set info, meta/ban records
- **hri.gg/api** — player HRI ratings

---

## Database tables (key ones)

`events`, `standings`, `matches`, `decklist_cards`, `cards`, `sets`, `metas`, `archetypes`, `player_identities`, `player_id_map`, `player_aliases`, `hri_snapshot`, `hri_history`, `swustats_card_stats`, `swustats_matchup_stats`, `sealed_league_*`, `hmw_league_*`

---

## Key statistical concepts

- **Conversion** — a leader's T8 rate divided by the meta-average T8 rate. `1.0` = average, `>1.0` = overperforming. Used for tier assignment.
- **Tier thresholds** — conversion below `TIER_F_FLOOR` (0.8) is F; S/A/B/C/D split the values at or above it into equal percentile buckets.
- **Stat scope + time decay** — every stat endpoint uses `stat_scope()` (meta/day window + PQ+ tier filter, always; optional `min_players` event-size filter) and its decay weight `sc.w`: a step decay by event week (`_DECAY_STEPS`, `_event_weight()`): the last two Mon–Sun weeks that had events ×1.0 — plus the weekend in progress, which doesn't push the others down until Monday — then ×0.75, ×0.5, ×0.25, older ×~0 (`_DECAY_OLD` = 1e-6, not 0, to avoid divide-by-zero). Weeks without events are skipped, so holiday/off weeks don't age the data. Anchored at min(today, meta end − 1 day). Applies inside meta windows too. Convention: displayed counts (decks, matches, T8s) stay raw ints and min-count thresholds use raw counts; rates/shares (meta share, T8 rate, conversion, win rate, inclusion, avg copies, lift) are decay-weighted. `decay=false` gives unweighted rates.
- **Event-size filter** — the Leaders grid, leader page (all tabs, Generate Deck), card modal, and Cards page all send `min_players` via `playersParam()`: 32 by default (33+ player events), 16 when "17–32 player events" is on. The Meta page always uses 32. Leader-page tier/conversion come from `scoreHomeTiers()` so they match the grid.
- **Base groups** — world-aware (`_BG`/`_BK`): a world base counts as e.g. "Aggression Kashyyyk" only when the deck plays that world's cards, else the plain aspect bucket. Leader-page endpoints filter with `_base_group_filter(bases, base_label)`; the frontend's `baseParams()` sends both. Card conversion baselines count only decks with decklists. Variant leaders (Lando Full Sabacc names an aspect and gains a credit when the discarded top card matches, so lists are near mono-aspect) are tagged at scrape time as "<leader> Vigilance/Heroic/Cunning/…": the aspect most main-deck copies share, with ≤ 8 misses (neutral cards miss); rule in `deck_insights.variant_for_copies()`, only a few mixed lists stay bare. They group by base like any leader, but their `world` comes from world indicator cards in the main deck **or sideboard** with no base fallback (`_variant_world()` in melee.py), so e.g. Vigilance Lando with Sando Aqua Monster sided is "Vigilance Naboo" and without it is plain "Vigilance". Variants in `VARIANT_NO_WORLD` (Heroic) get no world at all, so all their world bases share the plain aspect bucket (Heroic Lando = one "Vigilance" group; Colossus, Splash, Force and other rare bases stay separate). Re-tag with `python -m scraper.melee --backfill-variants`.
- **Field EV** — Meta page metric: expected win rate against the current field, weighted by each opponent's meta share. Each matchup is shrunk toward 50% ((wins + k/2)/(matches + k), k = `prior_matches`, default 10) and unfaced opponents count as 50%, so EV covers the whole field and small samples can't top the list. `> 0.5` = positive EV. Win rates are decay-weighted over the meta; the field (ranked decks + meta share) is the last 4 completed weekends (Fri–Sun) with events at ×1.0, ×0.75, ×0.5, ×0.25 (weight 1 − i/weekends); on Fri–Sun the weekend in progress is added at ×1.0 and the older ones step down on Monday (`field=weekend`, `weekends=4` defaults; `field=decay` = old behaviour).
- **Matchups tab** — `/matchups` drops true mirrors (same leader + same base group, as the matrix does) and returns `adj_win_rate` (shrunk toward 50%, k = `_MU_PRIOR` = 10 decay-weighted matches, like Field EV) used for colours and Best/Worst sorting. `/matchup-cards` compares win rate **with vs. without** each main-deck card among decklisted games (`lift`), with `adj_lift` shrinking both sides toward the matchup baseline; the UI shows every card with |lift| ≥ 5pp, well-sampled (10+ games each way) first, small samples faded with "?".
- **Generate Deck** — builds from the top reference lists (deck score = MWR + placement, × decay). Card score = inclusion × usual copies; for flex cards (< 50% of lists, `_CORE_RATE`) it's multiplied by a win-rate lift factor (1 + 5 × lift, clamped 0.5–1.5). Lift = match win rate of the leader's whole scoped pool with vs. without the card, shrunk by 20 games on the smaller side (same method as Deck Check / `deck_insights`, computed live so it honours base group, world, `min_players` and decay). Core cards fill first and are never displaced. Sideboard = median reference sideboard size (10), same scoring, filled in tiers: core → seen in 2+ lists → seen in 1 list → main-deck cards the generated main cut, so low-population leaders still get a full sideboard.
- **Pro picks (⭐)** — leader Cards tab: a card is flagged when 1650+ HRI pilots run it ≥ 10pp more often than rated pilots below 1650 (decay-weighted rates), the gap is significant (one-sided two-proportion z ≥ 1.645 on raw deck counts) and 5+ 1650+ lists run it. Constants `_PRO_*` in main.py; computed in `/api/leader/{leader}/cards` (`pro_rate`, `rest_rate`, `pro_pick`).
- **Event tiers** — PQ, Regional, Major etc. Most stat endpoints default to PQ+ events only.

---

## Caching

In-process dict caches on most hot endpoints (5-min TTL = `_LEADERS_TTL = 300`). Cache keys are param tuples. PQ Finder has 4-hour cache. Leader images are warmed at startup.

---

## Scraper cron schedule (Central time — every container runs TZ=America/Chicago, like Postgres)

| When | Job |
|---|---|
| Fri noon – Mon noon, hourly | `scraper.melee --cards` (tournament weekend window) |
| Mon 2:17am | `scraper.validate` (fix placements, fill decklists, flag drift) |
| Tue–Thu 2am | `scraper.melee --cards --days 14` (late decklists / brackets) |
| Mon 1pm | `scraper.hri --weekly` (after weekend window closes) |
| Every minute | `scraper.swuforge_battlelog` (`flock -n` skips overlapping polls) |

---

## UI sizing conventions (stat components)

- Stat values: `text-2xl`, stat labels: `text-sm`
- Funnel values: `text-xl`, funnel labels: `text-xs`
- Portrait/thumbnail: `w-36 h-36`
- Gap between stats: `gap-6`

Default to these for any new stat rows or info sections — not compact variants.

---

## Screenshots

When the user says "new screenshot", they SFTPd an image to `/home/administrator/apps/`. Check there for `*.png` / `*.jpg` files.

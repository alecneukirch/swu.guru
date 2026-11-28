# swu.guru — Claude Instructions

This is the swu.guru codebase: a Star Wars Unlimited competitive stats and tools site.

## Project structure

- `api/main.py` — FastAPI backend, all endpoints
- `frontend/index.html` — single-file frontend (HTML/CSS/JS, no build step)
- `db.py` — database helper (use `db.fetchall()`, `db.fetchone()`, `db.execute()`)
- `scraper/` — data scrapers (events, cards, standings)
- `docker-compose.yml` — full stack; app container is `swuguru`
- Postgres runs externally; connection configured via `.env`

## After every change

1. `git add <files> && git commit -m "..." && git push`
2. `docker compose up -d --build app`

Do both steps automatically after every set of changes — don't wait to be asked.

## Screenshots

When the user says "new screenshot", they SFTPd an image to `/home/administrator/apps/`. Check there for `*.png` / `*.jpg` files rather than asking them to share it again.

## UI sizing conventions (leader detail page and new stat components)

- Stat values: `text-2xl`
- Stat labels: `text-sm`
- Funnel values: `text-xl`
- Funnel labels: `text-xs`
- Portrait/thumbnail: `w-36 h-36`
- Gap between stats: `gap-6`

Default to these sizes for any new stat rows or info sections — not compact variants.

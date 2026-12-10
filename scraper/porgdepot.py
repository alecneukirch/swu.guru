"""
scraper/porgdepot.py
~~~~~~~~~~~~~~~~~~~~~
Fetches daily card price snapshots from porgdepot.com and upserts them
into card_prices.  Keeps full history — one row per product per day.

Usage:
    python -m scraper.porgdepot          # fetch and upsert today's prices
"""

import logging

import httpx
from tenacity import retry, stop_after_attempt, wait_exponential

import db

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(__name__)

PRICES_URL = "https://porgdepot.com/wp-json/porg/v1/prices"
HEADERS = {
    "User-Agent": "SWUGuru/1.0 (price-sync; contact alecneukirch@gmail.com)",
    "Accept":     "application/json",
}


@retry(stop=stop_after_attempt(5), wait=wait_exponential(min=5, max=60))
def _fetch() -> list[dict]:
    r = httpx.get(PRICES_URL, headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.json()


def upsert_prices(prices: list[dict]) -> None:
    rows = [
        (
            p["productID"],
            p["skuId"],
            p["name"],
            p.get("extRarity"),
            p.get("SetLabel"),
            p.get("variant"),
            p.get("lowestListingPrice"),
            p.get("marketPrice"),
            p.get("discountPct"),
            p.get("lastUpdated"),
        )
        for p in prices
    ]
    db.executemany(
        """INSERT INTO card_prices
               (product_id, sku_id, name, ext_rarity, set_label, variant,
                lowest_price, market_price, discount_pct, source_updated_at, snapshot_date)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_DATE)
           ON CONFLICT (product_id, snapshot_date) DO UPDATE
             SET lowest_price      = EXCLUDED.lowest_price,
                 market_price      = EXCLUDED.market_price,
                 discount_pct      = EXCLUDED.discount_pct,
                 source_updated_at = EXCLUDED.source_updated_at,
                 fetched_at        = NOW()""",
        rows,
    )
    log.info(f"Upserted {len(rows)} price rows for today")


if __name__ == "__main__":
    log.info("Fetching prices from porgdepot…")
    prices = _fetch()
    log.info(f"Fetched {len(prices)} entries")
    upsert_prices(prices)
    log.info("Done.")

-- migrate_cardprices.sql
-- Daily price snapshots from porgdepot.com/wp-json/porg/v1/prices

CREATE TABLE IF NOT EXISTS card_prices (
    id                BIGSERIAL PRIMARY KEY,
    product_id        INTEGER NOT NULL,
    sku_id            INTEGER NOT NULL,
    name              TEXT NOT NULL,
    ext_rarity        TEXT,
    set_label         TEXT,
    variant           TEXT,
    lowest_price      NUMERIC(10,2),
    market_price      NUMERIC(10,2),
    discount_pct      NUMERIC(6,2),
    source_updated_at TIMESTAMPTZ,
    snapshot_date     DATE        NOT NULL DEFAULT CURRENT_DATE,
    fetched_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (product_id, snapshot_date)
);

CREATE INDEX IF NOT EXISTS idx_card_prices_snapshot
    ON card_prices (snapshot_date DESC);

CREATE INDEX IF NOT EXISTS idx_card_prices_name
    ON card_prices (name, snapshot_date DESC);

CREATE INDEX IF NOT EXISTS idx_card_prices_set
    ON card_prices (set_label, snapshot_date DESC);

GRANT ALL ON card_prices TO swu_user;
GRANT USAGE, SELECT ON SEQUENCE card_prices_id_seq TO swu_user;

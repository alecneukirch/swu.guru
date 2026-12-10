-- migrate_sets_premier.sql
-- Add premier_legal flag to sets; fix IC27 release date.

ALTER TABLE sets ADD COLUMN IF NOT EXISTS premier_legal BOOLEAN NOT NULL DEFAULT false;

-- IC27 already exists in the table but is missing its release date
UPDATE sets SET released_at = '2026-11-20' WHERE code = 'IC27';

-- Mark current-format premier sets true (SOR/SHD/TWI stay false per default)
UPDATE sets
SET premier_legal = true
WHERE code IN ('JTL', 'LOF', 'SEC', 'LAW', 'ASH', 'HMW', 'IC27');

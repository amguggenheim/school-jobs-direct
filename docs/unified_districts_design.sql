-- =============================================================================
-- Task 1: Unified Districts Schema
-- Merges district_registry.yaml + colorado_districts.csv + current DB table
-- =============================================================================

-- Drop-and-recreate is NOT safe (FK references, live data).
-- Instead, ALTER the existing table to add new columns.

-- New columns from colorado_districts.csv (Artemis portal URLs):
ALTER TABLE districts ADD COLUMN IF NOT EXISTS domain          TEXT DEFAULT '';
ALTER TABLE districts ADD COLUMN IF NOT EXISTS boarddocs_url   TEXT DEFAULT '';
ALTER TABLE districts ADD COLUMN IF NOT EXISTS diligent_url    TEXT DEFAULT '';
ALTER TABLE districts ADD COLUMN IF NOT EXISTS boardbook_url   TEXT DEFAULT '';
ALTER TABLE districts ADD COLUMN IF NOT EXISTS website_url     TEXT DEFAULT '';

-- Derived field: Artemis portal type (boarddocs | diligent | boardbook | null)
-- Computed from the portal URLs during hydration, cached here so Artemis
-- doesn't need to re-infer it every run.
ALTER TABLE districts ADD COLUMN IF NOT EXISTS portal_type     TEXT DEFAULT '';

-- Final schema after migration:
--
-- CREATE TABLE districts (
--     name          TEXT PRIMARY KEY,         -- "Denver Public Schools"
--     region        TEXT DEFAULT '',           -- "Denver Metro"
--     city_state    TEXT DEFAULT '',           -- "Denver, CO"
--     url           TEXT NOT NULL,             -- scraper target URL (careers page)
--     scraper       TEXT NOT NULL,             -- "oracle_hcm", "applitrack", etc.
--     notes         TEXT DEFAULT '',           -- free-form notes
--     active        BOOLEAN DEFAULT TRUE,      -- scraper on/off
--     added_at      TIMESTAMP DEFAULT NOW(),   -- when first added
--     domain        TEXT DEFAULT '',           -- "dpsk12.org" (for Artemis web search)
--     boarddocs_url TEXT DEFAULT '',           -- BoardDocs portal URL
--     diligent_url  TEXT DEFAULT '',           -- Diligent/Highbond portal URL
--     boardbook_url TEXT DEFAULT '',           -- BoardBook portal URL
--     website_url   TEXT DEFAULT '',           -- main district website
--     portal_type   TEXT DEFAULT ''            -- inferred: boarddocs|diligent|boardbook|''
-- );

-- Migration: Per-year salary rules
-- Previously salary_rules had UNIQUE(district_name) — one row per district.
-- This migration changes it to UNIQUE(district_name, school_year) so each
-- school year can carry its own rules (placement cap, stipends, etc.).
--
-- Run once against the live DB:
--   psql $DATABASE_URL -f migrations/002_salary_rules_per_year.sql

-- Drop the old single-column unique constraint
ALTER TABLE salary_rules DROP CONSTRAINT IF EXISTS salary_rules_district_name_key;

-- Add the new composite unique constraint
ALTER TABLE salary_rules
    ADD CONSTRAINT salary_rules_district_year_key UNIQUE (district_name, school_year);

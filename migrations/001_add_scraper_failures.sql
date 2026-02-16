-- Migration: Add scraper_failures table for tracking scrape errors
-- Purpose: Historical record of which districts fail frequently for debugging
-- Created: 2026-02-16

CREATE TABLE IF NOT EXISTS scraper_failures (
    id SERIAL PRIMARY KEY,
    district_name TEXT NOT NULL,
    scraper_type TEXT NOT NULL,
    error_message TEXT,
    error_type TEXT,  -- 'timeout', 'blocked', 'parse_error', 'unknown'
    failed_at TIMESTAMP DEFAULT NOW(),

    -- Add index for querying failures by district
    INDEX idx_scraper_failures_district (district_name),
    INDEX idx_scraper_failures_timestamp (failed_at DESC)
);

-- Add comment for documentation
COMMENT ON TABLE scraper_failures IS 'Historical log of scraper failures for monitoring and debugging';
COMMENT ON COLUMN scraper_failures.error_type IS 'Category of error: timeout, blocked, parse_error, unknown';

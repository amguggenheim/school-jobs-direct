"""Central configuration module for OneBoard web app.

All environment variables are loaded here into a Settings dataclass.
Call sites import from this module instead of os.environ directly.

Example:
    from web.config import settings
    db = PostgresDB(settings.database_url)
    if settings.is_staging:
        # suppress email
"""
from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    """Application settings loaded from environment variables."""

    # Core infrastructure
    database_url: str
    admin_api_key: str
    guest_api_key: str

    # API keys
    google_api_key: str  # Gemini API key (fallback to GEMINI_API_KEY)
    brevo_api_key: str   # Email service

    # URLs and email
    base_url: str
    admin_email: str
    email_physical_address: str

    # Email service
    gmail_address: str
    gmail_app_password: str

    # Webhooks
    slack_webhook_url: str
    discord_webhook_url: str

    # Scheduling
    scheduler_role: str  # 'web', 'worker', or 'both'
    scrape_times: str    # comma-separated times like "04:00,20:00"
    run_scraper: bool

    # Feature flags and toggles
    is_staging: bool
    wayback_disabled: bool
    silent_zero_rescue_disabled: bool
    gemini_categorizer_enabled: bool
    gemini_location_inferrer_enabled: bool

    # Rate limiting
    rate_window_seconds: int
    rate_limit_read: int
    rate_limit_write: int
    rate_limit_calc: int
    rate_limit_sensitive: int
    rate_limit_ai: int

    # Scrape configuration
    max_scrape_run_time_seconds: int

    # Gemini/LLM configuration
    gemini_monthly_usd_cap: float
    gemini_daily_cap_titles: int
    gemini_daily_cap_location: int
    diagnosis_daily_cap: int


def _load_settings() -> Settings:
    """Load and validate settings from environment."""
    # Helper to read env var and optionally fallback to secondary key
    def _getenv(key: str, fallback: str | None = None, default: str = "") -> str:
        val = os.environ.get(key, "")
        if val:
            return val
        if fallback:
            return os.environ.get(fallback, default)
        return default

    def _getenv_bool(key: str, default: bool = False) -> bool:
        val = os.environ.get(key, "").lower()
        if val in ("true", "1", "yes"):
            return True
        if val in ("false", "0", "no"):
            return False
        return default

    def _getenv_int(key: str, default: int = 0) -> int:
        try:
            return int(os.environ.get(key, default))
        except (ValueError, TypeError):
            return default

    def _getenv_float(key: str, default: float = 0.0) -> float:
        try:
            return float(os.environ.get(key, default))
        except (ValueError, TypeError):
            return default

    # Scheduler role
    scheduler_role = (os.environ.get("SCHEDULER_ROLE") or "both").strip().lower()

    # Scrape times: support both SCRAPE_TIMES and legacy SCRAPE_TIME
    scrape_times = os.environ.get("SCRAPE_TIMES", "") or os.environ.get("SCRAPE_TIME", "08:00")

    return Settings(
        # Core infrastructure
        database_url=os.environ.get("DATABASE_URL", ""),
        admin_api_key=os.environ.get("ADMIN_API_KEY", ""),
        guest_api_key=os.environ.get("GUEST_API_KEY", ""),

        # API keys (Google API key with fallback to GEMINI_API_KEY)
        google_api_key=_getenv("GOOGLE_API_KEY", "GEMINI_API_KEY", ""),
        brevo_api_key=os.environ.get("BREVO_API_KEY", ""),

        # URLs and email
        base_url=os.environ.get("BASE_URL", "https://oneboardk12.com"),
        admin_email=os.environ.get("ADMIN_EMAIL", ""),
        email_physical_address=os.environ.get(
            "EMAIL_PHYSICAL_ADDRESS",
            "3333 Traverwood Dr, Ann Arbor, MI 48105",
        ),

        # Email service (Gmail SMTP)
        gmail_address=os.environ.get("GMAIL_ADDRESS", ""),
        gmail_app_password=os.environ.get("GMAIL_APP_PASSWORD", ""),

        # Webhooks
        slack_webhook_url=os.environ.get("SLACK_WEBHOOK_URL", ""),
        discord_webhook_url=os.environ.get("DISCORD_WEBHOOK_URL", ""),

        # Scheduling
        scheduler_role=scheduler_role,
        scrape_times=scrape_times,
        run_scraper=_getenv_bool("RUN_SCRAPER", False),

        # Feature flags
        is_staging=_getenv_bool("STAGING", False),
        wayback_disabled=_getenv_bool("WAYBACK_DISABLED", False),
        silent_zero_rescue_disabled=_getenv_bool("SILENT_ZERO_RESCUE_DISABLED", False),
        gemini_categorizer_enabled=_getenv_bool("GEMINI_CATEGORIZER_ENABLED", True),
        gemini_location_inferrer_enabled=_getenv_bool("GEMINI_LOCATION_INFERRER_ENABLED", True),

        # Rate limiting
        rate_window_seconds=_getenv_int("RATE_WINDOW", 60),
        rate_limit_read=_getenv_int("RATE_LIMIT_READ", 60),
        rate_limit_write=_getenv_int("RATE_LIMIT_WRITE", 15),
        rate_limit_calc=_getenv_int("RATE_LIMIT_CALC", 30),
        rate_limit_sensitive=_getenv_int("RATE_LIMIT_SENSITIVE", 5),
        rate_limit_ai=_getenv_int("RATE_LIMIT_AI", 10),

        # Scrape configuration
        max_scrape_run_time_seconds=_getenv_int("MAX_SCRAPE_RUN_TIME", 90 * 60),

        # Gemini/LLM configuration
        gemini_monthly_usd_cap=_getenv_float("GEMINI_MONTHLY_USD_CAP", 25.0),
        gemini_daily_cap_titles=_getenv_int("GEMINI_DAILY_CAP", 5000),
        gemini_daily_cap_location=_getenv_int("GEMINI_LOCATION_DAILY_CAP", 5000),
        diagnosis_daily_cap=_getenv_int("DIAGNOSIS_DAILY_CAP", 20),
    )


# Global settings instance
settings = _load_settings()

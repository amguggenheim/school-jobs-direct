"""
Load and access scraper configuration from YAML.

Provides type-safe access to configuration values with defaults.
"""
import yaml
from pathlib import Path
from typing import Any, Dict

_config_cache: Dict[str, Any] = {}


def load_scraper_config() -> Dict[str, Any]:
    """
    Load scraper configuration from YAML file.

    Returns cached config after first load.
    """
    if _config_cache:
        return _config_cache

    config_path = Path(__file__).parent.parent / "config" / "scraper_config.yaml"

    if not config_path.exists():
        raise FileNotFoundError(
            f"Scraper config not found: {config_path}. "
            "Copy config/scraper_config.yaml to your project root."
        )

    with open(config_path) as f:
        config = yaml.safe_load(f)

    _config_cache.update(config)
    return config


def get_config_value(path: str, default: Any = None) -> Any:
    """
    Get a configuration value by dot-notation path.

    Examples:
        get_config_value("scraper.district_timeout_seconds")
        get_config_value("cache.jobs_ttl", default=300)

    Args:
        path: Dot-separated path to config value
        default: Default value if path not found

    Returns:
        Configuration value or default
    """
    config = load_scraper_config()

    keys = path.split(".")
    value = config

    for key in keys:
        if isinstance(value, dict) and key in value:
            value = value[key]
        else:
            return default

    return value


# Convenience constants for commonly used values
DISTRICT_TIMEOUT = lambda: get_config_value("scraper.district_timeout_seconds", 120)
MAX_RETRIES = lambda: get_config_value("scraper.max_retries", 3)
INTER_DISTRICT_JITTER_MIN = lambda: get_config_value("scraper.inter_district_jitter.min", 5)
INTER_DISTRICT_JITTER_MAX = lambda: get_config_value("scraper.inter_district_jitter.max", 15)
RETRY_DELAY_MIN = lambda: get_config_value("scraper.retry_delay.min", 3)
RETRY_DELAY_MAX = lambda: get_config_value("scraper.retry_delay.max", 8)
REQUEST_DELAY = lambda: get_config_value("scraper.request.delay_seconds", 2)
REQUEST_TIMEOUT = lambda: get_config_value("scraper.request.timeout_seconds", 30)
AUTO_DISABLE_THRESHOLD = lambda: get_config_value("scraper.auto_disable_threshold", 5)
STALENESS_THRESHOLD_PERCENT = lambda: get_config_value("scraper.staleness_threshold_percent", 50)
CACHE_TTL = lambda: get_config_value("cache.jobs_ttl", 300)

# Legacy aliases for backward compatibility
JITTER_MIN = INTER_DISTRICT_JITTER_MIN
JITTER_MAX = INTER_DISTRICT_JITTER_MAX
STALENESS_THRESHOLD = STALENESS_THRESHOLD_PERCENT

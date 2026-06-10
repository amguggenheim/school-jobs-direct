# State-Specific Scraper Loader

This module provides a unified interface to load generic and state-specific scraper discover functions for the multi-state Artemis harvester.

## Quick Start

```python
from artemis.scrapers.state_portals import load_state_scrapers

# Load all scrapers for Colorado
scrapers = load_state_scrapers("colorado")

# scrapers is a dict mapping scraper name → discover function
for name, discover_fn in scrapers.items():
    print(f"{name}: {discover_fn}")
```

## Loaded Scrapers

### Generic (work for all states)

1. `direct_crawl` - Website crawl + sitemap discovery
2. `wayback` - Internet Archive CDX search
3. `boarddocs` - BoardDocs portal scraper
4. `boardbook` - BoardBook portal scraper
5. `diligent` - Diligent portal scraper
6. `bing_search` - Bing site-restricted search
7. `ddg_search` - DuckDuckGo site-restricted search
8. `union_associations` - Local teachers' union sites
9. `nctq` - NCTQ contract database
10. `news_search` - News outlet site-restricted search
11. `propublica_990` - ProPublica Nonprofit Explorer (990 forms)
12. `html_render` - Playwright page PDF rendering
13. `google_drive_public` - Public Google Drive enumeration

### State-Specific

#### Colorado (`load_state_scrapers("colorado")`)
- `cde_transparency` - Colorado Department of Education transparency portal
- `casb_wayback` - CASB (Colorado Association of School Boards) archive

#### Kansas (`load_state_scrapers("kansas")`)
- `kansas_ksde` - Kansas State Department of Education
- `kansas_school_finance` - Kansas School Finance Portal

## Adding a New State

1. Create `artemis/scrapers/state_portals/{state}.py`
2. Implement async discover functions with signature:
   ```python
   async def discover(district: str, session) -> list[dict]:
       """Return list of candidates with keys: url, title, snippet, source, ..."""
   ```
3. Export `get_state_scrapers()` function:
   ```python
   def get_state_scrapers():
       return {
           "scraper_name": discover_function,
           ...
       }
   ```
4. The loader will automatically discover and load it

## Integration with artemis.main

The loader is designed to integrate with `artemis/main.py`'s existing scraper discovery. Currently, `main.py` hard-codes scraper imports. To integrate the loader:

1. Update `artemis/main.py` to call `load_state_scrapers(state_key)` during setup
2. Match loader scraper names to main.py's expected names (or add a thin adapter)
3. Route state via CLI (`--state`) or registry

## Design Decisions

- **Failure silence**: Missing state modules or scrapers are silently skipped (graceful degradation)
- **Dict return**: Simple dict makes it easy to iterate or filter scrapers
- **Case-insensitive states**: "colorado", "COLORADO", "CoLoRaDo" all work
- **No registration overhead**: Modules auto-discovered via importlib
- **Generic-first loading**: Ensures stable baseline for all states before state-specific additions

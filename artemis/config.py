"""Artemis configuration — paths, keywords, delays, date ranges.

Artemis is the bulk PDF acquisition tool for OneBoard.
It grabs salary schedules and CBAs via 15 scrapers:
  boarddocs | diligent | boardbook | wayback | ddg | bing | direct | nctq
  | union_associations | html_render | google_drive | news_search
  | casb_wayback | propublica_990 | cde_transparency

Output vault is configurable (see "Vault / output paths" below):
  ARTEMIS_VAULT_PATH env var → ~/Desktop/OneBoard_Vault (Mac dev)
  → <cwd>/OneBoard_Vault (Linux / Render).
"""
from __future__ import annotations

import os
from pathlib import Path

# ---------------------------------------------------------------------------
# Vault / output paths
#
# Priority:
#   1. ARTEMIS_VAULT_PATH env var (explicit override — set this on Render)
#   2. ~/Desktop/OneBoard_Vault  (Mac development — Desktop exists)
#   3. <cwd>/OneBoard_Vault      (Render / any Linux server — no Desktop)
# ---------------------------------------------------------------------------

_vault_env = os.getenv("ARTEMIS_VAULT_PATH")
if _vault_env:
    VAULT_ROOT = Path(_vault_env)
elif (Path.home() / "Desktop").exists():
    VAULT_ROOT = Path.home() / "Desktop" / "OneBoard_Vault"
else:
    VAULT_ROOT = Path(os.getcwd()) / "OneBoard_Vault"
MANIFEST_PATH = VAULT_ROOT / "manifest.csv"
ERROR_LOG_PATH = VAULT_ROOT / "error.log"
ARTEMIS_LOG_PATH = VAULT_ROOT / "artemis.log"  # INFO+ full log (used by tuner)

# Districts CSV (Colorado district registry)
DISTRICTS_CSV = Path(__file__).resolve().parent.parent / "data" / "colorado_districts.csv"

# ---------------------------------------------------------------------------
# File naming convention
# {source}_{date}_{sanitized_name}.pdf
# source: boarddocs | diligent | boardbook | wayback | ddg | bing | direct
#         | nctq | union_associations | html_render | google_drive
#         | news_search | casb_wayback | propublica_990 | cde_transparency
# date: YYYY-MM-DD or "unknown"
# ---------------------------------------------------------------------------

MAX_FILENAME_LENGTH = 80  # characters for the original-name portion only

# ---------------------------------------------------------------------------
# Target date range: July 2019 → June 2026 (school years 2019-20 through 2025-26)
# ---------------------------------------------------------------------------

DATE_FROM = "20190701"   # Wayback CDX "from" param
DATE_TO   = "20260630"   # Wayback CDX "to" param

# Meetings months: July 2019 – June 2026
import datetime
_start = datetime.date(2019, 7, 1)
_end   = datetime.date(2026, 6, 30)

def iter_months():
    """Yield (year, month) tuples from July 2019 to June 2026 inclusive."""
    cur = _start.replace(day=1)
    while cur <= _end:
        yield cur.year, cur.month
        # advance one month
        if cur.month == 12:
            cur = cur.replace(year=cur.year + 1, month=1)
        else:
            cur = cur.replace(month=cur.month + 1)

TARGET_YEARS = list(range(2019, 2027))  # 2019-2026

# ---------------------------------------------------------------------------
# Keyword matching — agenda item titles / PDF URLs must contain at least one
# ---------------------------------------------------------------------------

AGENDA_KEYWORDS = [
    # Core salary terms
    "salary",
    "compensation",
    "pay",
    "wage",
    "stipend",
    "schedule",
    "personnel",
    # CBA / contract terms (many names for the same document)
    "cba",
    "collective bargaining",
    "negotiated agreement",
    "master agreement",
    "master contract",
    "bargaining agreement",
    "labor agreement",
    "labor contract",
    "employment agreement",
    "employment contract",
    "teacher contract",
    "union contract",
    "union agreement",
    "working agreement",
    "mou",
    "memorandum of understanding",
    # Staff type terms
    "certified",
    "licensed",
    "teacher pay",
    "teacher salary",
    # Action terms
    "ratification",
    "ratified",
    "negotiated",
    # Department terms
    "human resources",
    "financial services",
    # Misc
    "step and lane",
    "pay scale",
    "pay grade",
    "salary grid",
    "salary matrix",
    "salary table",
    "wage scale",
]

# Used for Wayback URL path filtering and Google search queries
URL_KEYWORDS = [
    "salary", "schedule", "cba", "negotiated", "agreement",
    "compensation", "certified", "licensed", "teacher", "stipend",
    "pay", "wage", "bargaining", "contract", "master",
]

# Search queries per district (site:{domain} filetype:pdf "{term}")
# Used by DDG and Bing scrapers.
SEARCH_TERMS = [
    "salary schedule",
    "negotiated agreement",
    "collective bargaining agreement",
    "teacher compensation",
    "certified salary",
    "licensed personnel salary",
    "master agreement",
    "master contract",
    "teacher contract",
    "bargaining agreement",
    "salary grid",
    "step and lane",
    "pay schedule",
    "teacher pay scale",
]

# ---------------------------------------------------------------------------
# Safety Breaker Box — hard limits that protect external servers and bandwidth
# ---------------------------------------------------------------------------

# Stop all downloads for the session if cumulative bytes exceed this.
MAX_SESSION_MB      = 5000

# Minimum score for a candidate URL to be downloaded.
MIN_DOWNLOAD_SCORE  = 250   # big dig precision gate; keeps "Salary Schedules" (395) and CBA titles (390+)

# ---------------------------------------------------------------------------
# Score thresholds — CLI vs Web UI
#
# These are intentionally different:
#   - MIN_DOWNLOAD_SCORE (250) is the CLI / batch-download precision gate.
#     A bulk dig hits dozens of districts unattended; we want high precision
#     so we don't fill the vault with noise.
#   - WEB_DISCOVER_MIN_SCORE (100) is the web-UI review gate. The user is
#     actively reviewing each candidate, so we surface more borderline hits
#     and let the human decide. False positives are cheap when there's a
#     human in the loop; false negatives ("why didn't this show up?") are
#     expensive.
# Both live here so there is one source of truth — do not redefine in
# web/routes/artemis.py.
# ---------------------------------------------------------------------------
WEB_DISCOVER_MIN_SCORE = 100

# If a scored result hits this threshold, treat it as a definitive match.
# Post-2026-05-01 URL-tier-to-filter refactor: scores recalibrated since
# URL-tier no longer adds positive points. Strong rich-tier-only candidates
# now top out around 800-1100 (was 1200-1500 under legacy URL-tier scoring).
# Threshold dropped accordingly so confident candidates still hit instant-win.
INSTANT_WIN_SCORE   = 800

# Minimum score for a downloaded PDF to be sent to Gemini for extraction.
# Higher than MIN_DOWNLOAD_SCORE — only high-confidence files go to the Surgeon.
GEMINI_SCORE_THRESHOLD = 400

# Maximum number of districts to process concurrently (polite parallelism).
MAX_WORKERS         = 3

# Maximum concurrent Wayback CDX requests across all worker threads.
# Wayback rate-limits by IP; serializing CDX access prevents synchronized
# 429/503 bursts when several of the MAX_WORKERS=3 districts reach the
# Wayback phase simultaneously.
WAYBACK_MAX_CONCURRENT = 1  # 1 = polite sequential CDX; avoids 503 from Wayback rate-limiter

# Site-response timeout (seconds). If a server doesn't respond in time,
# Artemis cuts the connection. Separate from DOWNLOAD_TIMEOUT_S (full read).
REQ_TIMEOUT         = 15

# ---------------------------------------------------------------------------
# Rate limits / timeouts
# ---------------------------------------------------------------------------

BOARDDOCS_DELAY_S   = 2.0   # between meeting page loads
WAYBACK_DELAY_S     = 1.0   # between CDX API requests
WAYBACK_BACKOFF_S   = 30.0  # sleep on 429 (base for exponential; was 60)
SEARCH_DELAY_S      = 2.0   # between search API calls (DDG, Bing)
DIRECT_DELAY_S      = 1.0   # between page fetches

DOWNLOAD_TIMEOUT_S  = 30    # PDF download timeout (full content read)
DOWNLOAD_RETRIES    = 3
NAV_TIMEOUT_MS      = 45_000   # Playwright navigation timeout

SEARCH_MAX_RESULTS  = 20    # per query (DDG, Bing)

WAYBACK_CDX_LIMIT   = 500   # initial CDX request limit; paginate if more

# ---------------------------------------------------------------------------
# Minimum PDF size (bytes) — smaller files are probably error pages
# ---------------------------------------------------------------------------

MIN_PDF_BYTES = 10_000

# Per-file size cap (MB) — salary docs are 50KB–5MB; 50MB+ is never a salary doc
MAX_FILE_MB = 50

# Blacklist entry TTL — entries older than this are retried (lazy expiry)
BLACKLIST_TTL_DAYS = 90

# Per-district timeout (seconds) — prevents a single district from blocking the pool
DISTRICT_TIMEOUT_S = 600

# ---------------------------------------------------------------------------
# Intra-district scout parallelism (Part 1: Parallelism Only)
# ---------------------------------------------------------------------------

# Number of threads for parallel scout execution within one district.
# With MAX_WORKERS=3 districts, total thread capacity = 3 × 8 = 24.
# Set to 1 to disable parallelism (fallback to sequential).
SCOUT_MAX_WORKERS = 8

# Maximum wall-clock time per scout task (seconds).
# Prevents individual scouts from hanging on slow hosts.
SCOUT_TIMEOUT_S = 60

# ---------------------------------------------------------------------------
# Playwright browser args
# ---------------------------------------------------------------------------

PLAYWRIGHT_ARGS = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-blink-features=AutomationControlled",
]

USER_AGENTS = [
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36",
]

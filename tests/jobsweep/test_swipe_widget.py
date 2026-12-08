"""The swipe-deck chat widget: seeded, under the size cap, state-bridged.

The widget is a per-sweep snapshot built by
``jobsweep.build_swipe_widget`` from ``data/jobsweep/latest.json``. These
tests pin the contract the main agent relies on to read Aaron's swipes:
the seed matches the run's near misses, the file is under the 1 MB widget
cap, and every decision goes through the chat widget bridge — never browser
storage, so nothing is lost to a file export.

Skips when the widget or the sweep output is absent (fresh clone).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
WIDGET = REPO / "jobsweep" / "swipe_widget.html"
LATEST = REPO / "data" / "jobsweep" / "latest.json"

pytestmark = pytest.mark.skipif(
    not WIDGET.exists() or not LATEST.exists(),
    reason="swipe widget / latest sweep output not present",
)


def _read():
    text = WIDGET.read_text(encoding="utf-8")
    match = re.search(
        r'<script type="application/json" id="sw-seed">(.*?)</script>',
        text,
        re.S,
    )
    assert match, "widget has no embedded seed block"
    return json.loads(match.group(1)), text


def test_widget_under_size_cap():
    assert WIDGET.stat().st_size < 1_000_000


def test_seed_matches_latest_near_misses():
    seed, _ = _read()
    latest = json.loads(LATEST.read_text(encoding="utf-8"))
    assert len(seed) == len(latest["other_leadership"])
    assert all(card.get("key") for card in seed)
    titles = {card["title"] for card in seed}
    assert titles <= {row["title"] for row in latest["other_leadership"]}


def test_keys_match_normalize_title():
    """A widget decision must merge into data/jobsweep_decisions.json under
    exactly the key apply_decisions would produce for that title."""
    from jobsweep.filters import normalize_title

    seed, _ = _read()
    for card in seed:
        assert card["key"] == normalize_title(card["title"])


def test_state_bridge_wired_and_no_browser_storage():
    _, text = _read()
    assert "window.hatchWidget.getState" in text
    assert "window.hatchWidget.setState" in text
    assert "hatch-widget-state" in text
    assert "localStorage" not in text
    assert "sessionStorage" not in text
    assert "IndexedDB" not in text
    assert "<form" not in text


def test_standalone_report_has_one_tap_copy():
    template = (REPO / "jobsweep" / "report_page.html").read_text(encoding="utf-8")
    assert 'id="reviewCopyTop"' in template
    assert "reviewCopyTop" in template

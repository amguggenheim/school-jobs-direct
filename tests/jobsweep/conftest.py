"""Hermetic guards and fixtures for the jobsweep suite.

Three autouse fixtures make it structurally impossible for a test in this
directory to touch the outside world:

* ``block_network``   -- sockets and the requests transport adapter raise.
* ``block_real_email``-- the real Brevo sender raises before it can be called.
* ``scrub_env``       -- API keys are removed so no test accidentally depends
                         on the developer's shell (and so the "behaves the
                         same with no GOOGLE_API_KEY" invariant is testable).

No module here imports ``jobsweep``: a broken implementation must produce
per-test failures, not a directory-wide collection error.
"""

from __future__ import annotations

import socket
import sys
from pathlib import Path

import pytest

_PROJECT_ROOT = str(Path(__file__).resolve().parents[2])
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from tests.jobsweep import helpers  # noqa: E402

_LEAKY_ENV_VARS = (
    "GOOGLE_API_KEY",
    "GEMINI_API_KEY",
    "BREVO_API_KEY",
    "SLACK_WEBHOOK_URL",
    "JOBSWEEP_TO",
    "JOBSWEEP_STATE",
    "DIGEST_TO",
)


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    """Any real network call fails loudly rather than silently working."""

    def _refuse(*args, **kwargs):
        raise RuntimeError("hermetic test attempted real network access")

    monkeypatch.setattr(socket.socket, "connect", _refuse, raising=False)
    monkeypatch.setattr(socket.socket, "connect_ex", _refuse, raising=False)
    monkeypatch.setattr(socket, "create_connection", _refuse, raising=False)
    try:
        import requests.adapters

        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", _refuse, raising=False)
    except Exception:
        pass
    try:
        import urllib.request

        monkeypatch.setattr(urllib.request, "urlopen", _refuse, raising=False)
    except Exception:
        pass


@pytest.fixture(autouse=True)
def block_real_email(monkeypatch):
    """The production sender is poisoned; tests must install a recorder."""

    def _refuse(*args, **kwargs):
        raise AssertionError("test attempted a real email send via utils.sender")

    try:
        import utils.sender as sender_module

        monkeypatch.setattr(sender_module, "send_email", _refuse, raising=False)
    except Exception:
        pass


@pytest.fixture(autouse=True)
def scrub_env(monkeypatch):
    """Remove ambient API keys and mail config."""
    for name in _LEAKY_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def state_path(tmp_path) -> Path:
    return tmp_path / "seen.json"


@pytest.fixture
def send_recorder(monkeypatch, block_real_email):
    """Capture digest sends. Depends on ``block_real_email`` so this patch
    lands *after* the poison pill and therefore wins."""
    return helpers.install_send_recorder(monkeypatch)


@pytest.fixture
def render_recorder(monkeypatch):
    """Spy on ``render_html`` to get at the ``RunMeta`` for a run."""
    return helpers.install_render_recorder(monkeypatch)


@pytest.fixture(autouse=True)
def hermetic_recovery(monkeypatch, tmp_path):
    """run.main's recovery step must never scrape for real or write real snapshots.

    Tests that exercise recovery call jobsweep.recovery directly with a tmp dir.
    """
    try:
        import jobsweep.run as run_mod
    except Exception:
        return
    monkeypatch.setattr(run_mod, "retry_failed", lambda *a, **k: [])
    monkeypatch.setattr(run_mod, "save_snapshots", lambda *a, **k: 0)
    monkeypatch.setattr(run_mod, "carry_forward", lambda *a, **k: {})

"""jobsweep — a standalone, database-free administrator job sweep.

OneBoard proper (web service + Postgres) is in deep freeze. This package is
the minimal survivor: one command that re-uses the verified scrapers, keeps
only administrator / district curriculum-and-instruction postings, works out
which of those are new since the last run, and prints a markdown report in
the terminal (plus an HTML page with ``--json`` + ``html_report.py``).

Design constraints that are load-bearing (do not "fix" these later):

* **No database.** Nothing in here may import ``storage.postgres_db`` or
  ``web.app``. The only cross-package imports are ``scrapers.*`` (which
  depend on ``storage.models.JobListing`` alone), ``utils.dates`` and
  ``utils.logging_setup``.
* **No LLM in the critical path.** ``jobsweep.filters.classify_role`` is pure,
  deterministic and offline. The whole pipeline behaves identically whether or
  not an API key is present in the environment.
* **Never silent.** "No new jobs" and "the pipeline is broken" must look
  completely different on the terminal, so every report carries a status block
  listing failed and zero-result districts, and every dropped posting is
  listed with its reason.

Entry point: ``python -m jobsweep.run --dry-run --report``
"""

from __future__ import annotations

__all__ = ["RunMeta"]


def __getattr__(name: str):
    """Lazily expose ``RunMeta`` at package level.

    ``RunMeta`` is defined in :mod:`jobsweep.render` (that is where its
    forward reference lives in the public contract), but callers reasonably
    reach for ``from jobsweep import RunMeta``. Resolving it lazily keeps
    ``import jobsweep`` free of side effects.
    """
    if name == "RunMeta":
        from .render import RunMeta

        return RunMeta
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

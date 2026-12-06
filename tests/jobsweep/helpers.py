"""Shared machinery for the jobsweep adversarial suite.

Nothing here imports ``jobsweep`` at module scope. A missing or half-built
implementation must produce per-test failures, not a collection error that
hides the whole directory.

The suite targets the published jobsweep *contract*, not whatever happens to
sit on disk right now. That means the "seam finders" below are deliberately
forgiving about *where* the implementation keeps a given function: they patch
every plausible module-level location and raise if they find none. A test
must never pass because its monkeypatch silently missed its target and the
real code ran (or, worse, tried to reach the network).
"""

from __future__ import annotations

import dataclasses
import html as html_mod
import importlib
import json
import pkgutil
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

_PROJECT_ROOT = str(Path(__file__).resolve().parents[2])
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)


# ---------------------------------------------------------------------------
# Module discovery
# ---------------------------------------------------------------------------

def iter_jobsweep_modules() -> list:
    """Import ``jobsweep`` plus every submodule that imports cleanly.

    Submodules that blow up on import are skipped rather than failing the
    helper, because a patcher should still be able to reach the modules that
    do work.
    """
    modules: list = []
    try:
        package = importlib.import_module("jobsweep")
    except Exception:
        return modules
    modules.append(package)
    for info in pkgutil.walk_packages(getattr(package, "__path__", []), prefix="jobsweep."):
        try:
            modules.append(importlib.import_module(info.name))
        except Exception:
            continue
    return modules


def find_contract_object(name: str, candidate_modules: tuple[str, ...] = ()) -> object:
    """Return a contract symbol (e.g. ``RunMeta``) from wherever it lives.

    The contract names the symbol but not always its module, so look in the
    obvious places first and then sweep the whole package.
    """
    for module_name in candidate_modules:
        try:
            module = importlib.import_module(module_name)
        except Exception:
            continue
        obj = getattr(module, name, None)
        if obj is not None:
            return obj
    for module in iter_jobsweep_modules():
        obj = getattr(module, name, None)
        if obj is not None:
            return obj
    raise AssertionError(
        f"Contract symbol '{name}' not found anywhere in the jobsweep package. "
        f"Looked in: {candidate_modules or '(package sweep only)'}"
    )


def patch_callable_everywhere(
    monkeypatch,
    names: tuple[str, ...],
    factory,
    extra_modules: tuple[str, ...] = (),
) -> list[str]:
    """Replace every module-level callable named in ``names``.

    ``factory(original)`` returns the replacement, so a wrapper can delegate
    to whatever it displaced. Covers both import styles -- ``from .x import f``
    (bound into the importer's namespace) and ``x.f(...)`` (looked up on the
    module) -- by patching all of them.

    Returns the ``module.attr`` targets patched, so callers can assert that at
    least one seam was actually found.
    """
    patched: list[str] = []
    modules = list(iter_jobsweep_modules())
    for extra in extra_modules:
        try:
            modules.append(importlib.import_module(extra))
        except Exception:
            continue

    seen_ids = set()
    for module in modules:
        if id(module) in seen_ids:
            continue
        seen_ids.add(id(module))
        for name in names:
            original = getattr(module, name, None)
            if original is None or isinstance(original, type) or not callable(original):
                continue
            monkeypatch.setattr(module, name, factory(original), raising=False)
            patched.append(f"{module.__name__}.{name}")
    return patched


# ---------------------------------------------------------------------------
# Job + district factories
# ---------------------------------------------------------------------------

def make_job(
    district: str = "Test District",
    title: str = "Assistant Principal",
    url: str = "https://example.com/jobs/1",
    **kwargs,
):
    """Build a real ``storage.models.JobListing``."""
    from storage.models import JobListing
    return JobListing(district=district, title=title, url=url, **kwargs)


def make_jobs(count: int, district: str = "Test District", title: str = "Principal") -> list:
    """Build ``count`` distinct jobs -- distinct URLs so each is its own key."""
    return [
        make_job(district=district, title=f"{title} #{i}", url=f"https://example.com/jobs/{i}")
        for i in range(count)
    ]


def make_district(
    name: str,
    region: str = "Denver Metro",
    url: str = "https://example.com/jobs",
    scraper: str = "generic_html",
    **kwargs,
) -> dict:
    """A district config dict shaped like ``config/district_registry.yaml``."""
    district = {
        "name": name,
        "region": region,
        "city_state": "Somewhere, CO",
        "url": url,
        "scraper": scraper,
        "notes": "test fixture",
    }
    district.update(kwargs)
    return district


# ---------------------------------------------------------------------------
# RunMeta factory
# ---------------------------------------------------------------------------

_DEFAULT_START = datetime(2026, 6, 15, 13, 5, 0, tzinfo=timezone.utc)
_DEFAULT_END = datetime(2026, 6, 15, 13, 9, 30, tzinfo=timezone.utc)


def get_run_meta_cls():
    """Locate the ``RunMeta`` dataclass."""
    return find_contract_object("RunMeta", ("jobsweep.render", "jobsweep.run", "jobsweep.meta"))


def make_meta(**overrides):
    """Build a ``RunMeta`` without caring whether its clock fields are
    ``datetime`` or ``str``.

    The contract names the nine fields but not their types, so coerce from the
    dataclass annotations. Anything the implementation does not declare is
    dropped, and any field it requires but the contract never named is
    reported as a clear contract mismatch rather than a confusing TypeError.
    """
    meta_cls = get_run_meta_cls()
    desired = {
        "started_at": _DEFAULT_START,
        "finished_at": _DEFAULT_END,
        "districts_attempted": 3,
        "districts_ok": 3,
        "districts_failed": [],
        "districts_zero": [],
        "total_scraped": 10,
        "total_kept": 2,
        "total_new": 2,
    }
    desired.update(overrides)

    if not dataclasses.is_dataclass(meta_cls):
        return meta_cls(**desired)

    fields = {f.name: f for f in dataclasses.fields(meta_cls)}

    kwargs = {}
    for key, value in desired.items():
        field = fields.get(key)
        if field is None:
            continue
        annotation = str(field.type)
        looks_like_str = "str" in annotation and "datetime" not in annotation
        if looks_like_str and isinstance(value, datetime):
            value = value.isoformat()
        elif "datetime" in annotation and isinstance(value, str):
            value = datetime.fromisoformat(value)
        kwargs[key] = value

    missing_required = [
        name
        for name, field in fields.items()
        if name not in kwargs
        and field.default is dataclasses.MISSING
        and field.default_factory is dataclasses.MISSING  # type: ignore[misc]
    ]
    if missing_required:
        raise AssertionError(
            "RunMeta requires fields the contract never named: "
            f"{missing_required}. Contract fields are: {sorted(desired)}"
        )
    return meta_cls(**kwargs)


# ---------------------------------------------------------------------------
# Fake scrapers
# ---------------------------------------------------------------------------

def resolve_behavior(behavior):
    """Turn a test's shorthand into a scraper result.

    An exception instance or class is raised; a callable is called; anything
    else is returned as-is (including ``None`` and non-list garbage, which the
    pipeline is supposed to survive).
    """
    if isinstance(behavior, BaseException):
        raise behavior
    if isinstance(behavior, type) and issubclass(behavior, BaseException):
        raise behavior("synthetic scraper failure")
    if callable(behavior):
        return behavior()
    return behavior


class FetchRecorder:
    """Records which districts were fetched, in order."""

    def __init__(self) -> None:
        self.fetched: list[str] = []
        self.patched_targets: list[str] = []

    @property
    def count(self) -> int:
        return len(self.fetched)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<FetchRecorder fetched={self.fetched!r}>"


class FakeScraper:
    """Stand-in for a real district scraper.

    Tolerates arbitrary extra method calls (``close()``, ``warm_up()``, ...)
    so the suite does not have to guess the implementation's lifecycle.
    """

    requires_browser = False

    def __init__(self, district_config: dict, scraping_settings: dict, behaviors: dict, recorder: FetchRecorder):
        self.config = district_config or {}
        self.district_name = self.config.get("name", "")
        self.base_url = self.config.get("url", "")
        self.scraping_settings = scraping_settings or {}
        self._behaviors = behaviors
        self._recorder = recorder

    def fetch_listings(self):
        self._recorder.fetched.append(self.district_name)
        if self.district_name in self._behaviors:
            behavior = self._behaviors[self.district_name]
        else:
            behavior = self._behaviors.get("*", [])
        return resolve_behavior(behavior)

    def __getattr__(self, item):
        if item.startswith("__"):
            raise AttributeError(item)
        return lambda *args, **kwargs: None


def install_fake_scrapers(monkeypatch, behaviors: dict) -> FetchRecorder:
    """Route every district fetch to ``behaviors[district_name]``.

    Patches two seams so the suite works whether jobsweep goes through
    ``scrapers.registry.get_scraper`` or instantiates scraper classes itself:

      1. every module-level ``get_scraper``
      2. ``fetch_listings`` on every concrete scraper class in the registry map

    All patching happens on the calling (main) thread, before ``main()`` runs.
    ``mock.patch`` is not thread-safe in this codebase -- patches must never be
    installed inside the district fan-out workers.
    """
    recorder = FetchRecorder()

    def _factory(_original):
        def _get_scraper(district_config, scraping_settings=None, *args, **kwargs):
            return FakeScraper(district_config, scraping_settings or {}, behaviors, recorder)
        return _get_scraper

    recorder.patched_targets = patch_callable_everywhere(
        monkeypatch,
        ("get_scraper",),
        _factory,
        extra_modules=("scrapers.registry",),
    )

    # Belt and braces: if jobsweep builds scraper objects directly, neuter the
    # real fetch_listings on each concrete class too.
    def _fake_fetch(self):
        name = getattr(self, "district_name", "") or (getattr(self, "config", {}) or {}).get("name", "")
        recorder.fetched.append(name)
        behavior = behaviors.get(name, behaviors.get("*", []))
        return resolve_behavior(behavior)

    try:
        from scrapers import registry as scraper_registry
        for dotted in getattr(scraper_registry, "_SCRAPER_MAP", {}).values():
            module_path, class_name = dotted.split(":")
            try:
                module = importlib.import_module(module_path)
                klass = getattr(module, class_name)
            except Exception:
                continue
            monkeypatch.setattr(klass, "fetch_listings", _fake_fetch, raising=False)
            recorder.patched_targets.append(f"{module_path}:{class_name}.fetch_listings")
    except Exception:
        pass

    if not recorder.patched_targets:
        raise AssertionError(
            "No scraper seam found to patch. Expected a module-level "
            "'get_scraper' in jobsweep (or scrapers.registry) so district "
            "fetching can be stubbed. Refusing to run a test that would hit "
            "the real network."
        )
    return recorder


def install_districts(monkeypatch, districts: list[dict]) -> list[str]:
    """Make ``load_districts`` return exactly ``districts``."""
    def _factory(_original):
        def _load_districts(*args, **kwargs):
            return [dict(d) for d in districts]
        return _load_districts

    targets = patch_callable_everywhere(
        monkeypatch, ("load_districts",), _factory, extra_modules=("jobsweep.config",)
    )
    if not targets:
        raise AssertionError(
            "No 'load_districts' seam found in the jobsweep package -- the "
            "contract requires jobsweep.config.load_districts()."
        )
    return targets


# ---------------------------------------------------------------------------
# Email send recorder
# ---------------------------------------------------------------------------

_SEND_ATTRS = (
    "send_email",
    "send_digest",
    "send_digest_email",
    "send_mail",
    "sendmail",
    "send_html",
    "deliver",
    "deliver_digest",
    "send",
)


class SendRecorder:
    """Captures digest sends instead of performing them."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.result = True
        self.exception: BaseException | None = None
        self.patched_targets: list[str] = []

    @property
    def count(self) -> int:
        return len(self.calls)

    @property
    def sent(self) -> bool:
        return bool(self.calls)

    def _record(self, args, kwargs) -> dict:
        strings = [a for a in args if isinstance(a, str)]
        strings += [v for v in kwargs.values() if isinstance(v, str)]

        body = kwargs.get("html_body") or kwargs.get("html") or kwargs.get("htmlContent") or ""
        if not body:
            html_like = [s for s in strings if "<" in s]
            body = max(html_like, key=len) if html_like else ""

        to_address = kwargs.get("to_address") or kwargs.get("to") or kwargs.get("recipient") or ""
        if not to_address:
            addressy = [s for s in strings if "@" in s and "<" not in s]
            to_address = addressy[0] if addressy else ""

        subject = kwargs.get("subject") or ""
        if not subject:
            leftovers = [s for s in strings if s not in (body, to_address)]
            subject = leftovers[0] if leftovers else ""

        call = {
            "args": args,
            "kwargs": kwargs,
            "html": body,
            "to": to_address,
            "subject": subject,
            "all_text": "\n".join(strings),
        }
        self.calls.append(call)
        return call

    @property
    def last_html(self) -> str:
        return self.calls[-1]["html"] if self.calls else ""

    @property
    def last_text(self) -> str:
        """Everything string-ish from the last send (html, subject, text part)."""
        return self.calls[-1]["all_text"] if self.calls else ""

    @property
    def all_text(self) -> str:
        return "\n".join(call["all_text"] for call in self.calls)


def install_send_recorder(monkeypatch, result: bool = True, exception: BaseException | None = None) -> SendRecorder:
    """Replace every send path with a recorder.

    ``result`` is what the fake send returns; ``exception``, if given, is
    raised instead -- that is how the suite simulates a dead mail provider.
    """
    recorder = SendRecorder()
    recorder.result = result
    recorder.exception = exception

    def _factory(_original):
        def _send(*args, **kwargs):
            recorder._record(args, kwargs)
            if recorder.exception is not None:
                raise recorder.exception
            return recorder.result
        return _send

    recorder.patched_targets = patch_callable_everywhere(
        monkeypatch, _SEND_ATTRS, _factory, extra_modules=("utils.sender",)
    )
    if not recorder.patched_targets:
        raise AssertionError(
            "No email send seam found. Expected a module-level send function "
            f"named one of {_SEND_ATTRS} in jobsweep or utils.sender."
        )
    return recorder


class RenderRecorder:
    """Captures the ``(groups, meta)`` handed to ``render_html``."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.patched_targets: list[str] = []

    @property
    def last_meta(self):
        if not self.calls:
            raise AssertionError("render_html was never called")
        return self.calls[-1][1]

    @property
    def last_groups(self):
        if not self.calls:
            raise AssertionError("render_html was never called")
        return self.calls[-1][0]


def install_render_recorder(monkeypatch) -> RenderRecorder:
    """Spy on ``render_html`` while letting the real one run.

    This is how the suite inspects ``RunMeta`` -- the send signature only
    carries rendered strings.
    """
    recorder = RenderRecorder()

    def _factory(original):
        def _render(groups=None, meta=None, *args, **kwargs):
            recorder.calls.append((groups, meta))
            return original(groups, meta, *args, **kwargs)
        return _render

    recorder.patched_targets = patch_callable_everywhere(monkeypatch, ("render_html",), _factory)
    return recorder


# ---------------------------------------------------------------------------
# HTML inspection
# ---------------------------------------------------------------------------

_HREF_RE = re.compile(r"""href\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.IGNORECASE)
_UNSAFE_SCHEMES = ("javascript:", "data:", "vbscript:", "file:", "about:")


def extract_hrefs(html: str) -> list[str]:
    return [(a or b or c) for a, b, c in _HREF_RE.findall(html or "")]


def normalize_href(href: str) -> str:
    """Collapse the usual scheme-obfuscation tricks before checking a URL.

    ``java&#9;script:`` and ``JaVaScRiPt :`` are the same attack as
    ``javascript:``; browsers strip entities, tabs, newlines and NULs.
    """
    decoded = html_mod.unescape(href or "")
    decoded = re.sub(r"[\s\x00-\x1f\x7f]", "", decoded)
    return decoded.lower()


def unsafe_hrefs(html: str) -> list[str]:
    """Return every href whose scheme could execute or smuggle content."""
    bad = []
    for href in extract_hrefs(html):
        if normalize_href(href).startswith(_UNSAFE_SCHEMES):
            bad.append(href)
    return bad


def non_absolute_hrefs(html: str) -> list[str]:
    """Hrefs that are not plain absolute http(s) (or mailto) links.

    An email client has no base URL, so a relative or protocol-relative href
    is a broken link -- the contract says show the job unlinked instead.
    """
    bad = []
    for href in extract_hrefs(html):
        normalized = normalize_href(href)
        if normalized.startswith(("http://", "https://", "mailto:")):
            continue
        if normalized.startswith("#"):
            continue
        bad.append(href)
    return bad


def visible_text(html: str) -> str:
    """Strip tags so assertions can look at what the reader actually sees."""
    without_scripts = re.sub(r"<(script|style)\b.*?</\1>", " ", html or "", flags=re.IGNORECASE | re.DOTALL)
    return html_mod.unescape(re.sub(r"<[^>]+>", " ", without_scripts))


def contains_any(haystack: str, needles) -> bool:
    low = (haystack or "").lower()
    return any(n.lower() in low for n in needles)


FAILURE_WORDS = (
    "fail", "error", "broke", "broken", "problem", "warn", "unable",
    "could not", "couldn't", "unavailable", "timed out", "timeout", "blocked",
)

EMPTY_WORDS = ("no new", "nothing new", "0 new", "zero new", "no jobs", "no postings", "none")


# ---------------------------------------------------------------------------
# State file surgery
# ---------------------------------------------------------------------------

_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2})?(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?$")


def age_state_file(path, days: int = 400) -> int:
    """Rewrite every timestamp-looking value in a state file into the past.

    Schema-agnostic on purpose: the suite must be able to age a store without
    knowing how the implementation spells its timestamps. Returns how many
    values it rewrote, so a test can assert the store records time *at all* --
    a store with no timestamps can never prune.
    """
    path = Path(path)
    data = json.loads(path.read_text())
    old = datetime.now(timezone.utc) - timedelta(days=days)
    changed = 0

    def _convert(value):
        nonlocal changed
        if isinstance(value, str):
            candidate = value.strip()
            if _ISO_RE.match(candidate):
                changed += 1
                return old.date().isoformat() if len(candidate) == 10 else old.isoformat()
            return value
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            if 1e8 <= value < 1e11:  # epoch seconds
                changed += 1
                return old.timestamp()
            if 1e11 <= value < 1e14:  # epoch milliseconds
                changed += 1
                return old.timestamp() * 1000
            return value
        if isinstance(value, dict):
            return {k: _convert(v) for k, v in value.items()}
        if isinstance(value, list):
            return [_convert(v) for v in value]
        return value

    path.write_text(json.dumps(_convert(data)))
    return changed


def read_state_text(path) -> str:
    path = Path(path)
    return path.read_text() if path.exists() else ""


def numbers_in(text: str) -> list[float]:
    """Every number in a string, with thousands separators removed."""
    cleaned = re.sub(r"(?<=\d),(?=\d{3}\b)", "", text or "")
    return [float(m) for m in re.findall(r"\d+(?:\.\d+)?", cleaned)]


# ---------------------------------------------------------------------------
# Markdown / console report inspection
# ---------------------------------------------------------------------------

_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)\s]*)(?:\s+\"[^\"]*\")?\)")


def markdown_links(text: str) -> list[tuple[str, str]]:
    """Return every ``[label](target)`` pair in a markdown report."""
    return _MD_LINK_RE.findall(text or "")


def markdown_link_targets(text: str) -> list[str]:
    return [target for _label, target in markdown_links(text)]


def broken_markdown_targets(text: str) -> list[str]:
    """Link targets that are empty, relative, or not http(s).

    A console/markdown report has no base URL either, so these are dead links
    the user would click and lose.
    """
    bad = []
    for target in markdown_link_targets(text):
        normalized = normalize_href(target)
        if not normalized or not normalized.startswith(("http://", "https://")):
            bad.append(target)
    return bad


NEW_BADGE_WORDS = ("new",)


def badge_lines(text: str, badge: str = "NEW") -> list[str]:
    """Lines of a report that carry the NEW badge."""
    return [line for line in (text or "").splitlines() if badge in line]


def line_index_of(text: str, needle: str) -> int:
    """Index of the first line containing ``needle``, or -1."""
    for index, line in enumerate((text or "").splitlines()):
        if needle in line:
            return index
    return -1


# ---------------------------------------------------------------------------
# "New" vs "already seen" marking
# ---------------------------------------------------------------------------
#
# The digest is a full standing list with new items badged, but the contract
# for render_html/render_text passes only (groups, meta) -- so the new-ness
# flag has to travel on the job object, and the contract does not say what it
# is called. These helpers set every plausible signal at once so a
# render-level test can exercise badging without guessing. Run-level tests
# (which let the pipeline set its own flag) are the authoritative ones.

_NEW_FLAG_NAMES = ("is_new", "new", "_is_new", "is_new_posting", "badge_new")


def mark_job_new(job):
    """Flag a job as newly discovered, in every dialect."""
    for name in _NEW_FLAG_NAMES:
        try:
            setattr(job, name, True)
        except Exception:
            pass
    try:
        job.notified = False  # not yet reported to the user
    except Exception:
        pass
    return job


def mark_job_seen(job, first_seen: str = "2026-01-02"):
    """Flag a job as previously reported, in every dialect."""
    for name in _NEW_FLAG_NAMES:
        try:
            setattr(job, name, False)
        except Exception:
            pass
    try:
        job.notified = True
        job.first_seen = first_seen
    except Exception:
        pass
    return job


# ---------------------------------------------------------------------------
# Running the CLI
# ---------------------------------------------------------------------------

def run_main(argv: list[str]) -> int:
    """Call ``jobsweep.run.main`` and return its exit code.

    Imported lazily so a missing module fails the individual test.
    """
    from jobsweep.run import main
    return main(list(argv))

"""Salary researcher: detail-page extraction, learning, public-only guard.

Fixtures are inline (small hand-built caches), never the live web: the
suite blocks network, so every fetch here is a stub ``fetch_page``
callable. Real schedule figures used here are the verified ones from
data/salary_schedules.json, quoted in the test names so a stale-cache
edit fails loudly.
"""

from __future__ import annotations

import json

from jobsweep.salary_caches import PublicSalaryCache, SalaryCache
from jobsweep.salary_researcher import (
    REASON_AMBIGUOUS_GRADES,
    REASON_AMBIGUOUS_SALARY,
    REASON_BUDGET_SPENT,
    REASON_FETCH_FAILED,
    REASON_LOGIN_GATED,
    REASON_NO_SALARY_TEXT,
    REASON_NO_URL,
    REASON_RATE_LIMITED,
    REASON_TITLE_NOT_FOUND,
    DetailFetchBlocked,
    DetailFetchFailed,
    DetailFetchRateLimited,
    ResearchBudgetSpent,
    research_new_postings,
    research_posting,
    summarize_research,
    transient_retry_jobs,
)
from storage.models import JobListing

_FIXTURE_SCHEDULES = {
    "schedules": [
        {
            "district": "Cherry Creek School District",
            "grade": "ADMIN09",
            "min": 110844.59,
            "midpoint": 136845.17,
            "max": 162845.75,
            "period": "year",
            "schedule_name": "2026-2027 Administrators Salary Schedule",
            "school_year": "2026-2027",
            "source_url": "https://salaryschedule.org/colorado/cherry-creek/administrators-salary-schedule/",
            "source_note": "Range 9.",
        },
        {
            "district": "Cherry Creek School District",
            "grade": "CERTIFIED",
            "min": 62000,
            "midpoint": None,
            "max": 126184,
            "period": "year",
            "schedule_name": "2026-2027 Certified Salary Schedule",
            "school_year": "2026-2027",
            "source_url": "https://salaryschedule.org/colorado/cherry-creek/administrators-salary-schedule/",
            "source_note": "Full certified span.",
        },
        {
            "district": "Aurora Public Schools",
            "grade": "ATP 3",
            "min": 94387,
            "midpoint": 111044,
            "max": 127695,
            "period": "year",
            "schedule_name": "2026-2027 ATP Salary Ranges",
            "school_year": "2026-2027",
            "source_url": "https://salaryschedule.org/colorado/aurora-public-schools/administrative-professional-technical/",
            "source_note": "",
        },
    ],
}

_FIXTURE_PUBLIC = {
    "role_ranges": [
        {
            "district": "Chicago Public Schools",
            "role_key": "assistant_principal",
            "min": 127629,
            "max": 156815,
            "period": "year",
            "source_name": "CPS posting text",
            "data_year": "2024-2025",
            "source_url": "https://example.invalid/cps-ap",
            "source_note": "",
        },
    ],
    "entries": [
        {
            "district": "Chicago Public Schools",
            "admin_average": 131785,
            "teacher_average": 88269,
            "data_year": "2024-2025",
            "source_name": "ISBE 2025 Illinois Report Card (SY 2024-25)",
            "source_url": "https://example.invalid/isbe-cps",
            "source_note": "",
        },
    ],
    "data_year": "2024-2025",
    "refresh_due": "2027-08-01",
}


def _cache() -> SalaryCache:
    cache = SalaryCache()
    for row in _FIXTURE_SCHEDULES["schedules"]:
        cache._entries[(row["district"].casefold(), row["grade"].upper())] = dict(row)
    return cache


def _public_cache() -> PublicSalaryCache:
    cache = PublicSalaryCache()
    for row in _FIXTURE_PUBLIC["role_ranges"]:
        cache._role_ranges[(row["district"].casefold(), row["role_key"])] = dict(row)
    for row in _FIXTURE_PUBLIC["entries"]:
        cache._district_averages[row["district"].casefold()] = dict(row)
    cache.data_year = _FIXTURE_PUBLIC["data_year"]
    cache.refresh_due = _FIXTURE_PUBLIC["refresh_due"]
    return cache


def _listing(**kwargs) -> JobListing:
    kwargs.setdefault("district", "Cherry Creek School District")
    kwargs.setdefault("title", "Assistant Principal - High School (Pool Posting)")
    kwargs.setdefault("url", "https://example.invalid/job/1")
    return JobListing(**kwargs)


def _page(html: str, final_url: str | None = None, calls: list | None = None):
    """A stub fetch_page returning one canned page (and recording calls)."""

    def fetch(url: str):
        if calls is not None:
            calls.append(url)
        return html, final_url or url

    return fetch


def _blocked(status: int = 403):
    def fetch(url: str):
        raise DetailFetchBlocked(f"{status} fetching {url}")

    return fetch


# ---- detail-text extraction ------------------------------------------------


def test_detail_page_dollars_resolve_as_posting_stated():
    # Dollars the detail page states win, shown as the posting's own words
    # (salary_raw, no basis marker) — the Dec 7 DPS detail ranges worked
    # exactly this way.
    job = _listing()
    html = (
        "<html><body><h1>Assistant Principal - High School (Pool Posting)</h1>"
        "<p>SALARY INFORMATION: Salary Range: $75,457 - $90,548</p></body></html>"
    )
    outcome = research_posting(job, _cache(), _public_cache(), {}, _page(html))
    assert outcome["resolved"] and outcome["via"] == "stated"
    assert job.salary_min == 75457.0 and job.salary_max == 90548.0
    assert job.salary_basis == ""
    assert "75,457" in (job.salary_raw or "")


def test_detail_page_grade_resolves_and_is_learnable():
    # "Pay Range: Range 9, Grade ADMIN09" on the detail page resolves to
    # the cached Range 9 band ($110,844.59–$162,845.75) and yields a
    # learned entry in the known-grades shape.
    job = _listing()
    html = (
        "<html><body><h1>Assistant Principal - High School (Pool Posting)</h1>"
        "<p>Pay Range: Range 9, Grade ADMIN09</p></body></html>"
    )
    outcome = research_posting(job, _cache(), _public_cache(), {}, _page(html))
    assert outcome["resolved"] and outcome["via"] == "grade"
    assert job.pay_grade == "ADMIN09"
    assert job.salary_min == 110844.59 and job.salary_max == 162845.75
    assert job.salary_basis == "schedule"
    learned = outcome["learned"]
    assert learned is not None
    assert learned["district"] == "Cherry Creek School District"
    assert learned["grade"] == "ADMIN09"
    assert learned["title"] == "Assistant Principal - High School (Pool Posting)"
    assert "detail page" in learned["source"]


def test_detail_page_certified_pointer_resolves_to_span():
    job = _listing(title="Instructional Excellence RAiSE Coach (Pool Posting)")
    html = (
        "<html><body><h1>Instructional Excellence RAiSE Coach (Pool Posting)</h1>"
        "<p>Pay Range: Certified/Licensed Salary Schedule</p></body></html>"
    )
    outcome = research_posting(job, _cache(), _public_cache(), {}, _page(html))
    assert outcome["resolved"] and outcome["via"] == "grade"
    assert job.pay_grade == "CERTIFIED"
    assert job.salary_min == 62000 and job.salary_max == 126184


def test_dollars_win_over_grade_on_the_same_page():
    # Both present: the stated dollars are the figure, and the grade is
    # still learned (it resolves) for next run's same-title postings.
    job = _listing()
    html = (
        "<html><body><h1>Assistant Principal - High School (Pool Posting)</h1>"
        "<p>Salary Range: $94,387 - $127,695. "
        "Pay Range: Range 9, Grade ADMIN09</p></body></html>"
    )
    outcome = research_posting(
        job, _cache(), _public_cache(), {}, _page(html))
    assert outcome["resolved"] and outcome["via"] == "stated"
    # The page's own dollars win over the grade, so min/max are the stated
    # dollars, not the Range 9 schedule band.
    assert job.salary_min == 94387.0 and job.salary_max == 127695.0
    assert job.salary_basis == ""
    assert outcome["learned"] is not None
    assert outcome["learned"]["grade"] == "ADMIN09"


def test_no_figure_text_is_blank_but_still_researched():
    # "Commensurate with experience" carries no figure: the posting is
    # blank by the same rule enrichment uses, so it IS researched.
    job = _listing(salary_raw="Commensurate with experience")
    html = (
        "<html><body><h1>Assistant Principal - High School (Pool Posting)</h1>"
        "<p>Pay Range: Range 9, Grade ADMIN09</p></body></html>"
    )
    outcome = research_posting(job, _cache(), _public_cache(), {}, _page(html))
    assert outcome["researched"] and outcome["resolved"]


# ---- known grades (step c) -------------------------------------------------


def test_known_grade_resolves_without_a_fetch():
    job = _listing()
    calls: list = []
    known = {("Cherry Creek School District",
              "Assistant Principal - High School (Pool Posting)"): {
                  "district": "Cherry Creek School District",
                  "grade": "ADMIN09",
                  "source": "learned earlier",
                  "title": "Assistant Principal - High School (Pool Posting)",
              }}
    outcome = research_posting(
        job, _cache(), _public_cache(), known, _page("<html></html>", calls=calls))
    assert outcome["resolved"] and outcome["via"] == "known-grade"
    assert job.salary_min == 110844.59
    assert calls == []  # no fetch when the grade is already known


# ---- learning --------------------------------------------------------------


def test_learned_grade_written_to_known_grades_file(tmp_path):
    known_file = tmp_path / "known_pay_grades.json"
    known_file.write_text(json.dumps({
        "entries": [{
            "district": "Cherry Creek School District",
            "grade": "ADMIN04",
            "source": "hand-written earlier",
            "title": "Assistant Principal - High School (Pool Posting)",
        }],
        "notes": "keep me",
    }, indent=2), encoding="utf-8")
    job = _listing(title="Assistant Principal - Middle School (Pool Posting)")
    html = (
        "<html><body><h1>Assistant Principal - Middle School (Pool Posting)</h1>"
        "<p>Pay Range: Range 9, Grade ADMIN09</p></body></html>"
    )
    stats = research_new_postings(
        [job], schedule_cache=_cache(), public_cache=_public_cache(),
        known_grades={}, fetch_page=_page(html), learn=True,
        known_grades_path=known_file)
    assert stats["learned"] == 1
    data = json.loads(known_file.read_text(encoding="utf-8"))
    assert data["notes"] == "keep me"  # top-level keys preserved
    grades = {(e["district"], e["title"]): e["grade"] for e in data["entries"]}
    assert grades[("Cherry Creek School District",
                   "Assistant Principal - High School (Pool Posting)")] == "ADMIN04"
    assert grades[("Cherry Creek School District",
                   "Assistant Principal - Middle School (Pool Posting)")] == "ADMIN09"


def test_learning_off_writes_nothing(tmp_path):
    # --dry-run: research still resolves, but the file is untouched.
    known_file = tmp_path / "known_pay_grades.json"
    known_file.write_text(json.dumps({"entries": [], "notes": ""}, indent=2),
                          encoding="utf-8")
    job = _listing()
    html = (
        "<html><body><h1>Assistant Principal - High School (Pool Posting)</h1>"
        "<p>Pay Range: Range 9, Grade ADMIN09</p></body></html>"
    )
    stats = research_new_postings(
        [job], schedule_cache=_cache(), public_cache=_public_cache(),
        known_grades={}, fetch_page=_page(html), learn=False,
        known_grades_path=known_file)
    assert stats["resolved"] == 1 and stats["learned"] == 0
    assert json.loads(known_file.read_text(encoding="utf-8"))["entries"] == []


def test_duplicate_titles_learn_once_and_second_resolves_from_memory():
    # Two postings, same (district, title): the first fetches and learns,
    # the second resolves from the in-memory learned grade without a fetch.
    calls: list = []
    html = (
        "<html><body><h1>Assistant Principal - High School (Pool Posting)</h1>"
        "<p>Pay Range: Range 9, Grade ADMIN09</p></body></html>"
    )
    jobs = [_listing(), _listing()]
    stats = research_new_postings(
        jobs, schedule_cache=_cache(), public_cache=_public_cache(),
        known_grades={}, fetch_page=_page(html, calls=calls), learn=False)
    assert stats["resolved"] == 2
    assert stats["by_via"] == {"grade": 1, "known-grade": 1}
    assert len(calls) == 1


# ---- public-only guard -----------------------------------------------------


def test_login_gated_password_page_is_blank_with_reason():
    job = _listing()
    calls: list = []
    html = (
        "<html><body><form action='/login'><input type='text' name='u'>"
        "<input type='password' name='p'></form>"
        "<p>Please sign in to view this job.</p></body></html>"
    )
    outcome = research_posting(
        job, _cache(), _public_cache(), {}, _page(html, calls=calls))
    assert not outcome["resolved"]
    assert outcome["reason"] == REASON_LOGIN_GATED
    assert job.salary_min is None and job.salary_max is None
    assert calls == [job.url]  # exactly one fetch, of the posting's own URL


def test_login_gated_401_is_blank_with_reason():
    job = _listing()
    outcome = research_posting(
        job, _cache(), _public_cache(), {}, _blocked(401))
    assert not outcome["resolved"]
    assert outcome["reason"] == REASON_LOGIN_GATED
    assert job.salary_min is None


def test_login_gated_redirect_to_login_url():
    job = _listing()
    html = "<html><body><p>Sign in</p></body></html>"
    outcome = research_posting(
        job, _cache(), _public_cache(), {},
        _page(html, final_url="https://www.applitrack.com/adams12/onlineapp/login.asp"))
    assert not outcome["resolved"]
    assert outcome["reason"] == REASON_LOGIN_GATED


def test_header_sign_in_link_is_not_a_gate():
    # A "Sign In" link in the header does not make a real job page gated:
    # the title is on the page, so the researcher proceeds to extraction.
    job = _listing()
    html = (
        "<html><body><header><a href='/login'>Sign In</a></header>"
        "<h1>Assistant Principal - High School (Pool Posting)</h1>"
        "<p>Pay Range: Range 9, Grade ADMIN09</p></body></html>"
    )
    outcome = research_posting(job, _cache(), _public_cache(), {}, _page(html))
    assert outcome["resolved"] and outcome["via"] == "grade"


def test_rate_limited_page_is_blank_with_reason():
    job = _listing()

    def fetch(url: str):
        raise DetailFetchRateLimited("429 fetching " + url)

    outcome = research_posting(job, _cache(), _public_cache(), {}, fetch)
    assert not outcome["resolved"]
    assert outcome["reason"] == REASON_RATE_LIMITED


# ---- blank with reason, never a guess --------------------------------------


def test_fetch_failed_is_blank_with_reason():
    job = _listing()

    def fetch(url: str):
        raise DetailFetchFailed("boom")

    outcome = research_posting(job, _cache(), _public_cache(), {}, fetch)
    assert not outcome["resolved"]
    assert outcome["reason"] == REASON_FETCH_FAILED
    assert job.salary_min is None and job.salary_max is None
    assert job.salary_raw == ""


def test_page_with_no_pay_text_is_blank_with_reason_and_no_dollars():
    job = _listing()
    html = (
        "<html><body><h1>Assistant Principal - High School (Pool Posting)</h1>"
        "<p>We are hiring a great leader. Apply now!</p></body></html>"
    )
    outcome = research_posting(job, _cache(), _public_cache(), {}, _page(html))
    assert not outcome["resolved"]
    assert outcome["reason"] == REASON_NO_SALARY_TEXT
    assert job.salary_min is None and job.salary_max is None


def test_grade_without_cached_schedule_is_blank_and_names_the_grade():
    job = _listing()
    html = (
        "<html><body><h1>Assistant Principal - High School (Pool Posting)</h1>"
        "<p>Pay Range: Range 7, Grade ADMIN07</p></body></html>"
    )
    outcome = research_posting(job, _cache(), _public_cache(), {}, _page(html))
    assert not outcome["resolved"]
    assert outcome["reason"] == "grade ADMIN07 found but no schedule cached"
    assert job.salary_min is None  # never a guess from another grade
    assert outcome["learned"] is None  # unresolvable grades are not learned


def test_no_url_is_blank_with_reason():
    job = _listing(url="")
    outcome = research_posting(
        job, _cache(), _public_cache(), {}, _page("<html></html>"))
    assert not outcome["resolved"]
    assert outcome["reason"] == REASON_NO_URL


def test_non_blank_posting_is_not_researched():
    job = _listing(salary_min=100000.0, salary_max=120000.0)
    calls: list = []
    outcome = research_posting(
        job, _cache(), _public_cache(), {}, _page("<html></html>", calls=calls))
    assert outcome["researched"] is False
    assert calls == []


# ---- Illinois public fallback (step e) --------------------------------------


def test_illinois_public_fallback_after_empty_detail_page():
    job = _listing(district="Chicago Public Schools",
                   title="Assistant Principal",
                   url="https://example.invalid/job/cps-ap")
    html = (
        "<html><body><h1>Assistant Principal</h1>"
        "<p>Join our team. No pay information on this page.</p></body></html>"
    )
    outcome = research_posting(job, _cache(), _public_cache(), {}, _page(html))
    assert outcome["resolved"] and outcome["via"] == "public"
    assert job.salary_min == 127629 and job.salary_max == 156815
    assert job.salary_basis == "public-range"


def test_illinois_posting_with_no_public_entry_stays_blank():
    job = _listing(district="Park Ridge-Niles SD 64",
                   title="Assistant Principal",
                   url="https://example.invalid/job/pr-ap")
    html = "<html><body><h1>Assistant Principal</h1><p>No pay here.</p></body></html>"
    outcome = research_posting(job, _cache(), _public_cache(), {}, _page(html))
    assert not outcome["resolved"]
    assert job.salary_min is None


# ---- new-only trigger -------------------------------------------------------


def test_new_only_trigger_skips_stale_and_resolved():
    calls: list = []
    html = (
        "<html><body><h1>Assistant Principal - High School (Pool Posting)</h1>"
        "<p>Pay Range: Range 9, Grade ADMIN09</p></body></html>"
    )
    stale = _listing(title="Assistant Principal - Middle School (Pool Posting)")
    stale.stale_since = "2026-12-01"  # carried forward: never re-researched
    resolved = _listing(salary_min=100000.0, salary_max=120000.0)
    new = _listing()
    stats = research_new_postings(
        [stale, resolved, new], schedule_cache=_cache(),
        public_cache=_public_cache(), known_grades={},
        fetch_page=_page(html, calls=calls), learn=False)
    assert stats["researched"] == 1
    assert stats["resolved"] == 1
    assert len(calls) == 1
    assert calls[0] == new.url


# ---- run summary ------------------------------------------------------------


def test_summary_counts_and_grouped_reasons():
    jobs = [
        _listing(title="Assistant Principal - High School (Pool Posting)"),
        _listing(title="Assistant Principal - Middle School (Pool Posting)"),
        _listing(title="Assistant Principal - Elementary School (Pool Posting)"),
    ]
    stated_html = (
        "<html><body><h1>Assistant Principal - High School (Pool Posting)</h1>"
        "<p>Salary Range: $75,457 - $90,548</p></body></html>"
    )
    gated_html = (
        "<html><body><form><input type='password' name='p'></form>"
        "<p>Please sign in to view this job.</p></body></html>"
    )
    empty_html = "<html><body><h1>Nothing here</h1><p>No pay.</p></body></html>"

    def fetch(url: str):
        if "job/1" in url:
            return stated_html, url
        if "job/2" in url:
            return gated_html, url
        return empty_html, url

    jobs[0].url = "https://example.invalid/job/1"
    jobs[1].url = "https://example.invalid/job/2"
    jobs[2].url = "https://example.invalid/job/3"
    stats = research_new_postings(
        jobs, schedule_cache=_cache(), public_cache=_public_cache(),
        known_grades={}, fetch_page=fetch, learn=False)
    assert stats == {
        "researched": 3, "resolved": 1, "by_via": {"stated": 1}, "blank": 2,
        "reasons": {REASON_LOGIN_GATED: 1, REASON_NO_SALARY_TEXT: 1},
        "learned": 0, "stopped_early": False, "retried": 0,
    }
    assert summarize_research(stats) == (
        "Salary research: 3 new posting(s) researched, 1 resolved to dollars "
        "(1 posting-stated); 2 still blank (1 login-gated, "
        "1 no salary or grade on detail page)."
    )
    assert summarize_research({"researched": 0}) == ""


def test_detail_page_certified_pointer_resolves_district_prefixed_entry():
    # The real Adams 12 case: the detail page says "SEE CERTIFIED SALARY
    # SCHEDULE" and the cache holds ADAMS12-CERTIFIED. The bare pointer
    # must land on the district's own entry, and the grade is learned as
    # the page stated it ("CERTIFIED") — a later run resolves that known
    # grade through the same fallback.
    cache = _cache()
    cache._entries[("adams 12 five star schools", "ADAMS12-CERTIFIED")] = {
        "district": "Adams 12 Five Star Schools",
        "grade": "ADAMS12-CERTIFIED",
        "min": 61000,
        "max": 121391,
        "period": "year",
        "schedule_name": "2026-27 Licensed/Certified Salary Schedule (full span)",
        "school_year": "2026-2027",
        "source_url": "",
        "source_note": "",
    }
    job = JobListing(
        district="Adams 12 Five Star Schools",
        title="Learning Specialist - Special Education",
        url="https://example.invalid/job/adams12",
    )
    html = (
        "<html><body><h1>Learning Specialist - Special Education</h1>"
        "<p>SALARY INFORMATION: SEE CERTIFIED SALARY SCHEDULE</p>"
        "</body></html>"
    )
    outcome = research_posting(job, cache, _public_cache(), {}, _page(html))
    assert outcome["resolved"] and outcome["via"] == "grade"
    assert job.salary_min == 61000 and job.salary_max == 121391
    assert job.salary_basis == "schedule"
    assert outcome["learned"] is not None
    assert outcome["learned"]["grade"] == "CERTIFIED"


# ---- exactly-one rule (Dec 8, 2026): a list page must not lend its figures


def test_list_page_with_two_salary_statements_is_blank_ambiguous():
    # Two postings, each with its own range: the page is not clearly this
    # one posting, so the AP leaves blank instead of taking the first
    # figure (the paraprofessional's $18.50/hr) — the Dec 8 bug.
    job = JobListing(
        district="Adams 12 Five Star Schools",
        title="Assistant Principal - Lincoln High School",
        url="https://example.invalid/job/ap",
    )
    html = (
        "<html><body><h2>Paraprofessional - Special Education</h2>"
        "<p>Salary Range: $18.50 - $22.00 per hour</p>"
        "<h2>Assistant Principal - Lincoln High School</h2>"
        "<p>Salary Range: $95,000 - $120,000 per year</p></body></html>"
    )
    outcome = research_posting(job, _cache(), _public_cache(), {}, _page(html))
    assert not outcome["resolved"]
    assert outcome["reason"] == REASON_AMBIGUOUS_SALARY
    assert outcome["learned"] is None
    assert job.salary_min is None and job.salary_max is None


def test_list_page_with_two_grades_is_blank_ambiguous():
    # Two different grades on one page: neither is attributable to this
    # posting, so nothing resolves and nothing is learned.
    job = _listing()
    html = (
        "<html><body><h1>Assistant Principal - High School (Pool Posting)</h1>"
        "<p>Pay Range: Range 9, Grade ADMIN09</p>"
        "<p>Pay Range: Range 4, Grade ADMIN04</p></body></html>"
    )
    outcome = research_posting(job, _cache(), _public_cache(), {}, _page(html))
    assert not outcome["resolved"]
    assert outcome["reason"] == REASON_AMBIGUOUS_GRADES
    assert outcome["learned"] is None
    assert job.salary_min is None and job.salary_max is None


def test_page_without_posting_title_is_blank():
    # One salary statement, but the page never names this posting's
    # title — it is another posting's page, and its figure is not ours.
    job = JobListing(
        district="Adams 12 Five Star Schools",
        title="Assistant Principal - Lincoln High School",
        url="https://example.invalid/job/ap",
    )
    html = (
        "<html><body><h1>Paraprofessional - Special Education</h1>"
        "<p>Salary Range: $18.50 - $22.00 per hour</p></body></html>"
    )
    outcome = research_posting(job, _cache(), _public_cache(), {}, _page(html))
    assert not outcome["resolved"]
    assert outcome["reason"] == REASON_TITLE_NOT_FOUND
    assert outcome["learned"] is None
    assert job.salary_min is None and job.salary_max is None


def test_list_page_with_one_other_posting_figure_is_blank():
    # The Dec 9 review case the exactly-one rule missed: a list page with
    # ONE salary statement — the paraprofessional's — and this Assistant
    # Principal's title further down. The title is on the page, but not
    # in its heading ("Job Listings"), so the para's pay is not ours.
    job = JobListing(
        district="Adams 12 Five Star Schools",
        title="Assistant Principal - Lincoln High School",
        url="https://example.invalid/job/ap",
    )
    html = (
        "<html><head><title>Job Listings</title></head><body>"
        "<h1>Job Listings</h1>"
        "<div><h2>Paraprofessional - Special Education</h2>"
        "<p>Salary Range: $18.50 - $22.00 per hour</p></div>"
        "<div><h2>Assistant Principal - Lincoln High School</h2>"
        "<p>Location: Lincoln HS</p></div></body></html>"
    )
    outcome = research_posting(job, _cache(), _public_cache(), {}, _page(html))
    assert not outcome["resolved"]
    assert outcome["reason"] == REASON_TITLE_NOT_FOUND
    assert outcome["learned"] is None
    assert job.salary_min is None and job.salary_max is None


def test_title_in_html_title_tag_counts_as_heading():
    # A detail page that names its posting only in <title> is still this
    # posting's page.
    job = _listing()
    html = (
        "<html><head><title>Assistant Principal - High School (Pool Posting)"
        " | Careers</title></head><body><div>Posting details</div>"
        "<p>Salary Range: $75,457 - $90,548</p></body></html>"
    )
    outcome = research_posting(job, _cache(), _public_cache(), {}, _page(html))
    assert outcome["resolved"] and outcome["via"] == "stated"
    assert job.salary_min == 75457.0


def test_title_only_in_body_text_is_blank():
    # Title present only in body text (no <title>, no <h1> naming it):
    # not provably this posting's page, so a missed figure, never a
    # borrowed one.
    job = _listing()
    html = (
        "<html><body><div>Assistant Principal - High School (Pool Posting)</div>"
        "<p>Salary Range: $75,457 - $90,548</p></body></html>"
    )
    outcome = research_posting(job, _cache(), _public_cache(), {}, _page(html))
    assert not outcome["resolved"]
    assert outcome["reason"] == REASON_TITLE_NOT_FOUND
    assert job.salary_min is None


def test_admin_title_with_certified_pointer_is_blank_and_learns_nothing():
    # The Dec 8 second scenario: a list page whose paraprofessional line
    # says "SEE CERTIFIED SALARY SCHEDULE" must not hand an Assistant
    # Principal the Adams 12 teacher span ($61,000–$121,391), and must
    # not learn CERTIFIED for that AP title. A teacher title on the same
    # page still resolves (test_detail_page_certified_pointer_* above).
    cache = _cache()
    cache._entries[("adams 12 five star schools", "ADAMS12-CERTIFIED")] = {
        "district": "Adams 12 Five Star Schools",
        "grade": "ADAMS12-CERTIFIED",
        "min": 61000,
        "max": 121391,
        "period": "year",
        "schedule_name": "2026-27 Licensed/Certified Salary Schedule (full span)",
        "school_year": "2026-2027",
        "source_url": "",
        "source_note": "",
    }
    job = JobListing(
        district="Adams 12 Five Star Schools",
        title="Assistant Principal - Lincoln High School",
        url="https://example.invalid/job/ap",
    )
    html = (
        "<html><body><h2>Paraprofessional - Special Education</h2>"
        "<p>SALARY INFORMATION: SEE CERTIFIED SALARY SCHEDULE</p>"
        "<h2>Assistant Principal - Lincoln High School</h2>"
        "<p>Apply now.</p></body></html>"
    )
    outcome = research_posting(job, cache, _public_cache(), {}, _page(html))
    assert not outcome["resolved"]
    assert outcome["learned"] is None
    assert job.salary_min is None and job.salary_max is None


# ---- transient retries (Dec 9, 2026): a one-time failure must not blank a posting forever


def _previous_run(tmp_path, records):
    path = tmp_path / "latest.json"
    path.write_text(json.dumps({
        "target_matches": records, "other_leadership": [],
    }), encoding="utf-8")
    return path


def test_transient_retry_jobs_retries_only_transient_blanks(tmp_path):
    url = "https://example.invalid/job/1"
    previous = _previous_run(tmp_path, [
        {"district": "Cherry Creek School District",
         "title": "Assistant Principal - High School (Pool Posting)",
         "url": url, "salary": None, "salary_min": None,
         "salary_blank_reason": REASON_FETCH_FAILED},
        {"district": "Cherry Creek School District",
         "title": "Assistant Principal - Middle School (Pool Posting)",
         "url": "https://example.invalid/job/2", "salary": None,
         "salary_min": None,
         "salary_blank_reason": REASON_NO_SALARY_TEXT},
        {"district": "Cherry Creek School District",
         "title": "Assistant Principal - Elementary School (Pool Posting)",
         "url": "https://example.invalid/job/3", "salary": "$100,000",
         "salary_min": 100000.0,
         "salary_blank_reason": REASON_RATE_LIMITED},
    ])
    carried = _listing(url=url)
    no_pay_text = _listing(
        title="Assistant Principal - Middle School (Pool Posting)",
        url="https://example.invalid/job/2")
    resolved = _listing(
        title="Assistant Principal - Elementary School (Pool Posting)",
        url="https://example.invalid/job/3",
        salary_min=100000.0, salary_max=120000.0)
    # Only the fetch-failed posting is retried: the no-pay-text posting
    # would give the same answer, and the resolved one needs nothing.
    assert transient_retry_jobs(
        [carried, no_pay_text, resolved], [], previous) == [carried]


def test_transient_retry_jobs_skips_new_stale_and_missing_previous(tmp_path):
    url = "https://example.invalid/job/1"
    previous = _previous_run(tmp_path, [
        {"district": "Cherry Creek School District",
         "title": "Assistant Principal - High School (Pool Posting)",
         "url": url, "salary": None, "salary_min": None,
         "salary_blank_reason": REASON_RATE_LIMITED},
    ])
    carried = _listing(url=url)
    new = _listing(url=url)
    stale = _listing(url=url)
    stale.stale_since = "2026-12-01"
    # New jobs are researched as new, not as retries; stale postings are
    # never re-researched; a missing previous run means no retries.
    assert transient_retry_jobs([carried], [new], previous) == [carried]
    assert transient_retry_jobs([carried], [carried], previous) == []
    assert transient_retry_jobs([stale], [], previous) == []
    assert transient_retry_jobs(
        [carried], [], tmp_path / "no-such-file.json") == []


def test_budget_spent_marks_remaining_jobs_for_retry():
    # The research phase runs out of time on the second posting: the
    # second and third postings stay uncounted but carry the budget
    # reason, so the next run retries them.
    jobs = [
        _listing(title="Assistant Principal - High School (Pool Posting)"),
        _listing(title="Assistant Principal - Middle School (Pool Posting)"),
        _listing(title="Assistant Principal - Elementary School (Pool Posting)"),
    ]
    jobs[0].url = "https://example.invalid/job/1"
    jobs[1].url = "https://example.invalid/job/2"
    jobs[2].url = "https://example.invalid/job/3"
    stated_html = (
        "<html><body><h1>Assistant Principal - High School (Pool Posting)</h1>"
        "<p>Salary Range: $75,457 - $90,548</p></body></html>"
    )

    def fetch(url: str):
        if "job/1" in url:
            return stated_html, url
        raise ResearchBudgetSpent("budget spent")

    stats = research_new_postings(
        jobs, schedule_cache=_cache(), public_cache=_public_cache(),
        known_grades={}, fetch_page=fetch, learn=False)
    assert stats["stopped_early"] is True
    assert stats["researched"] == 1
    assert jobs[1].salary_blank_reason == REASON_BUDGET_SPENT
    assert jobs[2].salary_blank_reason == REASON_BUDGET_SPENT


def test_retried_count_appears_in_stats_and_summary():
    job = _listing()
    html = (
        "<html><body><h1>Assistant Principal - High School (Pool Posting)</h1>"
        "<p>Pay Range: Range 9, Grade ADMIN09</p></body></html>"
    )
    stats = research_new_postings(
        [job], schedule_cache=_cache(), public_cache=_public_cache(),
        known_grades={}, fetch_page=_page(html), learn=False, retried=1)
    assert stats["retried"] == 1
    assert stats["researched"] == 1
    summary = summarize_research(stats)
    # The one researched posting was a retry, not a new posting — the
    # summary says so instead of calling it new.
    assert "(0 new, 1 retried)" in summary

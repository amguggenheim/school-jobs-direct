"""Pay-grade salary resolution: parsing, signals, cache lookup, enrichment.

Fixtures are inline (a small hand-built cache), never the live web: the
suite blocks network. Real schedule figures used here are the verified
ones from data/salary_schedules.json, quoted in the test names so a
stale-cache edit fails loudly.
"""

from __future__ import annotations

from jobsweep.export import make_record
from jobsweep.filters import classify_role
from jobsweep.render import RunMeta, format_salary
from jobsweep.salary_lookup import (
    BASIS_PUBLIC_AVERAGE,
    BASIS_PUBLIC_RANGE,
    BASIS_SCHEDULE,
    SIGNAL_ADMIN,
    SIGNAL_CERTIFIED,
    SIGNAL_CLASSIFIED,
    SIGNAL_SUPPORT,
    SIGNAL_UNKNOWN,
    PublicSalaryCache,
    SalaryCache,
    apply_resolution,
    cache_status,
    display_marker_for_basis,
    enrich_jobs,
    enrich_listing,
    extract_pay_grade,
    grade_signal,
    grade_signal_for,
    has_dollars,
    resolve,
    resolve_chain,
    resolve_public,
    role_key_for_title,
    school_year_for_date,
    title_salary_class,
)
from jobsweep.target import resolve_verdict
from storage.models import JobListing

_FIXTURE_SCHEDULES = {
    "schedules": [
        {
            "district": "Cherry Creek School District",
            "grade": "ADMIN04",
            "min": 99687.07,
            "midpoint": 123070.46,
            "max": 146453.85,
            "period": "year",
            "schedule_name": "2026-2027 Administrators Salary Schedule",
            "school_year": "2026-2027",
            "source_url": "https://salaryschedule.org/colorado/cherry-creek/administrators-salary-schedule/",
            "source_note": "Range 4 — High School Assistant Principal.",
        },
        {
            "district": "Cherry Creek School District",
            "grade": "ESP08",
            "min": 21.86,
            "midpoint": 26.99,
            "max": 32.12,
            "period": "hour",
            "schedule_name": "2026-2027 ESP Wage Schedule",
            "school_year": "2026-2027",
            "source_url": "https://salaryschedule.org/colorado/cherry-creek/administrators-salary-schedule/",
            "source_note": "Range 8 — Before and After School Assistant Director.",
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
        {
            "district": "Aurora Public Schools",
            "grade": "AURORA-EDUCATOR",
            "min": 61805,
            "midpoint": None,
            "max": 127750,
            "period": "year",
            "schedule_name": "Educator Salary Schedule, Appendix A",
            "school_year": "2026-2027",
            "source_url": "https://auroraea.org/",
            "source_note": "Full Appendix A span.",
        },
    ],
    "version": 1,
}


def _cache() -> SalaryCache:
    cache = SalaryCache()
    for row in _FIXTURE_SCHEDULES["schedules"]:
        cache._entries[(row["district"].casefold(), row["grade"].upper())] = dict(row)
    return cache


def _listing(**kwargs) -> JobListing:
    kwargs.setdefault("district", "Cherry Creek School District")
    kwargs.setdefault("title", "Assistant Principal - High School (Pool Posting)")
    kwargs.setdefault("url", "https://example.invalid/job/1")
    return JobListing(**kwargs)


# ---- grade parsing --------------------------------------------------------


def test_extract_pay_grade_ccsd_range_and_grade():
    # The grade governs, not the Oracle "Range" field: a live Middle
    # School AP posting shows Range 2 with Grade ADMIN03, and the official
    # schedule puts a Middle School AP on Range 3.
    assert extract_pay_grade("Pay Range: Range 2, Grade ADMIN03") == "ADMIN03"
    assert extract_pay_grade("Pay Range: Range 9, Grade ADMIN09") == "ADMIN09"
    assert extract_pay_grade("Pay Range: Range 4, Grade ADMIN04") == "ADMIN04"


def test_extract_pay_grade_aurora_apt_spelling():
    # Aurora postings write APT; the schedule is ATP. Both spellings land
    # on the same canonical grade.
    assert extract_pay_grade("Salary Range: APT 3") == "ATP 3"
    assert extract_pay_grade("ATP 3") == "ATP 3"


def test_extract_pay_grade_adams14_and_esp():
    assert extract_pay_grade("PAY GRADE: ADM-04") == "ADM-04"
    assert extract_pay_grade("ADM04") == "ADM-04"
    assert extract_pay_grade("Grade ESP08") == "ESP08"
    assert extract_pay_grade("Range 11, Grade ESP11") == "ESP11"


def test_extract_pay_grade_certified_and_classified():
    assert extract_pay_grade("Pay Range: Certified/Licensed Salary Schedule") == "CERTIFIED"
    assert extract_pay_grade("STARTING SALARY: Grade 4, $19.41/hour") == "CLASSIFIED"
    assert extract_pay_grade("No pay information here") is None
    assert extract_pay_grade("") is None
    assert extract_pay_grade(None) is None


# ---- signals --------------------------------------------------------------


def test_grade_signal_admin_support_certified_classified():
    assert grade_signal("ADMIN09") == SIGNAL_ADMIN
    assert grade_signal("ATP 3") == SIGNAL_ADMIN
    assert grade_signal("APT 3") == SIGNAL_ADMIN
    assert grade_signal("ADM-04") == SIGNAL_ADMIN
    assert grade_signal("ADM04") == SIGNAL_ADMIN  # hyphen optional, per filter
    assert grade_signal("Range 9, Grade ADMIN09") == SIGNAL_ADMIN
    assert grade_signal("ESP08") == SIGNAL_SUPPORT
    assert grade_signal("ESP11") == SIGNAL_SUPPORT
    assert grade_signal("CERTIFIED") == SIGNAL_CERTIFIED
    assert grade_signal("CLASSIFIED") == SIGNAL_CLASSIFIED
    assert grade_signal(None) == SIGNAL_UNKNOWN
    assert grade_signal("") == SIGNAL_UNKNOWN


def test_grade_signal_for_reads_enriched_fields_and_falls_back_to_text():
    enriched = _listing()
    enriched.pay_grade = "ADMIN04"
    enriched.pay_grade_signal = SIGNAL_ADMIN
    assert grade_signal_for(enriched) == SIGNAL_ADMIN

    unenriched = _listing(description_snippet="Pay Range: Range 4, Grade ADMIN04")
    assert grade_signal_for(unenriched) == SIGNAL_ADMIN

    blank = _listing(description_snippet="No pay info")
    assert grade_signal_for(blank) == SIGNAL_UNKNOWN

    as_dict = {"pay_grade": "ESP08", "pay_grade_signal": SIGNAL_SUPPORT}
    assert grade_signal_for(as_dict) == SIGNAL_SUPPORT


# ---- resolution -----------------------------------------------------------


def test_resolve_admin04_returns_published_range_with_source():
    resolution = resolve("Cherry Creek School District", "ADMIN04", _cache())
    assert resolution is not None
    assert resolution.min == 99687.07
    assert resolution.max == 146453.85
    assert resolution.period == "year"
    assert resolution.display() == "$99,687–$146,454"
    assert "2026-2027 Administrators Salary Schedule" in resolution.source
    assert "salaryschedule.org" in resolution.source


def test_resolve_hourly_esp_keeps_unit_and_never_annualises():
    resolution = resolve("Cherry Creek School District", "ESP08", _cache())
    assert resolution is not None
    assert resolution.display() == "$21.86–$32.12/hr"
    assert resolution.period == "hour"


def test_resolve_apt_spelling_matches_atp_cache_entry():
    resolution = resolve("Aurora Public Schools", "APT 3", _cache())
    assert resolution is not None
    assert resolution.min == 94387
    assert resolution.max == 127695


def test_resolve_adm_spelling_without_hyphen_matches_cache():
    resolution = resolve("Adams County 14", "ADM04", _cache())
    assert resolution is None  # fixture cache has no Adams 14 entry
    real = SalaryCache.load()
    assert resolve("Adams County 14", "ADM04", real) is not None
    assert resolve("Adams County 14", "ADM04", real).min == 91000


def test_resolve_unknown_grade_or_district_is_none_not_a_guess():
    cache = _cache()
    assert resolve("Cherry Creek School District", "ADMIN99", cache) is None
    assert resolve("Nowhere Unified", "ADMIN04", cache) is None
    assert resolve("Cherry Creek School District", None, cache) is None
    assert resolve("Cherry Creek School District", "CLASSIFIED", cache) is None


def _adams12_certified_cache() -> SalaryCache:
    # Adams 12 caches its certified span under a district-prefixed grade,
    # the way the real cache does; a posting only ever says "SEE CERTIFIED
    # SALARY SCHEDULE", which parses to the bare CERTIFIED pointer.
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
    return cache


def test_resolve_certified_pointer_matches_district_prefixed_entry():
    cache = _adams12_certified_cache()
    # Teacher-scale title: the bare pointer falls back to the district's
    # own certified entry (see the teacher-only gate below).
    resolution = resolve(
        "Adams 12 Five Star Schools", "CERTIFIED", cache,
        title="Learning Specialist - Special Education")
    assert resolution is not None
    assert resolution.min == 61000 and resolution.max == 121391
    assert resolution.basis == BASIS_SCHEDULE
    # No certified entry cached for this district: blank, not a guess,
    # and never another district's certified span.
    assert resolve("Boulder Valley School District", "CERTIFIED", cache) is None
    assert resolve("Nowhere Unified", "CERTIFIED", cache) is None


def test_resolve_certified_pointer_ambiguous_is_none_not_a_guess():
    cache = _adams12_certified_cache()
    cache._entries[("adams 12 five star schools", "ADAMS12-LICENSED")] = {
        "district": "Adams 12 Five Star Schools",
        "grade": "ADAMS12-LICENSED",
        "min": 61000,
        "max": 121391,
        "period": "year",
        "schedule_name": "2026-27 Licensed/Certified Salary Schedule (full span)",
        "school_year": "2026-2027",
        "source_url": "",
        "source_note": "",
    }
    # Two certified/licensed entries for one district: the pointer is
    # ambiguous, so it resolves to nothing rather than picking one.
    # (Teacher title, so the gate lets the fallback run — the ambiguity
    # itself is what returns None here, not the gate.)
    assert resolve(
        "Adams 12 Five Star Schools", "CERTIFIED", cache,
        title="Learning Specialist - Special Education") is None


def test_real_cache_covers_the_grades_the_dec_7_run_needed():
    cache = SalaryCache.load()
    assert len(cache) >= 20
    assert resolve("Cherry Creek School District", "ADMIN02", cache) is not None
    assert resolve("Cherry Creek School District", "ADMIN03", cache) is not None
    assert resolve("Cherry Creek School District", "ADMIN04", cache) is not None
    assert resolve("Cherry Creek School District", "ADMIN09", cache) is not None
    assert resolve("Cherry Creek School District", "ESP08", cache) is not None
    assert resolve("Cherry Creek School District", "ESP11", cache) is not None
    # The bare CERTIFIED pointer lands on the district's own certified
    # entry — for teacher-scale titles only (see the gate tests below).
    teacher = "Learning Specialist - Special Education"
    assert resolve(
        "Cherry Creek School District", "CERTIFIED", cache, title=teacher
    ) is not None
    assert resolve("Aurora Public Schools", "ATP 3", cache) is not None
    assert resolve("Adams County 14", "ADM-04", cache) is not None
    # The bare CERTIFIED pointer lands on Adams 12's own prefixed entry.
    adams12 = resolve("Adams 12 Five Star Schools", "CERTIFIED", cache,
                      title=teacher)
    assert adams12 is not None
    assert adams12.min == 61000 and adams12.max == 121391
    bvsd = resolve("Boulder Valley School District", "CERTIFIED", cache,
                   title=teacher)
    assert bvsd is not None
    assert bvsd.min == 63075 and bvsd.max == 140381


def test_resolve_certified_pointer_is_teacher_only():
    # Dec 8, 2026: the bare certified-schedule pointer never hands an
    # administrator the teacher span — a list page borrowing another
    # posting's "SEE CERTIFIED SALARY SCHEDULE" line must leave an AP
    # blank, not resolve it to $61,000–$121,391. Same for an unclassified
    # title (Dean of Students) and for no title at all.
    cache = _adams12_certified_cache()
    assert resolve(
        "Adams 12 Five Star Schools", "CERTIFIED", cache,
        title="Assistant Principal - Lincoln High School") is None
    assert resolve(
        "Adams 12 Five Star Schools", "CERTIFIED", cache,
        title="Director of Literacy") is None
    assert resolve(
        "Adams 12 Five Star Schools", "CERTIFIED", cache,
        title="Coordinator - SPED") is None
    assert resolve(
        "Adams 12 Five Star Schools", "CERTIFIED", cache,
        title="ESL Coordinator - Lincoln HS") is None
    assert resolve(
        "Adams 12 Five Star Schools", "CERTIFIED", cache,
        title="Dean of Students") is None
    assert resolve("Adams 12 Five Star Schools", "CERTIFIED", cache) is None
    assert resolve(
        "Adams 12 Five Star Schools", "CERTIFIED", cache,
        title="TOSA - Assistant Principal") is None
    # Teacher-scale titles still resolve (verified classes).
    assert resolve(
        "Adams 12 Five Star Schools", "CERTIFIED", cache,
        title="Instructional Coach") is not None
    assert resolve(
        "Adams 12 Five Star Schools", "CERTIFIED", cache,
        title="Learning Specialist - Special Education") is not None


# ---- enrichment -----------------------------------------------------------


def test_enrich_listing_resolves_grade_and_records_source():
    job = _listing(description_snippet="Pay Range: Range 4, Grade ADMIN04")
    stats = enrich_listing(job, _cache())
    assert stats == {"graded": True, "resolved": True, "basis": "schedule"}
    assert job.pay_grade == "ADMIN04"
    assert job.pay_grade_signal == SIGNAL_ADMIN
    assert job.salary_min == 99687.07
    assert job.salary_max == 146453.85
    assert job.salary_period == "year"
    assert "2026-2027 Administrators Salary Schedule" in job.salary_source
    assert job.salary_basis == "schedule"


def test_enrich_listing_never_overwrites_a_posting_stated_figure():
    job = _listing(
        description_snippet="PAY GRADE: ADM-04",
        salary_raw="Compensation for this position is $91,000 to $130,000",
        salary_min=91000.0,
        salary_max=130000.0,
    )
    stats = enrich_listing(job, _cache())
    assert stats["graded"] is True
    assert stats["resolved"] is False
    assert stats["basis"] == ""
    assert job.salary_min == 91000.0
    assert job.salary_max == 130000.0
    assert job.salary_source == ""


def test_enrich_listing_unresolvable_leaves_posting_untouched():
    job = _listing(description_snippet="No pay information")
    stats = enrich_listing(job, _cache())
    assert stats == {"graded": False, "resolved": False, "basis": ""}
    assert job.pay_grade == ""
    assert job.pay_grade_signal == SIGNAL_UNKNOWN
    assert job.salary_min is None
    assert job.salary_max is None
    assert job.salary_source == ""


def test_enrich_listing_works_on_plain_dicts_too():
    job = {
        "district": "Aurora Public Schools",
        "title": "Athletic Director",
        "salary_raw": "Salary Range: APT 3",
        "description_snippet": "",
        "location": "",
    }
    stats = enrich_listing(job, _cache())
    assert stats == {"graded": True, "resolved": True, "basis": "schedule"}
    assert job["pay_grade"] == "ATP 3"
    assert job["salary_min"] == 94387
    assert job["salary_max"] == 127695


def test_enrich_jobs_counts_and_never_raises():
    jobs = [
        _listing(description_snippet="Pay Range: Range 4, Grade ADMIN04"),
        _listing(title="DEAN OF CULTURE", description_snippet="No pay info"),
    ]
    stats = enrich_jobs(jobs, _cache())
    assert stats == {"graded": 1, "resolved": 1, "public_resolved": 0, "total": 2}
    assert enrich_jobs([], _cache()) == {"graded": 0, "resolved": 0,
                                         "public_resolved": 0, "total": 0}


# ---- the missing-dollars rule ---------------------------------------------
#
# A posting with no dollar figure must never count against it in
# filtering. Classification is title-only; enrichment only adds
# information. These tests lock that in from both sides.


def test_missing_dollars_never_changes_a_filter_verdict():
    title = "Assistant Principal - High School (Pool Posting)"
    verdict_without_salary = resolve_verdict(title, rescue=True)
    job = _listing(title=title, description_snippet="No pay info")
    enrich_listing(job, _cache())
    verdict_after_enrichment = resolve_verdict(job.title, rescue=True)
    assert verdict_without_salary == verdict_after_enrichment
    assert verdict_after_enrichment["keep"] is True


def test_admin_grade_posting_with_no_dollars_still_classifies_by_title():
    verdict = classify_role("Dean of Students")
    assert verdict["keep"] is True


# ---- records and display --------------------------------------------------


def test_make_record_carries_grade_source_and_resolved_display():
    job = _listing(description_snippet="Pay Range: Range 4, Grade ADMIN04")
    enrich_listing(job, _cache())
    rec = make_record(
        job, {"bucket": "target", "reason": "assistant principal"},
        "in", True, "assistant principal", RunMeta(), family="ap",
    )
    assert rec["pay_grade"] == "ADMIN04"
    assert rec["salary_min"] == 99687.07
    assert rec["salary_max"] == 146453.85
    assert rec["salary_resolved"] is True
    assert "2026-2027 Administrators Salary Schedule" in (rec["salary_source"] or "")
    assert rec["salary"] == "$99,687–$146,454 · schedule"


def test_make_record_keeps_posting_stated_text_verbatim():
    job = _listing(
        salary_raw="Compensation for this position is $91,000 to $130,000",
        salary_min=91000.0,
        salary_max=130000.0,
    )
    rec = make_record(
        job, {"bucket": "target", "reason": "x"}, "in", True, "x", RunMeta(),
    )
    assert rec["salary"] == "Compensation for this position is $91,000 to $130,000"
    assert rec["salary_resolved"] is False


def test_format_salary_marks_schedule_resolved_figures():
    job = _listing(description_snippet="Pay Range: Range 4, Grade ADMIN04")
    enrich_listing(job, _cache())
    assert format_salary(job) == "($99,687–$146,454 · schedule)"

    stated = _listing(salary_min=91000.0, salary_max=130000.0)
    assert format_salary(stated) == "($91,000–$130,000)"

    blank = _listing()
    assert format_salary(blank) == ""


# ---- Illinois public salaries ---------------------------------------------
#
# Same-district only, always: a range or average cached for one district
# must never resolve for another district's posting, and never for a
# statewide or regional figure (there is no such entry anywhere).

_FIXTURE_PUBLIC = {
    "data_year": "2024-2025",
    "refreshed_on": "2026-12-07",
    "refresh_due": "2027-08-01",
    "entries": [
        {
            "district": "Chicago Public Schools",
            "kind": "district_average",
            "admin_average": 131785,
            "teacher_average": 88269,
            "data_year": "2024-2025",
            "source_name": "ISBE 2025 Illinois Report Card (SY 2024-25)",
            "source_url": "https://www.districtfacts.com/il/payroll/chicago-public-schools-dist-299/",
            "source_note": "",
        },
        {
            "district": "New Trier HSD 203",
            "kind": "district_average",
            "admin_average": 200839,
            "teacher_average": 141632,
            "data_year": "2024-2025",
            "source_name": "ISBE 2025 Illinois Report Card (SY 2024-25)",
            "source_url": "https://example.invalid/new-trier",
            "source_note": "",
        },
    ],
    "role_ranges": [
        {
            "district": "Chicago Public Schools",
            "role_key": "assistant_principal",
            "role_label": "Assistant Principal",
            "min": 127629,
            "max": 156815,
            "period": "year",
            "data_year": "2026-2027",
            "source_name": "Chicago Public Schools job posting (Taleo)",
            "source_url": "https://example.invalid/cps-ap",
            "source_note": "",
        },
    ],
}


def _public_cache() -> PublicSalaryCache:
    cache = PublicSalaryCache()
    for row in _FIXTURE_PUBLIC["role_ranges"]:
        cache._role_ranges[(row["district"].casefold(), row["role_key"])] = dict(row)
    for row in _FIXTURE_PUBLIC["entries"]:
        cache._district_averages[row["district"].casefold()] = dict(row)
    cache.data_year = _FIXTURE_PUBLIC["data_year"]
    cache.refresh_due = _FIXTURE_PUBLIC["refresh_due"]
    return cache


def test_role_key_for_title():
    assert role_key_for_title("Assistant Principal") == "assistant_principal"
    assert role_key_for_title("Anticipated Temporary Assistant Principal (Spanish bilingual)") == "assistant_principal"
    assert role_key_for_title("Instructional Support Leader, Network 4") == "instructional_support_leader"
    assert role_key_for_title("Director, Case Coordination & Support") == "director_case_coordination"
    assert role_key_for_title("EL Program Specialist") is None
    assert role_key_for_title("Literacy Coach") is None
    assert role_key_for_title("") is None
    assert role_key_for_title(None) is None


def test_title_salary_class():
    assert title_salary_class("Assistant Principal") == "admin"
    assert title_salary_class("Special Education Coordinator") == "admin"
    assert title_salary_class("Director, ERP Portfolio Management") == "admin"
    assert title_salary_class("Network School Support Administrator") == "admin"
    assert title_salary_class("Climate Team Officer") == "admin"
    assert title_salary_class("Literacy Coach") == "teacher"
    assert title_salary_class("EL Program Specialist") == "teacher"
    assert title_salary_class("Reading Interventionist Teacher") == "teacher"
    assert title_salary_class("Special Education Department Chairperson") == "teacher"
    assert title_salary_class("Hourly Pre-K Support BILINGUAL") is None
    assert title_salary_class("Dean of Students") is None  # unclassified on purpose
    assert title_salary_class("3rd Grade - TAT (ELA)") is None
    assert title_salary_class("") is None


def test_resolve_public_role_range_is_the_districts_own():
    resolution = resolve_public(
        "Chicago Public Schools", "Assistant Principal", _public_cache())
    assert resolution is not None
    assert resolution.min == 127629
    assert resolution.max == 156815
    assert resolution.basis == BASIS_PUBLIC_RANGE
    assert resolution.display() == "$127,629–$156,815"
    assert "Chicago Public Schools job posting" in resolution.source


def test_resolve_public_district_average_by_title_class():
    cache = _public_cache()
    admin = resolve_public(cache and "Chicago Public Schools",
                           "Special Education Coordinator", cache)
    assert admin is not None
    assert admin.basis == BASIS_PUBLIC_AVERAGE
    assert admin.average == 131785
    assert admin.display() == "avg $131,785"
    assert "ISBE 2025 Illinois Report Card" in admin.source

    teacher = resolve_public("Chicago Public Schools", "Literacy Coach", cache)
    assert teacher is not None
    assert teacher.average == 88269
    assert teacher.display() == "avg $88,269"


def test_resolve_public_never_borrows_another_districts_numbers():
    cache = _public_cache()
    # New Trier's Assistant Principal gets NEW TRIER's own average — never
    # CPS's role range. The district's own tier-2 average is allowed; the
    # other district's range is not.
    new_trier_ap = resolve_public("New Trier HSD 203", "Assistant Principal", cache)
    assert new_trier_ap is not None
    assert new_trier_ap.basis == BASIS_PUBLIC_AVERAGE
    assert new_trier_ap.average == 200839
    assert new_trier_ap.min != 127629  # not CPS's range
    # New Trier's averages must not resolve for a CPS posting.
    assert resolve_public("Chicago Public Schools", "Assistant Principal",
                          PublicSalaryCache(role_ranges={}, district_averages={
                              "new trier hsd 203": {
                                  "district": "New Trier HSD 203",
                                  "admin_average": 200839, "teacher_average": 141632,
                                  "data_year": "2024-2025",
                                  "source_name": "ISBE", "source_url": "", "source_note": "",
                              }})) is None
    # Unknown district, unknown role class, hourly title: all blank.
    assert resolve_public("Nowhere USD", "Assistant Principal", cache) is None
    assert resolve_public("Chicago Public Schools", "Hourly Pre-K Support BILINGUAL", cache) is None
    assert resolve_public("Chicago Public Schools", "Dean of Students", cache) is None


def test_real_public_cache_covers_the_dec_7_illinois_districts():
    cache = PublicSalaryCache.load()
    assert len(cache.districts()) == 12
    for district in ("Chicago Public Schools", "New Trier HSD 203",
                     "Stevenson HSD 125", "Community HSD 128",
                     "Township HSD 214", "Niles Township HSD 219",
                     "Winnetka SD 36", "Northbrook SD 28",
                     "Evanston/Skokie CCSD 65", "Aptakisic-Tripp CCSD 102",
                     "Park Ridge-Niles SD 64", "Skokie SD 73-5"):
        assert cache.district_average(district) is not None, district
    # The one district with no verified same-district figure stays out.
    for district in ("Diamond Lake SD 76",):
        assert cache.district_average(district) is None, district
    assert resolve_public("Chicago Public Schools", "Assistant Principal", cache) is not None
    assert resolve_public("Chicago Public Schools", "Instructional Support Leader", cache) is not None
    assert resolve_public("Chicago Public Schools", "Director, Case Coordination & Support", cache) is not None


def test_enrich_listing_prefers_schedule_over_public_and_public_over_blank():
    schedule_cache = _cache()
    public_cache = _public_cache()
    # A graded Colorado posting resolves from the schedule, not the public cache.
    graded_job = _listing(description_snippet="Pay Range: Range 4, Grade ADMIN04")
    stats = enrich_listing(graded_job, schedule_cache, public_cache)
    assert stats["basis"] == BASIS_SCHEDULE
    # An Illinois posting with no grade resolves from its own district's data.
    illinois_job = _listing(district="Chicago Public Schools",
                            title="Assistant Principal",
                            description_snippet="No pay information")
    stats = enrich_listing(illinois_job, schedule_cache, public_cache)
    assert stats == {"graded": False, "resolved": True, "basis": BASIS_PUBLIC_RANGE}
    assert illinois_job.salary_min == 127629
    assert illinois_job.salary_basis == BASIS_PUBLIC_RANGE
    # A posting from a district with no public entry stays blank.
    blank_job = _listing(district="Park Ridge-Niles SD 64",
                         title="Literacy Coach",
                         description_snippet="No pay information")
    stats = enrich_listing(blank_job, schedule_cache, public_cache)
    assert stats == {"graded": False, "resolved": False, "basis": ""}
    assert blank_job.salary_min is None


def test_enrich_jobs_counts_public_resolutions_separately():
    jobs = [
        _listing(district="Chicago Public Schools", title="Assistant Principal"),
        _listing(district="Chicago Public Schools", title="Literacy Coach"),
        _listing(district="Park Ridge-Niles SD 64", title="Literacy Coach"),
    ]
    stats = enrich_jobs(jobs, _cache(), _public_cache())
    assert stats == {"graded": 0, "resolved": 2, "public_resolved": 2, "total": 3}


def test_display_markers_by_basis():
    assert display_marker_for_basis(BASIS_SCHEDULE) == " · schedule"
    assert display_marker_for_basis(BASIS_PUBLIC_RANGE) == " · public data"
    assert display_marker_for_basis(BASIS_PUBLIC_AVERAGE) == " · district avg"
    assert display_marker_for_basis("") == ""
    assert display_marker_for_basis(None) == ""


def test_make_record_and_format_salary_mark_public_figures():
    job = _listing(district="Chicago Public Schools", title="Assistant Principal")
    enrich_listing(job, _cache(), _public_cache())
    record = make_record(job, {"bucket": "target", "reason": "assistant principal"},
                         "in", True, "assistant principal", RunMeta(), family="ap")
    assert record["salary"] == "$127,629–$156,815 · public data"
    assert record["salary_basis"] == BASIS_PUBLIC_RANGE
    assert record["salary_resolved"] is True
    assert format_salary(job) == "($127,629–$156,815 · public data)"

    average_job = _listing(district="Chicago Public Schools",
                           title="Special Education Coordinator")
    enrich_listing(average_job, _cache(), _public_cache())
    average_record = make_record(
        average_job, {"bucket": "other", "reason": "x"}, "in", False, "x", RunMeta())
    assert average_record["salary"] == "avg $131,785 · district avg"
    assert average_record["salary_basis"] == BASIS_PUBLIC_AVERAGE
    assert format_salary(average_job) == "(avg $131,785 · district avg)"


# ---- annual refresh -------------------------------------------------------


def test_school_year_for_date():
    from datetime import date

    assert school_year_for_date(date(2026, 12, 7)) == "2026-2027"
    assert school_year_for_date(date(2027, 5, 31)) == "2026-2027"
    assert school_year_for_date(date(2027, 7, 1)) == "2027-2028"
    assert school_year_for_date(date(2027, 8, 15)) == "2027-2028"


def test_cache_status_reports_current_and_stale():
    from datetime import date

    current = cache_status(date(2026, 12, 7))
    assert len(current) == 2
    assert all(status["stale"] is False for status in current)
    assert current[0]["data_year"] == "2026-2027"
    assert current[1]["data_year"] == "2024-2025"

    stale = cache_status(date(2027, 8, 2))
    assert all(status["stale"] is True for status in stale)


# ---- known-grade lookup in enrichment (Dec 9, 2026) ------------------------


def test_enrich_listing_resolves_known_grade_before_classification():
    # A blank posting with no grade in its text, but a grade learned for
    # this (district, title): enrichment resolves it now, before
    # classification, so the grade can feed the filter the first time
    # the posting is seen — not only if it is re-posted as brand-new.
    job = _listing()
    known = {("Cherry Creek School District",
              "Assistant Principal - High School (Pool Posting)"): {
                  "district": "Cherry Creek School District",
                  "grade": "ADMIN04",
                  "source": "learned earlier",
                  "title": "Assistant Principal - High School (Pool Posting)",
              }}
    stats = enrich_listing(job, _cache(), _public_cache(), known)
    assert stats == {"graded": True, "resolved": True, "basis": "schedule"}
    assert job.pay_grade == "ADMIN04"
    assert job.pay_grade_signal == SIGNAL_ADMIN
    assert job.salary_min == 99687.07 and job.salary_max == 146453.85


def test_enrich_listing_known_grade_not_used_when_not_passed():
    # Without known grades the lookup is skipped — and no file is read.
    # (The real known-grades file holds this exact (district, title), so
    # passing nothing must not silently resolve from it.)
    job = _listing()
    stats = enrich_listing(job, _cache(), _public_cache())
    assert stats == {"graded": False, "resolved": False, "basis": ""}
    assert job.pay_grade in (None, "")
    assert job.salary_min is None


def test_enrich_listing_text_grade_wins_over_known_grade():
    # The posting's own text names ADMIN04 and it resolves: a learned
    # grade for the same title does not override the posting's own words.
    job = _listing(description_snippet="Pay Range: Range 4, Grade ADMIN04")
    known = {("Cherry Creek School District",
              "Assistant Principal - High School (Pool Posting)"): {
                  "district": "Cherry Creek School District",
                  "grade": "ADMIN09",
                  "source": "learned earlier",
                  "title": "Assistant Principal - High School (Pool Posting)",
              }}
    stats = enrich_listing(job, _cache(), _public_cache(), known)
    assert stats["resolved"] and job.pay_grade == "ADMIN04"
    assert job.salary_min == 99687.07  # Range 4, not Range 9


def test_enrich_listing_known_certified_grade_is_teacher_only():
    # A learned CERTIFIED grade for an administrator title must not
    # resolve to the teacher span — the same gate as the researcher
    # (see test_resolve_certified_pointer_is_teacher_only).
    cache = _cache()
    cache._entries[("adams 12 five star schools", "ADAMS12-CERTIFIED")] = {
        "district": "Adams 12 Five Star Schools",
        "grade": "ADAMS12-CERTIFIED",
        "min": 61000, "max": 121391, "period": "year",
        "schedule_name": "2026-27 Licensed/Certified Salary Schedule (full span)",
        "school_year": "2026-2027", "source_url": "", "source_note": "",
    }
    known = {("Adams 12 Five Star Schools",
              "Assistant Principal - Lincoln High School"): {
                  "district": "Adams 12 Five Star Schools",
                  "grade": "CERTIFIED", "source": "learned earlier",
                  "title": "Assistant Principal - Lincoln High School",
              }}
    ap = JobListing(
        district="Adams 12 Five Star Schools",
        title="Assistant Principal - Lincoln High School",
        url="https://example.invalid/job/ap")
    assert enrich_listing(ap, cache, _public_cache(), known)["resolved"] is False
    assert ap.salary_min is None
    teacher = JobListing(
        district="Adams 12 Five Star Schools",
        title="Learning Specialist - Special Education",
        url="https://example.invalid/job/ls")
    known[("Adams 12 Five Star Schools",
           "Learning Specialist - Special Education")] = {
        "district": "Adams 12 Five Star Schools",
        "grade": "CERTIFIED", "source": "learned earlier",
        "title": "Learning Specialist - Special Education",
    }
    assert enrich_listing(teacher, cache, _public_cache(), known)["resolved"] is True
    assert teacher.salary_min == 61000 and teacher.salary_max == 121391


def test_make_record_carries_blank_reason_for_retry():
    # The researcher leaves salary_blank_reason on the job; the record
    # carries it so the next run can retry the transient blanks.
    from jobsweep.salary_researcher import REASON_FETCH_FAILED

    job = _listing()
    job.salary_blank_reason = REASON_FETCH_FAILED
    rec = make_record(
        job, {"grade": None, "signal": "unknown"}, "in", False, "",
        RunMeta(), family=None)
    assert rec["salary_blank_reason"] == REASON_FETCH_FAILED
    assert rec["salary_min"] is None
    plain = _listing()
    rec2 = make_record(
        plain, {"grade": None, "signal": "unknown"}, "in", False, "",
        RunMeta(), family=None)
    assert rec2["salary_blank_reason"] is None


# ---- the single resolver chain (Dec 9, 2026) -------------------------------


def test_has_dollars_counts_figures_not_prose():
    assert has_dollars(_listing(salary_min=100000.0)) is True
    assert has_dollars(_listing(salary_raw="Salary is $91,000 to $130,000")) is True
    assert has_dollars(_listing(salary_raw="Commensurate with experience")) is False
    assert has_dollars(_listing()) is False


def test_apply_resolution_sets_the_five_fields():
    job = _listing()
    resolution, _, _ = resolve_chain(
        district="Cherry Creek School District",
        title="Assistant Principal - High School (Pool Posting)",
        grade="ADMIN04", cache=_cache())
    assert resolution is not None
    apply_resolution(job, resolution)
    assert job.salary_min == 99687.07 and job.salary_max == 146453.85
    assert job.salary_period == "year"
    assert job.salary_basis == "schedule"
    assert "2026-2027 Administrators Salary Schedule" in job.salary_source
    assert job.pay_grade in (None, "")  # apply does not set a grade


def test_resolve_chain_order_is_grade_then_verified_then_known_then_public():
    # All four steps could resolve: the live text grade wins.
    verified = [{
        "url": "https://example.invalid/job/1",
        "district": "Cherry Creek School District",
        "title": "Assistant Principal - High School (Pool Posting)",
        "min": 1.0, "max": 2.0, "period": "year",
        "captured": "2026-12-08", "source": "verified range",
    }]
    known = {("Cherry Creek School District",
              "Assistant Principal - High School (Pool Posting)"): {
                  "district": "Cherry Creek School District",
                  "grade": "ADMIN04", "source": "learned",
                  "title": "Assistant Principal - High School (Pool Posting)",
              }}
    resolution, grade_used, via = resolve_chain(
        district="Cherry Creek School District",
        title="Assistant Principal - High School (Pool Posting)",
        url="https://example.invalid/job/1", grade="ADMIN04",
        known_grades=known, verified_ranges=verified,
        cache=_cache(), public_cache=_public_cache())
    assert via == "grade" and grade_used == "ADMIN04"
    assert resolution is not None and resolution.min == 99687.07
    # No live grade: the verified range (the posting's own recorded
    # figure) beats the learned grade.
    resolution, grade_used, via = resolve_chain(
        district="Cherry Creek School District",
        title="Assistant Principal - High School (Pool Posting)",
        url="https://example.invalid/job/1",
        known_grades=known, verified_ranges=verified,
        cache=_cache(), public_cache=_public_cache())
    assert via == "verified" and grade_used is None
    assert resolution is not None and resolution.min == 1.0
    assert resolution.basis == ""
    # No verified range either: the learned grade resolves.
    resolution, grade_used, via = resolve_chain(
        district="Cherry Creek School District",
        title="Assistant Principal - High School (Pool Posting)",
        url="https://example.invalid/job/1",
        known_grades=known, verified_ranges=[],
        cache=_cache(), public_cache=_public_cache())
    assert via == "known" and grade_used == "ADMIN04"
    # Nothing but public data: the district's own range.
    resolution, grade_used, via = resolve_chain(
        district="Chicago Public Schools", title="Assistant Principal",
        cache=_cache(), public_cache=_public_cache())
    assert via == "public" and grade_used is None
    assert resolution is not None and resolution.min == 127629


def test_resolve_chain_steps_limits_to_one_step():
    # The researcher calls the chain with steps=("known",) for its
    # known-grade check: the other steps must not fire, even when they
    # could resolve.
    known = {("Cherry Creek School District",
              "Assistant Principal - High School (Pool Posting)"): {
                  "district": "Cherry Creek School District",
                  "grade": "ADMIN04", "source": "learned",
                  "title": "Assistant Principal - High School (Pool Posting)",
              }}
    resolution, grade_used, via = resolve_chain(
        district="Cherry Creek School District",
        title="Assistant Principal - High School (Pool Posting)",
        grade="ADMIN04", known_grades=known, cache=_cache(),
        public_cache=_public_cache(), steps=("known",))
    assert via == "known" and grade_used == "ADMIN04"
    # No known entry: nothing resolves, even though the grade and the
    # public data would have.
    assert resolve_chain(
        district="Chicago Public Schools", title="Assistant Principal",
        grade="ADMIN04", known_grades={}, cache=_cache(),
        public_cache=_public_cache(), steps=("known",)) == (None, None, None)


def test_enrich_listing_matches_known_grade_despite_double_space_title():
    # Dec 9, 2026, live: the Aurora Oracle HCM API serves "…:  Teacher, …"
    # (two spaces after the colon) while the known-grades file holds the
    # collapsed title. The record (built with _text_of) shows one space,
    # so the backfill matched and the fresh run's enrichment did not —
    # the posting lost its salary. Lookups collapse both sides.
    known = {("Aurora Public Schools",
              "26-27 Escuela Bilingue Betty Benavidez (Dual Language): Teacher, Reading Intervention"): {
                  "district": "Aurora Public Schools",
                  "grade": "AURORA-EDUCATOR", "source": "verified",
                  "title": "26-27 Escuela Bilingue Betty Benavidez (Dual Language): Teacher, Reading Intervention",
              }}
    job = _listing(
        district="Aurora Public Schools",
        title="26-27 Escuela Bilingue Betty Benavidez (Dual Language):  Teacher, Reading Intervention",
        url="https://fa-epop-saasfaprod1.fa.ocs.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/256033")
    stats = enrich_listing(job, _cache(), None, known, None)
    assert stats["resolved"] is True and stats["basis"] == "schedule"
    assert job.pay_grade == "AURORA-EDUCATOR"
    assert job.salary_min == 61805.0 and job.salary_max == 127750.0


def test_resolve_chain_collapses_title_for_known_and_verified():
    # Same whitespace trap, at the chain level, for both lookups that
    # key on the title.
    known = {("Cherry Creek School District",
              "Assistant Principal - High School (Pool Posting)"): {
        "district": "Cherry Creek School District",
        "grade": "ADMIN04", "source": "learned",
        "title": "Assistant Principal - High School (Pool Posting)",
    }}
    resolution, grade_used, via = resolve_chain(
        district="Cherry Creek School District",
        title="Assistant Principal  -  High School (Pool Posting)",
        known_grades=known, cache=_cache())
    assert via == "known" and grade_used == "ADMIN04"
    verified = [{
        "url": "https://example.invalid/job/1",
        "district": "Douglas County School District",
        "title": "Dean - High School",
        "min": 1.0, "max": 2.0, "period": "year",
        "captured": "2026-12-08", "source": "verified range",
    }]
    resolution, _, via = resolve_chain(
        district="Douglas County School District",
        title="Dean  -  High School", url="https://example.invalid/job/1",
        verified_ranges=verified, cache=None)
    assert via == "verified" and resolution is not None and resolution.min == 1.0

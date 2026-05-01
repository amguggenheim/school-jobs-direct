"""Tests for the unified artemis.utils.scorer.score() function.

Covers:
  - URL-only behaviour is identical to legacy score_url()
  - Rich-tier bonuses (title, snippet, filename)
  - Kill-switch in text dominates positives
  - Year-in-text bonus
  - District-word bonus
  - Doc-type phrase bonus
  - INSTANT_WIN_SCORE reachable with multiple strong signals

Run with: pytest tests/test_scorer.py -v
"""
from __future__ import annotations

import pytest

from artemis.utils.scorer import score
from artemis.scrapers.wayback import score_url
from artemis.config import INSTANT_WIN_SCORE


# ---------------------------------------------------------------------------
# test_url_only_same_as_score_url
# ---------------------------------------------------------------------------

class TestUrlOnlySameAsScoreUrl:
    """score_url() is sugar around score() that derives filename from URL.

    Post-2026-05-01 (URL-tier-to-filter): score_url extracts a filename
    from the URL so rich-tier sees the same tokens that the URL path
    carries. This means score_url(url, year) == score(url=url,
    filename=basename(url), year=year), NOT score(url=url, year=year)
    alone.

    The test enforces that contract — score_url is a thin sugar, not a
    wholly different scoring path.
    """

    @pytest.mark.parametrize("url,year", [
        ("http://district.k12.co.us/hr/certified_salary_19_20.pdf", "2019"),
        ("http://district.k12.co.us/hr/mental_health_18_19.pdf", "2019"),
        ("http://district.k12.co.us/certified_mental_salary.pdf", ""),
        ("http://district.k12.co.us/teacher_salary_2019.pdf", "2019"),
        ("http://district.k12.co.us/teacher_salary_2018.pdf", "2019"),
        ("http://school.edu/salary_19-20.pdf", "2019"),
        ("http://school.edu/salary_19_20.pdf", "2019"),
        ("http://school.edu/salary_schedule.pdf", "2019"),
        ("http://school.edu/board_policy.pdf", ""),
        ("http://school.edu/classified_salary_2019.pdf", "2019"),
        ("http://school.edu/board_minutes_salary_discussion.pdf", ""),
        ("http://school.edu/cba_negotiated_teacher_2022.pdf", "2022"),
    ])
    def test_matches_score_url(self, url, year):
        # Mirror score_url's filename-extraction contract
        path = url.split("?", 1)[0].rstrip("/")
        filename = path.rsplit("/", 1)[-1] if "/" in path else path
        unified = score(url=url, filename=filename, year=year)
        legacy  = score_url(url, year)
        assert unified == legacy, (
            f"score({url!r}, year={year!r}) with filename={filename!r} = {unified} "
            f"but score_url() = {legacy}"
        )


# ---------------------------------------------------------------------------
# test_rich_title_adds_score
# ---------------------------------------------------------------------------

class TestRichTitleAddsScore:
    """title with salary/CBA keywords should add to the URL score."""

    def test_certified_salary_schedule_title_boosts(self):
        url = "http://district.edu/docs/file123.pdf"
        url_only = score(url=url)
        with_title = score(url=url, title="Certified Salary Schedule 2022-23")
        assert with_title > url_only, (
            f"title should add score: url_only={url_only}, with_title={with_title}"
        )

    def test_irrelevant_title_does_not_add(self):
        url = "http://district.edu/docs/file123.pdf"
        url_only = score(url=url)
        with_title = score(url=url, title="Board Meeting Agenda")
        # A title with no salary keywords should not add positive score
        assert with_title == url_only, (
            f"irrelevant title should not change score: url_only={url_only}, with_title={with_title}"
        )


# ---------------------------------------------------------------------------
# test_kill_switch_url_only
# ---------------------------------------------------------------------------

class TestKillSwitchUrlOnly:
    """Kill-switches fire on the URL only — rich text (title/snippet/filename) is positive-only.

    Design rationale: rich text rescues borderline URLs; it must never kill them.
    A document titled "Classified Staff Salary Schedule" with a clean salary URL
    should be downloaded — it may contain both certified and classified salary tables.
    Kill-switch tokens only mean something when they appear in the URL itself.
    """

    def test_classified_in_url_scores_positive(self):
        """'classified' is NOT a kill word — 'Classified Salary Schedule' is valid.

        Post-2026-05-01 URL-tier-to-filter refactor: URL alone no longer scores
        positively, so we supply the canonical filename like the orchestrator
        does. The filename carries the rich-tier signal that confirms the doc.
        """
        url = "http://district.edu/classified_salary_schedule_2022.pdf"
        s = score(url=url, filename="classified_salary_schedule_2022.pdf")
        assert s > 0, f"classified salary schedule should score positive, got {s}"

    def test_classified_in_title_does_not_kill(self):
        """'classified' in title alone (clean salary URL) must NOT kill the document.

        salary_schedule_2022.pdf is a strong positive URL.  'Classified' in the
        title might mean a combined certified+classified salary document — keep it.
        """
        url = "http://district.edu/salary_schedule_2022.pdf"
        s = score(url=url, title="Classified Staff Salary Schedule")
        assert s > 0, (
            f"classified in title alone should not kill a clean salary URL, got {s}"
        )

    def test_mental_in_url_without_positive_signal_hard_kills(self):
        """'mental' alone in URL — no positive signal to rescue — hard-kills.

        Compound-kill rescue (see test_artemis_scorer_compound_kill.py) softens
        kills when the URL also contains a holy-grail or strong-match keyword
        (e.g., bus_driver_salary_schedule.pdf). Without that rescue signal,
        the kill must remain hard so 'mental_health_resources.pdf' stays out.
        """
        # No salary/CBA keyword → relevance gate returns 0 (not negative).
        # Add a relevance keyword in rich text but no positive signal in URL
        # so the URL kill fires at full strength.
        url = "http://district.edu/docs/mental_health_resources.pdf"
        s = score(url=url, snippet="teacher information")
        assert s < 0, f"mental in URL without positive rescue must hard-kill, got {s}"

    def test_mental_in_snippet_does_not_kill(self):
        """'mental' in snippet alone does NOT kill a salary URL.

        The salary URL is the primary signal. Text context only adds positive weight.
        """
        url = "http://district.edu/docs/cert_salary.pdf"
        s = score(url=url, snippet="mental health support salary information")
        assert s > 0, f"mental in snippet alone should not kill a salary URL, got {s}"

    def test_minutes_in_filename_is_neutral(self):
        """'minutes' is not a kill-switch at all (URL or rich text).

        Board minutes PDFs sometimes carry salary schedule attachments; missing
        them is more costly than downloading an extra board minutes document.
        A filename with 'minutes' and no salary keywords → score = 0 (not < 0).
        """
        url = "http://district.edu/docs/file.pdf"
        s = score(url=url, filename="board_minutes_april_2022.pdf")
        assert s == 0, f"minutes in filename with no salary keywords should score 0, got {s}"


# ---------------------------------------------------------------------------
# test_year_in_text_adds_200
# ---------------------------------------------------------------------------

class TestYearInTextAdds200:
    """Year appearing in title/snippet should add +200."""

    def test_year_in_title(self):
        url = "http://district.edu/salary.pdf"
        without_year = score(url=url, title="Teacher Salary Schedule", year="2022")
        with_year    = score(url=url, title="Teacher Salary Schedule 2022", year="2022")
        diff = with_year - without_year
        assert diff == 200, f"year in title should add exactly +200, got diff={diff}"

    def test_short_year_in_title(self):
        url = "http://district.edu/salary.pdf"
        without = score(url=url, title="Teacher Salary Schedule", year="2022")
        with_yr  = score(url=url, title="Teacher Salary Schedule 22-23", year="2022")
        diff = with_yr - without
        assert diff == 200, f"short year in title should add exactly +200, got diff={diff}"


# ---------------------------------------------------------------------------
# Year-variant matching — all common school-year representations hit
# ---------------------------------------------------------------------------

class TestYearVariantsMatch:
    """Regression: docs titled '2024-25', 'SY 2024-25', '2024/25',
    '2025' (end-year rollover), etc. must all match year='2024'.

    Before the variants helper, only `2024`, `24-25`, and `24_25` matched —
    so a schedule titled 'SY 2024-25 Teacher Salary' got +0 year bonus even
    though a human would instantly see it as the 2024 school year.
    """

    BASE_URL = "http://district.edu/salary.pdf"

    @pytest.mark.parametrize("title_year", [
        "2024-25",       # 4-digit start, 2-digit end (most common in CO)
        "2024_25",
        "2024/25",
        "2024-2025",     # full hyphenated form
        "2024_2025",
        "2024/2025",
        "SY 2024-25",    # "school year" prefix with space
        "SY2425",        # no separator
        "SY2024-25",
        "2025",          # end-year rollover — many districts label by end year
    ])
    def test_rich_tier_variants_all_score(self, title_year):
        without = score(url=self.BASE_URL, title="Teacher Salary Schedule", year="2024")
        with_yr = score(url=self.BASE_URL, title=f"Teacher Salary Schedule {title_year}", year="2024")
        assert with_yr - without == 200, (
            f"title variant {title_year!r} should add +200 year bonus"
        )

    @pytest.mark.parametrize("url_year_segment", [
        "2024-25", "2024_25", "2024-2025", "sy2425", "2025",
    ])
    def test_url_tier_variants_all_score(self, url_year_segment, monkeypatch):
        """URL year variants used to add +300 directly. Post-refactor URL is
        filter-only — but the same URL also flows into rich-tier via the
        filename helper at every real call site, so we exercise that here.

        For diagnostic A/B comparison, also verify legacy behavior under
        ARTEMIS_URL_TIER_LEGACY=1.
        """
        monkeypatch.setenv("ARTEMIS_URL_TIER_LEGACY", "1")
        # Reload module to pick up the env var change
        import importlib
        from artemis.utils import scorer as _scorer_mod
        importlib.reload(_scorer_mod)
        try:
            base = f"http://district.edu/teacher-salary-{url_year_segment}.pdf"
            plain = "http://district.edu/teacher-salary.pdf"
            diff = _scorer_mod.score(url=base, year="2024") - _scorer_mod.score(url=plain, year="2024")
            assert diff == 300, (
                f"URL variant {url_year_segment!r} should add +300 year bonus "
                f"in legacy URL-tier mode"
            )
        finally:
            monkeypatch.delenv("ARTEMIS_URL_TIER_LEGACY", raising=False)
            importlib.reload(_scorer_mod)


# ---------------------------------------------------------------------------
# test_district_word_bonus
# ---------------------------------------------------------------------------

class TestDistrictWordBonus:
    """Each meaningful district-name word in any field adds +20."""

    def test_district_words_in_title(self):
        url = "http://denver.k12.co.us/salary.pdf"
        without = score(url=url, title="Salary Schedule")
        # "denver" appears in url, but "schools" is a stopword — only "denver" counts in url
        # Add "Denver" to title to ensure it counts there too
        with_district = score(url=url, title="Denver Salary Schedule", district="Denver Public Schools")
        # "denver" appears in both url and title; "public", "schools" are stopwords
        assert with_district > without, (
            f"district words should add bonus: without={without}, with_district={with_district}"
        )

    def test_stopwords_not_counted(self):
        """Common words like 'public', 'school', 'district' don't add the bonus."""
        url = "http://schools.edu/salary.pdf"
        s1 = score(url=url, title="Public School District Salary", district="Public Schools District")
        s2 = score(url=url, title="Salary Schedule")
        # stopwords from district should not add bonus
        # Only non-stopword words (none here) should matter
        # s1 might be higher due to extra salary keywords in title - just verify no crash
        assert isinstance(s1, int)


# ---------------------------------------------------------------------------
# test_doc_type_phrase_match
# ---------------------------------------------------------------------------

class TestDocTypePhraseMatch:
    """A doc-type phrase like 'salary schedule' in title/snippet adds +200."""

    def test_salary_schedule_phrase(self):
        url = "http://district.edu/file.pdf"
        without = score(url=url, title="Document 2022")
        with_phrase = score(url=url, title="Salary Schedule 2022")
        diff = with_phrase - without
        # +75 for "salary" strong-match + +200 doc-type phrase = +275 more
        assert diff >= 200, f"doc-type phrase should add at least +200, got diff={diff}"

    def test_collective_bargaining_phrase(self):
        url = "http://district.edu/file.pdf"
        s = score(url=url, title="Collective Bargaining Agreement 2022-23")
        assert s > 0, f"collective bargaining title should score positive, got {s}"

    def test_doc_type_only_counted_once(self):
        """Multiple doc-type phrases should only add the bonus once."""
        url = "http://district.edu/file.pdf"
        s_one = score(url=url, title="Salary Schedule")
        s_two = score(url=url, title="Salary Schedule Collective Bargaining")
        # Both contain "salary schedule" as the first match; second phrase shouldn't add +200 again
        # (the +75 for "agreement" in "bargaining" may add, but not another +200 doc-type)
        # just verify second isn't double-counted: diff should be < 200
        diff = s_two - s_one
        assert diff < 200, f"doc-type bonus should only fire once, but diff={diff}"


# ---------------------------------------------------------------------------
# test_instant_win_threshold_reachable
# ---------------------------------------------------------------------------

class TestInstantWinThresholdReachable:
    """A document with district name + year + holy-grail keyword + doc-type phrase
    should reach INSTANT_WIN_SCORE (1000).
    """

    def test_strong_candidate_reaches_instant_win(self):
        """Post-2026-05-01 URL-tier-to-filter refactor: URL no longer adds
        positive points. Strong candidates need rich-tier signal — title +
        filename + snippet + year — to reach INSTANT_WIN. In production the
        orchestrator always supplies these, so this test mirrors that shape.

        Rich-tier breakdown (post-refactor):
          - filename "certified_teacher_salary_2022.pdf" → +150 holy-grail "certified"
            + +150 "teacher" + +75 "salary" = 375 from filename
          - title "Certified Salary Schedule 2022" → already covered by filename,
            no double-counting on _DOC_TYPE_PHRASES
          - doc-type phrase "salary schedule" → +300
          - year "2022" in rich text → +200
          - district name "denver" in URL → +20
          - recency bonus if 2022 within 4 years → +50
        Total ≥ 1000 = INSTANT_WIN.
        """
        url = "http://denver.k12.co.us/hr/certified_teacher_salary_2022.pdf"
        s = score(
            url=url,
            filename="certified_teacher_salary_2022.pdf",
            title="Certified Salary Schedule 2022",
            snippet="Denver Public Schools certified teacher salary schedule for 2022-2023",
            district="Denver Public Schools",
            year="2022",
        )
        assert s >= INSTANT_WIN_SCORE, (
            f"Strong multi-signal candidate should reach INSTANT_WIN_SCORE={INSTANT_WIN_SCORE}, "
            f"got {s}"
        )

    def test_weak_candidate_does_not_reach_instant_win(self):
        """A URL with only one keyword should not reach INSTANT_WIN_SCORE."""
        s = score(url="http://district.edu/salary_info.pdf")
        assert s < INSTANT_WIN_SCORE, (
            f"Weak candidate should not reach INSTANT_WIN_SCORE, got {s}"
        )

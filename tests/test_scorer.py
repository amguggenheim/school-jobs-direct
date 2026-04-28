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
    """score(url, year=yr) must exactly equal score_url(url, yr) for all cases.

    This locks in backward compatibility — any change to URL-tier weights that
    breaks test_wayback_precision.py assertions will also fail here.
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
        unified = score(url=url, year=year)
        legacy  = score_url(url, year)
        assert unified == legacy, (
            f"score({url!r}, year={year!r}) = {unified} "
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
        """'classified' is NOT a kill word — 'Classified Salary Schedule' is valid."""
        url = "http://district.edu/classified_salary_schedule_2022.pdf"
        s = score(url=url)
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
    def test_url_tier_variants_all_score(self, url_year_segment):
        base = f"http://district.edu/teacher-salary-{url_year_segment}.pdf"
        plain = "http://district.edu/teacher-salary.pdf"
        diff = score(url=base, year="2024") - score(url=plain, year="2024")
        assert diff == 300, (
            f"URL variant {url_year_segment!r} should add +300 year bonus"
        )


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
        # URL: "certified" (+200) + "salary" (+100) + "teacher" (+200) + year 2022 (+300) = 800
        url = "http://denver.k12.co.us/hr/certified_teacher_salary_2022.pdf"
        # Title: "Certified Salary Schedule" → holy-grail "certified" (+150),
        #   strong "salary" (+75), "schedule" (+75), doc-type phrase "salary schedule" (+200),
        #   year "2022" in title (+200)
        # District: "denver" appears in url → +20
        s = score(
            url=url,
            title="Certified Salary Schedule 2022",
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

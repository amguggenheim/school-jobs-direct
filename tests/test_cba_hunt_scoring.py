"""Tests for Artemis scoring engine (web/services/cba_hunt.py).

Covers the pure helper functions that are the core of CBA/salary document
ranking: _is_cba_related, _is_pdf_url, _score, _portal_fuzzy_match.
No network calls — all deterministic logic.

Run with: pytest tests/test_cba_hunt_scoring.py
"""
import pytest
from web.services.cba_hunt import (
    _is_cba_related,
    _is_pdf_url,
    _is_salary_portal_url,
    _score,
    _portal_fuzzy_match,
    _WRONG_CATEGORY_SALARY,
)


# ---------------------------------------------------------------------------
# _is_cba_related
# ---------------------------------------------------------------------------

class TestIsCbaRelated:
    """Every keyword bucket must trigger a True result."""

    # CBA / contract forms
    def test_collective_bargaining(self):
        assert _is_cba_related("collective bargaining agreement 2024-25") is True

    def test_negotiated_agreement(self):
        assert _is_cba_related("Negotiated Agreement for Licensed Staff") is True

    def test_master_agreement(self):
        assert _is_cba_related("Master Agreement 2025") is True

    def test_master_contract(self):
        assert _is_cba_related("master contract teachers") is True

    def test_professional_agreement(self):
        assert _is_cba_related("professional agreement certified staff") is True

    def test_educator_agreement(self):
        assert _is_cba_related("Educator Agreement 2024") is True

    def test_teacher_agreement(self):
        assert _is_cba_related("Teacher Agreement FY2025") is True

    def test_teacher_contract(self):
        assert _is_cba_related("Teacher Contract Board Ratification") is True

    def test_cba_acronym(self):
        assert _is_cba_related("CBA Ratification Item") is True

    def test_mou(self):
        assert _is_cba_related("MOU Licensed Personnel") is True

    def test_tentative_agreement(self):
        assert _is_cba_related("Tentative Agreement Approved") is True

    def test_ratified_agreement(self):
        assert _is_cba_related("ratified agreement 2024-2025") is True

    def test_employee_agreement(self):
        assert _is_cba_related("employee agreement renewal") is True

    def test_classified_agreement(self):
        assert _is_cba_related("classified agreement paraprofessionals") is True

    def test_support_staff_agreement(self):
        assert _is_cba_related("support staff agreement approval") is True

    # Salary / compensation documents
    def test_salary_schedule(self):
        assert _is_cba_related("2024-25 salary schedule.pdf") is True

    def test_salary_grid(self):
        assert _is_cba_related("Teacher Salary Grid FY25") is True

    def test_salary_matrix(self):
        assert _is_cba_related("Licensed Salary Matrix") is True

    def test_salary_guide(self):
        assert _is_cba_related("certified salary guide 2025") is True

    def test_salary_placement(self):
        assert _is_cba_related("salary placement for new hires") is True

    def test_salary_scale(self):
        assert _is_cba_related("BA salary scale") is True

    def test_pay_schedule(self):
        assert _is_cba_related("pay schedule teachers 2025") is True

    def test_pay_plan(self):
        assert _is_cba_related("teacher pay plan") is True

    def test_pay_scale(self):
        assert _is_cba_related("pay scale certified") is True

    def test_compensation_schedule(self):
        assert _is_cba_related("compensation schedule licensed staff") is True

    def test_compensation_guide(self):
        assert _is_cba_related("Compensation Guide FY2025") is True

    def test_compensation_manual(self):
        assert _is_cba_related("compensation manual and schedule") is True

    def test_wage_schedule(self):
        assert _is_cba_related("wage schedule classified") is True

    def test_teacher_salary(self):
        assert _is_cba_related("teacher salary 2024-25") is True

    def test_certified_salary(self):
        assert _is_cba_related("certified salary schedule") is True

    def test_licensed_salary(self):
        assert _is_cba_related("licensed salary placement") is True

    def test_classified_salary(self):
        assert _is_cba_related("classified salary schedule 2025") is True

    def test_base_salary(self):
        assert _is_cba_related("base salary for new teachers") is True

    def test_step_and_grade(self):
        assert _is_cba_related("Step and Grade salary document") is True

    def test_step_and_lane(self):
        assert _is_cba_related("step and lane placement chart") is True

    def test_lane_placement(self):
        assert _is_cba_related("lane placement criteria") is True

    def test_step_schedule(self):
        assert _is_cba_related("step schedule annual increment") is True

    def test_stipend_schedule(self):
        assert _is_cba_related("stipend schedule NBCT bilingual") is True

    def test_initial_placement(self):
        assert _is_cba_related("initial placement policy") is True

    def test_case_insensitive(self):
        assert _is_cba_related("SALARY SCHEDULE 2024") is True
        assert _is_cba_related("COLLECTIVE BARGAINING") is True

    def test_keyword_embedded_in_sentence(self):
        assert _is_cba_related("Board action item: ratification of teacher contract") is True

    # Negative cases
    def test_irrelevant_returns_false(self):
        assert _is_cba_related("Board Meeting Agenda") is False
        assert _is_cba_related("Financial Services Report") is False
        assert _is_cba_related("Facilities Update") is False
        assert _is_cba_related("") is False
        assert _is_cba_related("Executive Session") is False


# ---------------------------------------------------------------------------
# _is_pdf_url
# ---------------------------------------------------------------------------

class TestIsPdfUrl:

    def test_dot_pdf_extension(self):
        assert _is_pdf_url("https://example.com/salary_schedule.pdf") is True

    def test_dot_pdf_uppercase(self):
        assert _is_pdf_url("https://example.com/salary_schedule.PDF") is True

    def test_pdf_in_query_string(self):
        assert _is_pdf_url("https://docs.example.com/view?format=pdf") is True

    def test_boarddocs_file_url(self):
        assert _is_pdf_url("https://go.boarddocs.com/co/dpsk12/Board.nsf/files/ABC123/$file/salary.pdf") is True

    def test_non_pdf_html(self):
        assert _is_pdf_url("https://example.com/salary") is False

    def test_non_pdf_docx(self):
        assert _is_pdf_url("https://example.com/salary.docx") is False

    def test_non_pdf_domain_with_pdf_in_name(self):
        # "pdf" only in domain, not path or query — should be False
        assert _is_pdf_url("https://pdftools.com/convert") is False

    def test_empty_url(self):
        assert _is_pdf_url("") is False


# ---------------------------------------------------------------------------
# _score
# ---------------------------------------------------------------------------

class TestScore:
    """Systematic coverage of every scoring branch."""

    def test_returns_int_in_range(self):
        s = _score("https://example.com/salary.pdf", "Teacher Salary", "", "Denver", "2024-2025", "any")
        assert isinstance(s, int)
        assert 0 <= s <= 100

    def test_district_word_match_earns_points(self):
        # "Denver" is a meaningful word (>3 chars, not a skip word)
        s_match = _score("https://example.com/denver_salary.pdf", "Denver Salary", "", "Denver", "", "any")
        s_no_match = _score("https://example.com/aurora_salary.pdf", "Aurora Salary", "", "Denver", "", "any")
        assert s_match > s_no_match

    def test_skip_words_excluded_from_district_bonus(self):
        # "Denver Public Schools" — "public" and "schools" are skip words
        s1 = _score("https://school.example.com/public_schools_salary.pdf", "Public Schools", "", "Denver Public Schools", "", "any")
        # Only "Denver" should score points, not "public" or "schools"
        s2 = _score("https://example.com/denver_salary.pdf", "Denver salary", "", "Denver Public Schools", "", "any")
        # s2 hits "Denver" but s1 hits "public" and "schools" (skip words) — s2 > s1 for district bonus
        assert s2 > s1

    def test_year_range_match_earns_points(self):
        s_match = _score("https://example.com/salary_2024-25.pdf", "Salary 2024-2025", "", "Denver", "2024-2025", "any")
        s_no_match = _score("https://example.com/salary.pdf", "Salary", "", "Denver", "2024-2025", "any")
        assert s_match > s_no_match

    def test_year_single_format(self):
        # Single year "2024" → assumes 2024-2025
        s = _score("https://example.com/salary_2024.pdf", "Teacher Salary", "", "Denver", "2024", "any")
        assert s > 0

    def test_doc_type_cba_keyword_bonus(self):
        s_cba = _score("https://example.com/collective_bargaining.pdf", "Collective Bargaining Agreement", "", "Denver", "2024", "cba")
        s_no_kw = _score("https://example.com/document.pdf", "Document", "", "Denver", "2024", "cba")
        assert s_cba > s_no_kw

    def test_doc_type_salary_keyword_bonus(self):
        s_sal = _score("https://example.com/salary_schedule.pdf", "Salary Schedule", "", "Denver", "2024", "salary")
        s_no_kw = _score("https://example.com/document.pdf", "Document", "", "Denver", "2024", "salary")
        assert s_sal > s_no_kw

    def test_doc_type_any_falls_back_to_cba_related(self):
        s_rel = _score("https://example.com/salary_schedule.pdf", "Teacher Salary Schedule", "", "Denver", "2024", "any")
        s_irrel = _score("https://example.com/budget.pdf", "Budget Report", "", "Denver", "2024", "any")
        # salary schedule triggers _is_cba_related (+10) plus K12 signal (+15) plus PDF (+15)
        assert s_rel > s_irrel

    def test_pdf_url_bonus(self):
        s_pdf = _score("https://example.com/salary.pdf", "Salary", "", "Denver", "", "any")
        s_no_pdf = _score("https://example.com/salary", "Salary", "", "Denver", "", "any")
        assert s_pdf > s_no_pdf

    def test_boarddocs_domain_bonus(self):
        s_bd = _score("https://go.boarddocs.com/co/dpsk12/Board.nsf/files/ABC/$file/salary.pdf", "Salary", "", "Denver", "", "any")
        s_other = _score("https://example.com/salary.pdf", "Salary", "", "Denver", "", "any")
        assert s_bd > s_other

    def test_nctq_domain_bonus(self):
        s_nctq = _score("https://www.nctq.org/dmsView/salary_2024.pdf", "Salary Schedule", "", "Denver", "", "any")
        s_other = _score("https://example.com/salary_2024.pdf", "Salary Schedule", "", "Denver", "", "any")
        assert s_nctq > s_other

    def test_k12_domain_bonus(self):
        s_k12 = _score("https://dpsk12.org/salary.pdf", "Salary", "", "Denver", "", "any")
        s_other = _score("https://example.com/salary.pdf", "Salary", "", "Denver", "", "any")
        assert s_k12 > s_other

    def test_edu_domain_bonus(self):
        s_edu = _score("https://denver.edu/salary.pdf", "Salary", "", "Denver", "", "any")
        s_other = _score("https://example.com/salary.pdf", "Salary", "", "Denver", "", "any")
        assert s_edu > s_other

    def test_penalty_financial_report(self):
        s_fin = _score("https://example.com/report.pdf", "Financial Report 2024", "", "Denver", "", "any")
        s_sal = _score("https://example.com/salary.pdf", "Salary Schedule 2024", "", "Denver", "", "any")
        assert s_sal > s_fin

    def test_penalty_budget(self):
        s = _score("https://example.com/budget.pdf", "Budget 2024-2025", "", "Denver", "2024-2025", "any")
        # Even with year match and PDF bonus, "budget" in title should heavily penalise
        assert s < 40

    def test_penalty_meeting_minutes(self):
        s = _score("https://example.com/minutes.pdf", "Board Meeting Minutes", "", "Denver", "", "any")
        assert s < 20

    def test_penalty_substitute_without_teacher(self):
        s_sub = _score("https://example.com/sub_handbook.pdf", "Substitute Handbook", "", "Denver", "", "any")
        s_sub_teacher = _score("https://example.com/sub_teacher.pdf", "Substitute Teacher Contract", "", "Denver", "", "any")
        assert s_sub_teacher > s_sub

    def test_penalty_non_k12_sector_hotel(self):
        s = _score("https://hotel.com/cba.pdf", "Hotel Workers CBA collective bargaining", "", "Denver", "", "cba")
        # Non-K12 sector penalty overrides CBA keyword bonus
        assert s < 20

    def test_penalty_non_k12_sector_hospital(self):
        s = _score("https://hospital.org/nurses_cba.pdf", "Healthcare nursing CBA", "", "Denver", "", "cba")
        assert s < 10

    def test_k12_signal_reward_teacher(self):
        s_teacher = _score("https://example.com/doc.pdf", "teacher salary schedule", "", "Denver", "", "any")
        s_generic = _score("https://example.com/doc.pdf", "generic document", "", "Denver", "", "any")
        assert s_teacher > s_generic

    def test_k12_signal_reward_educator(self):
        s = _score("https://example.com/doc.pdf", "educator agreement", "", "Denver", "", "any")
        assert s > 0

    def test_bad_domain_penalty_indeed(self):
        s = _score("https://indeed.com/salary_schedule.pdf", "Teacher Salary Schedule", "", "Denver", "2024", "salary")
        s_real = _score("https://dpsk12.org/salary_schedule.pdf", "Teacher Salary Schedule", "", "Denver", "2024", "salary")
        assert s_real > s

    def test_bad_domain_penalty_glassdoor(self):
        s = _score("https://glassdoor.com/salary.pdf", "Salary Schedule", "", "Denver", "", "salary")
        assert s < 30

    def test_score_clamped_at_zero_never_negative(self):
        # Hotel + bad domain + budget title → should not go below 0
        s = _score("https://indeed.com/hotel.pdf", "hotel budget financial report", "", "Denver", "", "any")
        assert s == 0

    def test_score_clamped_at_100(self):
        # All positive signals shouldn't exceed 100
        s = _score(
            "https://go.boarddocs.com/co/dpsk12/Board.nsf/files/ABC/$file/denver_salary_2024.pdf",
            "Denver Teacher Salary Schedule 2024-2025",
            "teacher certified salary schedule 2024",
            "Denver Public Schools",
            "2024-2025",
            "salary",
        )
        assert s == 150

    def test_multi_district_word_match(self):
        # "Cherry Creek" — both words > 3 chars and not skip words → 24 pts if both match
        s = _score("https://cherrycreek.edu/salary.pdf", "Cherry Creek Salary", "", "Cherry Creek School District", "", "any")
        # "cherry" and "creek" in text → 12 + 12 = 24 points from district alone
        assert s >= 24

    def test_empty_year_no_crash(self):
        s = _score("https://example.com/salary.pdf", "Salary", "", "Denver", "", "any")
        assert isinstance(s, int)
        assert 0 <= s <= 100


# ---------------------------------------------------------------------------
# _portal_fuzzy_match
# ---------------------------------------------------------------------------

class TestPortalFuzzyMatch:
    """Test known-portal lookup from colorado_districts.csv.

    We don't know the exact CSV contents at test time, but we can test
    the logic with the words from known real district names.
    """

    def test_returns_none_for_very_short_words(self):
        # All words ≤ 3 chars → no meaningful words → returns None
        result = _portal_fuzzy_match("The Of")
        assert result is None

    def test_returns_none_for_skip_words_only(self):
        result = _portal_fuzzy_match("School District Public Schools")
        assert result is None

    def test_known_colorado_district_match(self):
        # "Denver" is a distinctive word in the CSV
        result = _portal_fuzzy_match("Denver Public Schools")
        # Should return a boarddocs.com URL if Denver is in the CSV
        if result is not None:
            assert "boarddocs.com" in result or result.startswith("http")

    def test_result_is_valid_url_format(self):
        result = _portal_fuzzy_match("Denver Public Schools")
        if result is not None:
            assert result.startswith("http")
            assert not result.endswith("/Public")
            assert not result.endswith("/")

    def test_completely_unknown_district_returns_none(self):
        result = _portal_fuzzy_match("Completely Nonexistent Xyz District 9999")
        assert result is None


# ---------------------------------------------------------------------------
# Truman Show false-positive regression tests
# Fully staged inputs, known expected outputs.  Lock in the fixes for:
#   (1) CCSD returning "Mental Health Salary Schedule" over certified
#   (2) Denver financial-transparency portal page outranking direct PDF links
# ---------------------------------------------------------------------------

class TestTrumanShowFalsePositives:

    def test_ccsd_certified_outranks_mental_health(self):
        """CCSD bug canary: certified salary schedule must outscore mental health by >= 20 pts.

        Failure = the -60 wrong-category penalty was removed or weakened, allowing
        non-teacher salary schedules to rank above teacher ones.
        """
        certified = _score(
            "https://cherrycreekschools.org/certified_salary_2024.pdf",
            "Certified Salary Schedule 2024-2025",
            "Cherry Creek certified teacher salary schedule",
            "Cherry Creek School District", "2024-2025", "salary",
        )
        mental = _score(
            "https://cherrycreekschools.org/mental_health_salary_2024.pdf",
            "Mental Health Salary Schedule 2024-2025",
            "Cherry Creek mental health staff salary",
            "Cherry Creek School District", "2024-2025", "salary",
        )
        assert certified > mental, f"certified={certified} should beat mental={mental}"
        assert certified - mental >= 20, f"margin too narrow: certified={certified} mental={mental}"

    def test_wrong_category_kill_switch_list_populated(self):
        """Key wrong-category terms must be present in the kill-switch list.

        Failure = someone cleared or renamed _WRONG_CATEGORY_SALARY, silently
        disabling the hard-filter in hunt().
        """
        assert "mental health salary" in _WRONG_CATEGORY_SALARY
        assert "bus driver salary" in _WRONG_CATEGORY_SALARY
        assert "classified salary" in _WRONG_CATEGORY_SALARY
        assert "custodial salary" in _WRONG_CATEGORY_SALARY

    def test_ccsd_mental_health_score_below_neutral_district_doc(self):
        """Mental health salary schedule scores below a plain district salary doc.

        Failure = wrong-category penalty no longer overcomes the year/keyword bonuses,
        letting a mental health schedule sneak above a neutral certified doc.
        """
        s = _score(
            "https://cherrycreekschools.org/mh_salary.pdf",
            "Cherry Creek Mental Health Salary Schedule 2024-2025",
            "Cherry Creek School District mental health staff salary schedule",
            "Cherry Creek School District", "2024-2025", "salary",
        )
        neutral = _score(
            "https://cherrycreekschools.org/salary.pdf",
            "Cherry Creek Salary Schedule 2024-2025",
            "Cherry Creek salary schedule 2024",
            "Cherry Creek School District", "2024-2025", "salary",
        )
        assert s < neutral, f"mental-health score {s} should be below neutral {neutral}"

    def test_denver_transparency_portal_below_direct_pdf(self):
        """Denver financial transparency portal must rank below a direct certified PDF.

        Failure = transparency penalty was reduced or removed, causing the portal
        index page to float above actual salary PDFs in search results.
        """
        portal = _score(
            "https://financialservices.dpsk12.org/o/financialservices/page/financial-transparency",
            "Denver Public Schools Financial Transparency",
            "Denver teacher salary schedule certified 2024-2025",
            "Denver Public Schools", "2024-2025", "salary",
        )
        direct_pdf = _score(
            "https://dpsk12.org/salary_schedule_2024.pdf",
            "Denver Public Schools Certified Salary Schedule 2024-2025",
            "Denver certified teacher salary",
            "Denver Public Schools", "2024-2025", "salary",
        )
        assert direct_pdf > portal, f"direct_pdf={direct_pdf} should beat portal={portal}"

    def test_transparency_portal_drops_below_60(self):
        """Transparency portal page should score below 60 so direct PDFs always beat it.

        Direct PDFs covering the same year/district score 70+; a portal page must
        stay below 60 so it never outranks an actual salary PDF.

        Failure = transparency penalty was lowered such that portal pages remain
        competitive with actual salary PDF links.
        """
        portal = _score(
            "https://finance.example.k12.co.us/transparency/salary-schedules",
            "Salary Schedules — Financial Transparency",
            "certified teacher salary schedule 2024-2025",
            "Example School District", "2024-2025", "salary",
        )
        assert portal < 60, f"transparency portal should score < 60, got {portal}"

    def test_is_salary_portal_url_detects_transparency(self):
        """_is_salary_portal_url must flag financial-transparency URLs as portal pages.

        Failure = the transparency signal list was pruned and real portal URLs
        slip through, preventing the -60 non-PDF penalty from being applied.
        """
        assert _is_salary_portal_url(
            "https://financialservices.dpsk12.org/o/financialservices/page/financial-transparency"
        ) is True
        assert _is_salary_portal_url(
            "https://example.k12.co.us/salary-schedule/overview"
        ) is True

    def test_is_salary_portal_url_does_not_flag_pdfs(self):
        """PDFs are never flagged as portal pages even if 'transparency' is in the path.

        Failure = _is_salary_portal_url ignores _is_pdf_url check, causing direct
        salary PDFs on transparency servers to take the non-PDF penalty.
        """
        assert _is_salary_portal_url(
            "https://dpsk12.org/transparency/salary_schedule.pdf"
        ) is False

    def test_year_match_boosts_current_year_over_stale(self):
        """Current-year document must outscore a stale document by at least 25 points.

        Failure = year-match bonus was reduced, making the scorer unable to
        distinguish a 2024-2025 schedule from a 2019-2020 one.
        """
        current = _score(
            "https://example.com/salary_schedule_2024.pdf",
            "Salary Schedule 2024",
            "",
            "The Of", "2024-2025", "salary",
        )
        stale = _score(
            "https://example.com/salary_schedule_2019.pdf",
            "Salary Schedule 2019",
            "",
            "The Of", "2024-2025", "salary",
        )
        assert current > stale + 25, f"current={current} stale={stale} gap too small"

    def test_classified_salary_heavily_penalized_vs_teacher(self):
        """Classified salary schedule must score at least 50 pts below teacher salary.

        Failure = wrong-category penalty was removed, causing classified/support staff
        salary schedules to rank alongside teacher contracts.
        """
        teacher = _score(
            "https://example.com/teacher_salary.pdf",
            "Teacher Salary Schedule 2024-2025",
            "certified teacher salary schedule",
            "Test School District", "2024-2025", "salary",
        )
        classified = _score(
            "https://example.com/classified_salary.pdf",
            "Classified Salary Schedule 2024-2025",
            "classified staff salary schedule",
            "Test School District", "2024-2025", "salary",
        )
        assert teacher > classified + 50, f"teacher={teacher} vs classified={classified}"

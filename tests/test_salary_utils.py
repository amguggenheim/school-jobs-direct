"""
Unit tests for salary utility functions and job title matching.

Covers:
  - utils.salary_utils: apply_experience_to_step, lane_sort_key, parse_filename_hint
  - storage.postgres_db: _parse_lane, _generate_job_id, resolve_floor_match_lane
  - utils.text_match: matches_any_title, is_excluded, get_exclusion_reason

Run with: pytest tests/test_salary_utils.py
"""
import pytest
from unittest.mock import MagicMock, patch
from utils.salary_utils import apply_experience_to_step, lane_sort_key, parse_filename_hint
from storage.postgres_db import _parse_lane, _generate_job_id, PostgresDB
from utils.text_match import matches_any_title, is_excluded, get_exclusion_reason


# ---------------------------------------------------------------------------
# apply_experience_to_step
# ---------------------------------------------------------------------------

_BVSD_BANDS = [
    {"min": 0,  "max": 7,   "step": 0},
    {"min": 8,  "max": 14,  "step": 1},
    {"min": 15, "max": 21,  "step": 2},
    {"min": 22, "max": 999, "step": 3},
]


class TestApplyExperienceToStep:
    """Tests for step-band experience conversion."""

    def test_no_mapping_returns_unchanged(self):
        assert apply_experience_to_step(10, {}) == 10
        assert apply_experience_to_step(0, {"other_key": "value"}) == 0

    def test_bvsd_first_band(self):
        assert apply_experience_to_step(0, {"experience_to_step": _BVSD_BANDS}) == 0
        assert apply_experience_to_step(5, {"experience_to_step": _BVSD_BANDS}) == 0
        assert apply_experience_to_step(7, {"experience_to_step": _BVSD_BANDS}) == 0

    def test_bvsd_second_band(self):
        assert apply_experience_to_step(8, {"experience_to_step": _BVSD_BANDS}) == 1
        assert apply_experience_to_step(10, {"experience_to_step": _BVSD_BANDS}) == 1
        assert apply_experience_to_step(14, {"experience_to_step": _BVSD_BANDS}) == 1

    def test_bvsd_third_band(self):
        assert apply_experience_to_step(15, {"experience_to_step": _BVSD_BANDS}) == 2
        assert apply_experience_to_step(18, {"experience_to_step": _BVSD_BANDS}) == 2
        assert apply_experience_to_step(21, {"experience_to_step": _BVSD_BANDS}) == 2

    def test_bvsd_fourth_band(self):
        assert apply_experience_to_step(22, {"experience_to_step": _BVSD_BANDS}) == 3
        assert apply_experience_to_step(33, {"experience_to_step": _BVSD_BANDS}) == 3
        assert apply_experience_to_step(40, {"experience_to_step": _BVSD_BANDS}) == 3

    def test_beyond_all_bands_returns_last_step(self):
        # 1000 is beyond max=999 — should fall through to last band's step
        sparse_bands = [{"min": 0, "max": 5, "step": 1}, {"min": 6, "max": 10, "step": 2}]
        assert apply_experience_to_step(999, {"experience_to_step": sparse_bands}) == 2

    def test_exact_band_boundaries_are_inclusive(self):
        bands = [{"min": 0, "max": 10, "step": 0}, {"min": 11, "max": 20, "step": 1}]
        assert apply_experience_to_step(10, {"experience_to_step": bands}) == 0
        assert apply_experience_to_step(11, {"experience_to_step": bands}) == 1


# ---------------------------------------------------------------------------
# lane_sort_key
# ---------------------------------------------------------------------------

class TestLaneSortKey:
    """Tests for lane sort ordering."""

    def test_ba_sorts_before_ba_plus_n(self):
        assert lane_sort_key("BA") < lane_sort_key("BA+15")
        assert lane_sort_key("BA+15") < lane_sort_key("BA+30")

    def test_ba_plus_n_sorts_before_ma(self):
        assert lane_sort_key("BA+45") < lane_sort_key("MA")

    def test_ma_sorts_before_ma_plus_n(self):
        assert lane_sort_key("MA") < lane_sort_key("MA+15")
        assert lane_sort_key("MA+15") < lane_sort_key("MA+30")
        assert lane_sort_key("MA+30") < lane_sort_key("MA+60")

    def test_ma_plus_n_sorts_before_eds(self):
        assert lane_sort_key("MA+90") < lane_sort_key("EdS")

    def test_eds_sorts_before_doc_family(self):
        assert lane_sort_key("EdS") < lane_sort_key("PhD")
        assert lane_sort_key("EdS") < lane_sort_key("DOC")
        assert lane_sort_key("EdS") < lane_sort_key("EdD")

    def test_doc_variants_all_sort_last(self):
        for doc in ("PhD", "DOC", "EdD"):
            assert lane_sort_key("MA+90") < lane_sort_key(doc)
            assert lane_sort_key("EdS") < lane_sort_key(doc)

    def test_unknown_lane_sorts_after_doc(self):
        assert lane_sort_key("PhD") < lane_sort_key("SomeWeirdLane")
        assert lane_sort_key("DOC") < lane_sort_key("Mystery")

    def test_full_ascending_sequence(self):
        lanes = ["MA+30", "PhD", "BA", "MA", "BA+15", "EdS", "MA+60", "BA+30"]
        sorted_lanes = sorted(lanes, key=lane_sort_key)
        assert sorted_lanes == ["BA", "BA+15", "BA+30", "MA", "MA+30", "MA+60", "EdS", "PhD"]

    def test_case_insensitive(self):
        # Same lane in different case should fall in the same bucket (first two elements match).
        # The 3rd element is the original string used as a tiebreaker, so full tuples differ.
        assert lane_sort_key("ba")[:2] == lane_sort_key("BA")[:2]
        assert lane_sort_key("ma+30")[:2] == lane_sort_key("MA+30")[:2]


# ---------------------------------------------------------------------------
# parse_filename_hint
# ---------------------------------------------------------------------------

class TestParseFilenameHint:
    """Tests for admin salary PDF filename parsing."""

    def test_standard_format(self):
        name, year = parse_filename_hint("Adams 12 Five Star - 2025-2026.pdf")
        assert name == "Adams 12 Five Star"
        assert year == "2025-2026"

    def test_simple_district(self):
        name, year = parse_filename_hint("Denver Public Schools - 2024-2025.pdf")
        assert name == "Denver Public Schools"
        assert year == "2024-2025"

    def test_en_dash_separator(self):
        # en-dash \u2013
        name, year = parse_filename_hint("Boulder Valley \u2013 2025-2026.pdf")
        assert name == "Boulder Valley"
        assert year == "2025-2026"

    def test_em_dash_separator(self):
        # em-dash \u2014
        name, year = parse_filename_hint("Cherry Creek \u2014 2025-2026.pdf")
        assert name == "Cherry Creek"
        assert year == "2025-2026"

    def test_no_year_returns_empty_strings(self):
        name, year = parse_filename_hint("salary_schedule.pdf")
        assert name == ""
        assert year == ""

    def test_no_extension(self):
        name, year = parse_filename_hint("Jefferson County - 2025-2026")
        assert name == "Jefferson County"
        assert year == "2025-2026"

    def test_whitespace_around_separator(self):
        name, year = parse_filename_hint("St Vrain Valley   -   2025-2026.pdf")
        assert name == "St Vrain Valley"
        assert year == "2025-2026"

    def test_district_with_numbers(self):
        name, year = parse_filename_hint("District 11 - 2025-2026.pdf")
        assert name == "District 11"
        assert year == "2025-2026"

    def test_empty_filename(self):
        name, year = parse_filename_hint("")
        assert name == ""
        assert year == ""


# ---------------------------------------------------------------------------
# _parse_lane (from postgres_db)
# ---------------------------------------------------------------------------

class TestParseLane:
    """Tests for education lane string parsing."""

    def test_bare_ba(self):
        assert _parse_lane("BA") == ("BA", None)

    def test_bare_ma(self):
        assert _parse_lane("MA") == ("MA", None)

    def test_ba_with_credits(self):
        assert _parse_lane("BA+15") == ("BA", 15)
        assert _parse_lane("BA+30") == ("BA", 30)

    def test_ma_with_credits(self):
        assert _parse_lane("MA+30") == ("MA", 30)
        assert _parse_lane("MA+60") == ("MA", 60)
        assert _parse_lane("MA+90") == ("MA", 90)

    def test_doctoral_lanes(self):
        assert _parse_lane("PhD") == ("PhD", None)
        assert _parse_lane("DOC") == ("DOC", None)
        assert _parse_lane("EdD") == ("EdD", None)
        assert _parse_lane("EdS") == ("EdS", None)

    def test_unrecognised_returns_original(self):
        assert _parse_lane("SomeLane") == ("SomeLane", None)
        assert _parse_lane("Non-Masters") == ("Non-Masters", None)

    def test_whitespace_stripped(self):
        assert _parse_lane("  MA+30  ") == ("MA", 30)
        assert _parse_lane("  BA  ") == ("BA", None)


# ---------------------------------------------------------------------------
# _generate_job_id (from postgres_db)
# ---------------------------------------------------------------------------

class TestGenerateJobId:
    """Tests for deterministic job ID generation."""

    def test_same_inputs_same_id(self):
        id1 = _generate_job_id("Denver Public Schools", "Math Teacher", "", "Washington Park")
        id2 = _generate_job_id("Denver Public Schools", "Math Teacher", "", "Washington Park")
        assert id1 == id2

    def test_different_title_different_id(self):
        id1 = _generate_job_id("Denver", "Math Teacher", "", "")
        id2 = _generate_job_id("Denver", "Science Teacher", "", "")
        assert id1 != id2

    def test_different_district_different_id(self):
        id1 = _generate_job_id("Denver", "Math Teacher", "", "")
        id2 = _generate_job_id("Aurora", "Math Teacher", "", "")
        assert id1 != id2

    def test_different_location_different_id(self):
        # Same role at two different schools = different job IDs
        id1 = _generate_job_id("Denver", "Math Teacher", "", "South High School")
        id2 = _generate_job_id("Denver", "Math Teacher", "", "North High School")
        assert id1 != id2

    def test_url_does_not_affect_id(self):
        # URL is intentionally excluded from hash (same posting at different URL = same job)
        id1 = _generate_job_id("Denver", "Math Teacher", "https://old.example.com/job/1", "")
        id2 = _generate_job_id("Denver", "Math Teacher", "https://new.example.com/job/2", "")
        assert id1 == id2

    def test_case_insensitive(self):
        id1 = _generate_job_id("Denver Public Schools", "Math Teacher", "", "")
        id2 = _generate_job_id("DENVER PUBLIC SCHOOLS", "MATH TEACHER", "", "")
        assert id1 == id2

    def test_returns_hex_string(self):
        job_id = _generate_job_id("Denver", "Teacher", "", "")
        assert isinstance(job_id, str)
        assert all(c in "0123456789abcdef" for c in job_id)
        assert len(job_id) == 64  # SHA-256 = 64 hex chars


# ---------------------------------------------------------------------------
# matches_any_title and exclusion logic (from utils.text_match)
# ---------------------------------------------------------------------------

# Minimal title_categories dict that mirrors the structure from job_titles.txt
_CATEGORIES = {
    "executive": ["superintendent", "deputy superintendent"],
    "school_admin": ["principal", "assistant principal", "dean of students"],
    "instructional_coach": ["instructional coach", "literacy coach", "math coach"],
    "elementary": ["elementary", "kindergarten", "1st grade", "dual language teacher"],
    "secondary": ["middle school", "high school", "math teacher", "science teacher"],
    "early_childhood": ["early childhood", "preschool teacher", "pre-k teacher"],
    "sped/interventionist": ["special education", "intervention", "learning specialist"],
    "student_support": ["counselor", "social worker", "psychologist"],
    "_exclusions": ["coach", "substitute", "paraeducator", "custodian", "maintenance", "campus supervisor"],
}


class TestMatchesAnyTitle:
    """Tests for job title categorization logic."""

    def test_elementary_match(self):
        assert matches_any_title("3rd Grade Elementary Teacher", _CATEGORIES) == "elementary"

    def test_secondary_match(self):
        assert matches_any_title("High School Math Teacher", _CATEGORIES) == "secondary"

    def test_admin_beats_elementary(self):
        # "Principal, Elementary" — admin must win over the location hint
        assert matches_any_title("Principal, Elementary School", _CATEGORIES) == "school_admin"

    def test_admin_beats_secondary(self):
        assert matches_any_title("Assistant Principal - High School", _CATEGORIES) == "school_admin"

    def test_coach_override_for_instructional_coach(self):
        # "instructional coach" is phase 1 — wins before exclusion check
        result = matches_any_title("Instructional Coach, Elementary", _CATEGORIES)
        assert result == "instructional_coach"

    def test_early_childhood_match(self):
        assert matches_any_title("Early Childhood Teacher", _CATEGORIES) is not None

    def test_sped_match(self):
        assert matches_any_title("Special Education Teacher", _CATEGORIES) == "sped/interventionist"

    def test_student_support_match(self):
        assert matches_any_title("School Counselor", _CATEGORIES) == "student_support"

    def test_no_match_returns_none(self):
        result = matches_any_title("Custodian", _CATEGORIES)
        assert result is None

    def test_executive_match(self):
        assert matches_any_title("Superintendent of Schools", _CATEGORIES) == "executive"

    def test_location_hint_contributes_to_match(self):
        # Title alone doesn't match, but location contains "elementary"
        result = matches_any_title("Teacher", _CATEGORIES, location="Lincoln Elementary School")
        assert result == "elementary"

    def test_case_insensitive(self):
        assert matches_any_title("HIGH SCHOOL MATH TEACHER", _CATEGORIES) == "secondary"
        assert matches_any_title("PRINCIPAL", _CATEGORIES) == "school_admin"


class TestIsExcluded:
    """Tests for job exclusion logic."""

    def test_substitute_is_excluded(self):
        assert is_excluded("Substitute Teacher", _CATEGORIES) is True

    def test_coach_is_excluded(self):
        assert is_excluded("Head Football Coach", _CATEGORIES) is True

    def test_regular_teacher_not_excluded(self):
        assert is_excluded("5th Grade Teacher", _CATEGORIES) is False

    def test_paraeducator_excluded(self):
        assert is_excluded("Paraeducator, Special Education", _CATEGORIES) is True

    def test_returns_exclusion_reason(self):
        reason = get_exclusion_reason("Substitute Teacher", _CATEGORIES)
        assert reason == "substitute"

    def test_returns_none_when_not_excluded(self):
        reason = get_exclusion_reason("Elementary Teacher", _CATEGORIES)
        assert reason is None

    def test_exclusion_via_location(self):
        # "maintenance" in the location triggers exclusion
        assert is_excluded("Worker", _CATEGORIES, location="Maintenance Building") is True


class TestExclusionAllowlist:
    """Tests for the allowlist that overrides exclusions."""

    def test_instructional_coach_not_excluded_despite_coach_term(self):
        # "instructional coach" is in the _ALLOWLIST in text_match.py
        # so it should NOT be excluded even though "coach" is an exclusion term
        assert is_excluded("Instructional Coach", _CATEGORIES) is False

    def test_instructional_coaching_not_excluded(self):
        assert is_excluded("Instructional Coaching Specialist", _CATEGORIES) is False

    def test_campus_supervisor_excluded(self):
        assert is_excluded("Campus Supervisor NEW", _CATEGORIES) is True

    def test_campus_supervisor_case_insensitive(self):
        assert is_excluded("campus supervisor", _CATEGORIES) is True


# ---------------------------------------------------------------------------
# COLI Index Math Verification
# ---------------------------------------------------------------------------

class TestColiMath:
    """Verify COLI indices and adjustment formula are mathematically correct."""

    # MIT Living Wage (1 Adult, 0 Children) — fetched 2026-03-13
    MIT_WAGES = {
        "Denver": 26.63, "Jefferson": 27.34, "Arapahoe": 27.09, "Douglas": 30.40,
        "Adams": 26.52, "Boulder": 27.09, "Larimer": 26.76, "Weld": 24.60,
        "El Paso": 24.15, "Mesa": 21.63, "Pueblo": 21.05, "Montrose": 22.34,
        "Delta": 22.07, "Eagle": 29.41, "Summit": 29.73, "Pitkin": 28.21,
        "Garfield": 25.73, "Routt": 29.95, "La Plata": 25.46, "Gunnison": 23.28,
        "Teller": 23.49, "Elbert": 26.39, "San Miguel": 25.37,
    }

    EXPECTED_INDICES = {
        "Denver": 100, "Jefferson": 103, "Arapahoe": 102, "Douglas": 114,
        "Adams": 100, "Boulder": 102, "Larimer": 100, "Weld": 92,
        "El Paso": 91, "Mesa": 81, "Pueblo": 79, "Montrose": 84,
        "Delta": 83, "Eagle": 110, "Summit": 112, "Pitkin": 106,
        "Garfield": 97, "Routt": 112, "La Plata": 96, "Gunnison": 87,
        "Teller": 88, "Elbert": 99, "San Miguel": 95,
    }

    DENVER_WAGE = 26.63

    def test_all_indices_match_mit_data(self):
        """Every COLI index should equal round(county_wage / denver_wage * 100)."""
        for county, wage in self.MIT_WAGES.items():
            calculated = round((wage / self.DENVER_WAGE) * 100)
            expected = self.EXPECTED_INDICES[county]
            assert calculated == expected, (
                f"{county}: MIT wage {wage} -> index {calculated}, expected {expected}"
            )

    def test_denver_is_baseline_100(self):
        assert self.EXPECTED_INDICES["Denver"] == 100

    def test_adjustment_formula_expensive_area(self):
        """Douglas (114): $62,000 * (100/114) = $54,386."""
        salary = 62000
        coli = 114
        adjusted = round(salary * (100 / coli))
        assert adjusted == 54386

    def test_adjustment_formula_cheap_area(self):
        """Pueblo (79): $55,000 * (100/79) = $69,620."""
        salary = 55000
        coli = 79
        adjusted = round(salary * (100 / coli))
        assert adjusted == 69620

    def test_adjustment_formula_baseline(self):
        """Denver (100): no adjustment."""
        salary = 60000
        coli = 100
        adjusted = round(salary * (100 / coli))
        assert adjusted == 60000

    def test_adjustment_with_stipends(self):
        """El Paso (91): $53,000 * (100/91) = $58,242."""
        salary = 53000
        coli = 91
        adjusted = round(salary * (100 / coli))
        assert adjusted == 58242

    def test_tooltip_claim_pueblo_21_percent_cheaper(self):
        """Tooltip says Pueblo is 21% less expensive than Denver."""
        assert 100 - self.EXPECTED_INDICES["Pueblo"] == 21

    def test_tooltip_claim_douglas_14_percent_more_expensive(self):
        """Tooltip says Douglas is 14% more expensive than Denver."""
        assert self.EXPECTED_INDICES["Douglas"] - 100 == 14

    def test_cheap_area_has_higher_purchasing_power(self):
        """A lower salary in a cheap area can beat a higher salary in an expensive area."""
        pueblo_salary = 55000
        douglas_salary = 62000
        pueblo_adj = round(pueblo_salary * (100 / 79))
        douglas_adj = round(douglas_salary * (100 / 114))
        assert pueblo_adj > douglas_adj, (
            f"Pueblo ${pueblo_salary} (adj ${pueblo_adj}) should beat "
            f"Douglas ${douglas_salary} (adj ${douglas_adj})"
        )


# ---------------------------------------------------------------------------
# resolve_floor_match_lane (from postgres_db)
# ---------------------------------------------------------------------------

class TestResolveFloorMatchLane:
    """Tests for floor-match lane resolution with mocked DB cursor."""

    @pytest.fixture(autouse=True)
    def setup_db(self):
        """Create a PostgresDB instance with mocked connection pool."""
        with patch.object(PostgresDB, "__init__", lambda self: None):
            self.db = PostgresDB()
            self.mock_cur = MagicMock()
            self.mock_ctx = MagicMock()
            self.mock_ctx.__enter__ = MagicMock(return_value=self.mock_cur)
            self.mock_ctx.__exit__ = MagicMock(return_value=False)
            self.db._cursor = MagicMock(return_value=self.mock_ctx)

    def test_ba_plus_22_matches_ba_plus_18(self):
        """BA+22 credits should floor-match to BA+18."""
        self.mock_cur.fetchone.return_value = ("BA+18",)
        result = self.db.resolve_floor_match_lane("DPS", "2025-2026", "BA", 22)
        assert result == "BA+18"
        # Verify the query passed effective_credits=22
        call_args = self.mock_cur.execute.call_args
        assert call_args[0][1] == ("DPS", "2025-2026", "BA", 22)

    def test_ma_plus_50_matches_ma_plus_45(self):
        """MA+50 credits should floor-match to MA+45."""
        self.mock_cur.fetchone.return_value = ("MA+45",)
        result = self.db.resolve_floor_match_lane("JeffCo", "2025-2026", "MA", 50)
        assert result == "MA+45"

    def test_exact_credit_match(self):
        """MA+30 credits should match MA+30 exactly."""
        self.mock_cur.fetchone.return_value = ("MA+30",)
        result = self.db.resolve_floor_match_lane("DPS", "2025-2026", "MA", 30)
        assert result == "MA+30"

    def test_phd_with_none_credits(self):
        """PhD with credits=None should pass effective_credits=0."""
        self.mock_cur.fetchone.return_value = ("PhD",)
        result = self.db.resolve_floor_match_lane("BVSD", "2025-2026", "PhD", None)
        assert result == "PhD"
        call_args = self.mock_cur.execute.call_args
        assert call_args[0][1] == ("BVSD", "2025-2026", "PhD", 0)

    def test_no_matching_lane_returns_none(self):
        """No qualifying lane should return None."""
        self.mock_cur.fetchone.return_value = None
        result = self.db.resolve_floor_match_lane("DPS", "2025-2026", "EdD", 10)
        assert result is None

    def test_zero_credits(self):
        """BA with 0 credits should match base BA lane."""
        self.mock_cur.fetchone.return_value = ("BA",)
        result = self.db.resolve_floor_match_lane("DPS", "2025-2026", "BA", 0)
        assert result == "BA"
        call_args = self.mock_cur.execute.call_args
        assert call_args[0][1] == ("DPS", "2025-2026", "BA", 0)

    def test_ba_with_few_credits_below_first_threshold(self):
        """BA+5 when lowest lane is BA+15 should fall back to base BA."""
        self.mock_cur.fetchone.return_value = ("BA",)
        result = self.db.resolve_floor_match_lane("Aurora", "2025-2026", "BA", 5)
        assert result == "BA"

    def test_query_uses_correct_sql_structure(self):
        """Verify the SQL query orders by lane_credits DESC NULLS LAST."""
        self.mock_cur.fetchone.return_value = ("MA+60",)
        self.db.resolve_floor_match_lane("Cherry Creek", "2025-2026", "MA", 65)
        sql = self.mock_cur.execute.call_args[0][0]
        assert "ORDER BY lane_credits DESC NULLS LAST" in sql
        assert "LIMIT 1" in sql

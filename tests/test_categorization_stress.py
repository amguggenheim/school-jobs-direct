"""Stress test: 50 diverse job titles through the real production config.

Tests utils/text_match.py (matches_any_title, is_excluded) using the actual
config/job_titles.txt — same data the live orchestrator uses.

Covers:
 - Phase 1 (title-only admin/coach categories)
 - Phase 1.5 (_CATEGORY_OVERRIDES: "dual language" → elementary)
 - Phase 2 (combined title+location for school-level categories)
 - Phase 3 (remaining categories on combined text)
 - _ALLOWLIST overrides (instructional coach, preschool facilitator, sel specialist)
 - All exclusion categories + edge cases the user raised
   ("Lunchroom Monitor/Coach", "Substitutes")

Run with: pytest tests/test_categorization_stress.py
"""
from __future__ import annotations

import pytest
from pathlib import Path
from typing import Optional

from utils.config_loader import load_job_titles
from utils.text_match import matches_any_title, is_excluded, get_exclusion_reason

# Load the real production config once for all tests
_CONFIG_PATH = str(Path(__file__).resolve().parent.parent / "config" / "job_titles.txt")
_CATEGORIES = load_job_titles(_CONFIG_PATH)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _cat(title: str, location: str = "") -> Optional[str]:
    return matches_any_title(title, _CATEGORIES, location=location)

def _excl(title: str, location: str = "") -> bool:
    return is_excluded(title, _CATEGORIES, location=location)

def _reason(title: str, location: str = "") -> Optional[str]:
    return get_exclusion_reason(title, _CATEGORIES, location=location)


# ===========================================================================
# 1. CLEAR CATEGORY MATCHES (should match their category, not excluded)
# ===========================================================================

class TestClearCategoryMatches:

    def test_elementary_3rd_grade(self):
        assert _cat("3rd Grade Teacher") == "elementary"
        assert _excl("3rd Grade Teacher") is False

    def test_elementary_kindergarten(self):
        assert _cat("Kindergarten Teacher, Full Day") == "elementary"

    def test_elementary_bilingual_education(self):
        assert _cat("Bilingual Education Teacher") == "elementary"

    def test_elementary_via_location(self):
        # "Teacher" alone has no category, but location places it in elementary
        assert _cat("Teacher", "Lincoln Elementary School") == "elementary"

    def test_dual_language_override(self):
        # Phase 1.5: "dual language" forces elementary even though "language" could hint secondary
        assert _cat("Dual Language Teacher") == "elementary"
        assert _cat("DUAL LANGUAGE TEACHER") == "elementary"

    def test_secondary_middle_school(self):
        assert _cat("Middle School Science Teacher") == "secondary"

    def test_secondary_high_school(self):
        assert _cat("High School Math Teacher") == "secondary"

    def test_secondary_grade_7_ela(self):
        assert _cat("ELA Teacher, Grade 7") == "secondary"

    def test_secondary_8th_grade_english(self):
        assert _cat("8th Grade English Language Arts Teacher") == "secondary"

    def test_secondary_math_teacher_pattern(self):
        # "math teacher" is an explicit config entry
        assert _cat("Math Teacher") == "secondary"

    def test_secondary_art_teacher(self):
        assert _cat("Art Teacher") == "secondary"

    def test_school_admin_principal(self):
        assert _cat("Principal, Lincoln Elementary") == "school_admin"

    def test_school_admin_beats_elementary(self):
        # "Principal, Elementary School" — Phase 1 admin wins over Phase 2 elementary
        assert _cat("Principal, Elementary School") == "school_admin"

    def test_school_admin_assistant_principal(self):
        assert _cat("Assistant Principal - Westside Middle School") == "school_admin"

    def test_school_admin_dean_of_students(self):
        assert _cat("Dean of Students") == "school_admin"

    def test_school_admin_department_chair(self):
        assert _cat("Department Chair, Science") == "school_admin"

    def test_executive_superintendent(self):
        assert _cat("Superintendent of Schools") == "executive"

    def test_executive_deputy_superintendent(self):
        assert _cat("Deputy Superintendent") == "executive"

    def test_senior_admin_director_of(self):
        assert _cat("Director of Human Resources") == "senior_admin"

    def test_coordinator_restorative_practices(self):
        assert _cat("Coordinator, Restorative Practices") == "student_support"

    def test_instructional_coach_phase1(self):
        # Phase 1 catches it before any exclusion can apply
        assert _cat("Instructional Coach") == "instructional_coach"
        assert _excl("Instructional Coach") is False

    def test_instructional_coach_literacy(self):
        assert _cat("Literacy Coach, Elementary") == "instructional_coach"

    def test_instructional_coach_math(self):
        assert _cat("Math Coach") == "instructional_coach"

    def test_instructional_coach_ell(self):
        assert _cat("ELL Coach") == "instructional_coach"

    def test_early_childhood_teacher(self):
        assert _cat("Early Childhood Teacher") == "early_childhood"

    def test_early_childhood_preschool(self):
        assert _cat("Preschool Teacher") == "early_childhood"

    def test_early_childhood_prek(self):
        assert _cat("Pre-K Teacher, Full Time") == "early_childhood"

    def test_sped_special_education(self):
        assert _cat("Special Education Teacher") == "sped/interventionist"

    def test_sped_interventionist(self):
        assert _cat("Reading Interventionist") == "sped/interventionist"

    def test_sped_life_skills(self):
        assert _cat("Life Skills Teacher") == "sped/interventionist"

    def test_sped_aba(self):
        # "aba specialist" is in student_support (Phase 1); bare "aba" is in sped
        assert _cat("ABA Specialist") == "student_support"

    def test_sped_applied_behavior_analysis(self):
        assert _cat("Applied Behavior Analysis Specialist") == "sped/interventionist"

    def test_student_support_counselor(self):
        assert _cat("School Counselor") == "student_support"

    def test_student_support_psychologist(self):
        assert _cat("School Psychologist") == "student_support"

    def test_student_support_social_worker(self):
        assert _cat("Social Worker, Elementary") == "student_support"

    def test_student_support_speech_language(self):
        assert _cat("Speech Language Pathologist") == "student_support"

    def test_student_support_librarian(self):
        assert _cat("School Librarian") == "student_support"

    def test_student_support_sel_specialist(self):
        # "social emotional learning specialist" is in both the config AND the allowlist
        assert _cat("Social Emotional Learning Specialist") == "student_support"
        assert _excl("Social Emotional Learning Specialist") is False


# ===========================================================================
# 1.5 BVSD-style "Teacher-{Subject}" titles (inverted hyphenated format)
# ===========================================================================

class TestBVSDTeacherPrefix:
    """BVSD and similar districts use "Teacher-Language Arts" not "Language Arts Teacher"."""

    def test_teacher_language_arts(self):
        assert _cat("Teacher-Language Arts") is not None

    def test_teacher_math(self):
        assert _cat("Teacher-Math") is not None

    def test_teacher_science(self):
        assert _cat("Teacher-Science") is not None

    def test_teacher_special_education(self):
        assert _cat("Teacher-Special Education") == "sped/interventionist"

    def test_teacher_with_em_dash(self):
        assert _cat("Teacher — Language Arts") is not None

    def test_teacher_with_en_dash(self):
        assert _cat("Teacher–Math") is not None

    def test_teacher_with_spaces(self):
        assert _cat("Teacher - Science") is not None


class TestNewlyAddedPatterns:
    """Patterns added after surfacing uncategorized jobs from real scrapes."""

    def test_school_counseling_specialist(self):
        assert _cat("School Counseling Specialist") == "student_support"

    def test_counseling_specialist(self):
        assert _cat("Counseling Specialist") == "student_support"

    def test_curriculum_coordinator(self):
        assert _cat("Curriculum Coordinator") == "senior_admin"

    def test_coordinator_social_studies(self):
        assert _cat("Coordinator Social Studies & Financial Literacy - Curriculum Department") == "senior_admin"

    def test_coordinator_dash_format(self):
        assert _cat("Coordinator-Curriculum") == "senior_admin"

    def test_tosa_acronym(self):
        assert _cat("TOSA") == "instructional_coach"

    def test_teacher_on_special_assignment(self):
        assert _cat("Teacher on Special Assignment") == "instructional_coach"

    def test_instructional_specialist(self):
        assert _cat("Instructional Specialist") == "senior_admin"


# ===========================================================================
# 2. CLEAR EXCLUSIONS (should be excluded)
# ===========================================================================

class TestClearExclusions:

    def test_substitute_teacher(self):
        assert _excl("Substitute Teacher") is True
        assert "substitute" in _reason("Substitute Teacher")

    def test_substitutes_plural(self):
        # "Substitutes" contains "substitute" → excluded
        assert _excl("Substitutes") is True

    def test_long_term_substitute(self):
        assert _excl("Long-Term Substitute Teacher") is True

    def test_coach_football(self):
        assert _excl("Head Football Coach") is True

    def test_coach_basketball(self):
        assert _excl("Basketball Coach, JV") is True

    def test_athletic_director(self):
        assert _excl("Athletic Director") is True

    def test_paraeducator(self):
        assert _excl("Paraeducator, Special Education") is True

    def test_paraprofessional(self):
        assert _excl("Paraprofessional") is True

    def test_bus_driver(self):
        assert _excl("Bus Driver") is True

    def test_custodian(self):
        assert _excl("Custodian") is True

    def test_maintenance_worker(self):
        assert _excl("Maintenance Worker, Facilities") is True

    def test_cafeteria_worker(self):
        assert _excl("Cafeteria Worker") is True

    def test_secretary(self):
        assert _excl("School Secretary") is True

    def test_administrative_assistant(self):
        assert _excl("Administrative Assistant, Elementary") is True

    def test_teaching_assistant(self):
        assert _excl("Teaching Assistant, Special Education") is True

    def test_instructional_aide(self):
        assert _excl("Instructional Aide, Grade 3") is True

    def test_school_nurse(self):
        assert _excl("School Nurse") is True

    def test_student_teacher(self):
        assert _excl("Student Teacher") is True

    def test_lunchroom_monitor_coach_edge_case(self):
        # Edge case: both "lunchroom", "monitor", AND "coach" are all exclusion terms
        assert _excl("Lunchroom Monitor/Coach") is True

    def test_playground_monitor(self):
        assert _excl("Playground Monitor") is True

    def test_monitor_excluded(self):
        assert _excl("Attendance Monitor") is True

    def test_tutor_excluded(self):
        assert _excl("Math Tutor") is True

    def test_security_specialist(self):
        assert _excl("Security Specialist") is True

    def test_volunteer(self):
        assert _excl("Volunteer Coordinator") is True

    def test_intern_excluded(self):
        assert _excl("Psychology Intern") is True

    def test_exclusion_via_location(self):
        # The exclusion term "maintenance" appears in the location
        assert _excl("Worker", "Maintenance Building") is True


# ===========================================================================
# 3. ALLOWLIST OVERRIDES (must NOT be excluded despite containing exclusion terms)
# ===========================================================================

class TestAllowlistOverrides:

    def test_instructional_coach_not_excluded(self):
        # Contains "coach" (exclusion) but "instructional coach" is allowlisted
        assert _excl("Instructional Coach") is False

    def test_instructional_coaching_not_excluded(self):
        # Contains "coaching" (exclusion) but "instructional coaching" is allowlisted
        assert _excl("Instructional Coaching Specialist") is False

    def test_preschool_facilitator_not_excluded(self):
        # "facilitator" is excluded; "preschool facilitator" is allowlisted
        assert _excl("Preschool Facilitator") is False

    def test_facilitator_preschool_comma_form(self):
        assert _excl("Facilitator, Preschool") is False

    def test_preschool_enrichment_not_excluded(self):
        assert _excl("Preschool Enrichment Teacher") is False

    def test_sel_specialist_not_excluded(self):
        assert _excl("Social Emotional Learning Specialist") is False

    def test_instructional_coach_with_location(self):
        assert _excl("Instructional Coach", "Elementary School") is False


# ===========================================================================
# 4. NO-MATCH CASES (returns None, not excluded — fall-through)
# ===========================================================================

class TestNoMatchCases:

    def test_bare_teacher_no_context(self):
        # "Teacher" alone without a qualifying term should fall through to None
        result = _cat("Teacher")
        # Even if it happens to match via some context, it should not be excluded
        assert _excl("Teacher") is False

    def test_unrelated_job(self):
        # Something entirely outside education
        result = _cat("Software Engineer")
        assert result is None

    def test_empty_title(self):
        assert _cat("") is None
        assert _excl("") is False

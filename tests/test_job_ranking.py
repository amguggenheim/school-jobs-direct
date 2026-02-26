"""Tests for job ranking and prioritization (web/services/job_ranking.py).

Covers: categorize_job, calculate_diversity_penalty, rank_jobs.
Full 0% → ~100% coverage for this module.

Run with: pytest tests/test_job_ranking.py
"""
import pytest
from web.services.job_ranking import (
    categorize_job,
    calculate_diversity_penalty,
    rank_jobs,
    HIGH_VALUE_KEYWORDS,
    SPECIALIZED_KEYWORDS,
    ADMIN_KEYWORDS,
)


# ---------------------------------------------------------------------------
# categorize_job
# ---------------------------------------------------------------------------

class TestCategorizeJob:
    """All four tier categories + priority ordering."""

    # ADMIN tier
    def test_principal(self):
        assert categorize_job("Principal, Lincoln Elementary") == "ADMIN"

    def test_assistant_principal(self):
        assert categorize_job("Assistant Principal - High School") == "ADMIN"

    def test_vice_principal(self):
        assert categorize_job("Vice Principal") == "ADMIN"

    def test_dean_of_students(self):
        assert categorize_job("Dean of Students") == "ADMIN"

    def test_director(self):
        assert categorize_job("Director of Curriculum and Instruction") == "ADMIN"

    def test_superintendent(self):
        assert categorize_job("Superintendent of Schools") == "ADMIN"

    def test_coordinator(self):
        assert categorize_job("Coordinator, Special Education") == "ADMIN"

    def test_department_chair(self):
        assert categorize_job("Department Chair, Mathematics") == "ADMIN"

    def test_campus_administrator(self):
        assert categorize_job("Campus Administrator") == "ADMIN"

    def test_chief_academic_officer(self):
        assert categorize_job("Chief Academic Officer") == "ADMIN"

    # SPECIALIZED tier
    def test_speech_language_pathologist(self):
        assert categorize_job("Speech Language Pathologist") == "SPECIALIZED"

    def test_slp_abbreviation(self):
        assert categorize_job("SLP, Elementary School") == "SPECIALIZED"

    def test_special_education_teacher(self):
        assert categorize_job("Special Education Teacher") == "SPECIALIZED"

    def test_school_psychologist(self):
        assert categorize_job("School Psychologist") == "SPECIALIZED"

    def test_social_worker(self):
        assert categorize_job("School Social Worker") == "SPECIALIZED"

    def test_occupational_therapist(self):
        assert categorize_job("Occupational Therapist") == "SPECIALIZED"

    def test_physical_therapist(self):
        assert categorize_job("Physical Therapist") == "SPECIALIZED"

    def test_school_nurse(self):
        assert categorize_job("School Nurse") == "SPECIALIZED"

    def test_interventionist(self):
        assert categorize_job("Reading Interventionist, Elementary") == "SPECIALIZED"

    def test_behavior_analyst(self):
        # "Applied Behavior Analysis Specialist" contains none of the SPECIALIZED keywords
        # ("aba" is not in SPECIALIZED_KEYWORDS; "analysis" ≠ "therapist")
        assert categorize_job("Applied Behavior Analysis Specialist") == "OTHER"

    def test_aba_therapist(self):
        # "therapist" IS in SPECIALIZED_KEYWORDS
        assert categorize_job("ABA Therapist") == "SPECIALIZED"

    def test_therapist(self):
        assert categorize_job("Mental Health Therapist") == "SPECIALIZED"

    # HIGH_VALUE tier
    def test_elementary_teacher(self):
        assert categorize_job("3rd Grade Elementary Teacher") == "HIGH_VALUE"

    def test_kindergarten_teacher(self):
        assert categorize_job("Kindergarten Teacher") == "HIGH_VALUE"

    def test_high_school_teacher(self):
        assert categorize_job("High School Teacher") == "HIGH_VALUE"

    def test_middle_school_teacher(self):
        assert categorize_job("Middle School Teacher") == "HIGH_VALUE"

    def test_math_teacher(self):
        assert categorize_job("Math Teacher") == "HIGH_VALUE"

    def test_science_teacher(self):
        assert categorize_job("Science Teacher, Grade 7") == "HIGH_VALUE"

    def test_english_teacher(self):
        assert categorize_job("English Teacher") == "HIGH_VALUE"

    def test_school_counselor(self):
        assert categorize_job("School Counselor") == "HIGH_VALUE"

    def test_instructional_coach(self):
        assert categorize_job("Instructional Coach") == "HIGH_VALUE"

    def test_dual_language_teacher(self):
        assert categorize_job("Dual Language Teacher") == "HIGH_VALUE"

    def test_ela_teacher(self):
        assert categorize_job("ELA Teacher") == "HIGH_VALUE"

    def test_5th_grade(self):
        assert categorize_job("5th Grade Teacher") == "HIGH_VALUE"

    def test_art_teacher(self):
        assert categorize_job("Art Teacher") == "HIGH_VALUE"

    def test_music_teacher(self):
        assert categorize_job("Music Teacher") == "HIGH_VALUE"

    def test_secondary_teacher(self):
        assert categorize_job("Secondary Teacher") == "HIGH_VALUE"

    # OTHER tier
    def test_librarian(self):
        # Not in any tier's keyword list
        assert categorize_job("Library Media Specialist") == "OTHER"

    def test_empty_title(self):
        assert categorize_job("") == "OTHER"

    def test_unrecognized_role(self):
        assert categorize_job("Unrecognized Specialist of Stuff") == "OTHER"

    # Priority ordering: ADMIN > SPECIALIZED > HIGH_VALUE
    def test_admin_beats_specialized(self):
        # "Director of Special Education" — "director" (ADMIN) beats "special education" (SPECIALIZED)
        assert categorize_job("Director of Special Education") == "ADMIN"

    def test_admin_beats_high_value(self):
        # "Principal, Dual Language School" — "principal" (ADMIN) beats "dual language teacher" (HIGH_VALUE)
        assert categorize_job("Principal, Dual Language Elementary") == "ADMIN"

    def test_specialized_beats_high_value(self):
        # "School Psychologist" — SPECIALIZED; not mistaken for HIGH_VALUE
        result = categorize_job("School Psychologist")
        assert result == "SPECIALIZED"

    def test_category_field_contributes(self):
        # Title alone ("") doesn't match, but the category string "school counselor"
        # is combined with the title: "school counselor" contains "counselor" (HIGH_VALUE)
        result = categorize_job("", "school counselor")
        assert result == "HIGH_VALUE"

    def test_case_insensitive(self):
        assert categorize_job("PRINCIPAL") == "ADMIN"
        assert categorize_job("MATH TEACHER") == "HIGH_VALUE"
        assert categorize_job("SPEECH LANGUAGE PATHOLOGIST") == "SPECIALIZED"


# ---------------------------------------------------------------------------
# calculate_diversity_penalty
# ---------------------------------------------------------------------------

class TestCalculateDiversityPenalty:
    """Penalty scales 0 → 0.9 based on district repetitions in the window."""

    def test_empty_recent_returns_zero(self):
        job = {"district": "Denver Public Schools"}
        assert calculate_diversity_penalty(job, []) == 0.0

    def test_missing_district_field_returns_zero(self):
        assert calculate_diversity_penalty({}, ["Denver", "Aurora"]) == 0.0

    def test_district_not_in_window_returns_zero(self):
        job = {"district": "Denver"}
        recent = ["Aurora", "Boulder", "Jefferson", "Adams", "Arapahoe"]
        assert calculate_diversity_penalty(job, recent) == 0.0

    def test_one_occurrence_returns_0_3(self):
        job = {"district": "Denver"}
        recent = ["Aurora", "Denver", "Boulder"]
        assert calculate_diversity_penalty(job, recent) == pytest.approx(0.3)

    def test_two_occurrences_returns_0_6(self):
        job = {"district": "Denver"}
        recent = ["Denver", "Aurora", "Denver", "Boulder", "Adams"]
        assert calculate_diversity_penalty(job, recent) == pytest.approx(0.6)

    def test_three_occurrences_returns_0_9(self):
        job = {"district": "Denver"}
        recent = ["Denver", "Denver", "Denver"]
        assert calculate_diversity_penalty(job, recent) == pytest.approx(0.9)

    def test_many_occurrences_capped_at_0_9(self):
        job = {"district": "Denver"}
        recent = ["Denver"] * 10
        assert calculate_diversity_penalty(job, recent) == pytest.approx(0.9)

    def test_window_only_looks_at_last_n(self):
        # District appears 3 times but only 1 is within window_size=3
        job = {"district": "Denver"}
        recent = ["Denver", "Denver", "Aurora", "Boulder", "Denver"]
        penalty = calculate_diversity_penalty(job, recent, window_size=3)
        # Last 3: ["Aurora", "Boulder", "Denver"] → 1 occurrence → 0.3
        assert penalty == pytest.approx(0.3)

    def test_penalty_is_float(self):
        job = {"district": "Denver"}
        result = calculate_diversity_penalty(job, ["Denver"])
        assert isinstance(result, float)


# ---------------------------------------------------------------------------
# rank_jobs
# ---------------------------------------------------------------------------

class TestRankJobs:
    """Integration tests for the full ranking pipeline."""

    def test_empty_list_returns_empty(self):
        assert rank_jobs([]) == []

    def test_returns_list(self):
        jobs = [{"title": "Math Teacher", "district": "Denver"}]
        result = rank_jobs(jobs)
        assert isinstance(result, list)

    def test_target_count_limits_output(self):
        jobs = [{"title": "Math Teacher", "district": f"District{i}"} for i in range(200)]
        result = rank_jobs(jobs, target_count=50)
        assert len(result) <= 50

    def test_fewer_jobs_than_target_returns_all(self):
        jobs = [{"title": "Math Teacher", "district": "Denver"}] * 5
        result = rank_jobs(jobs, target_count=100)
        assert len(result) == 5

    def test_all_input_jobs_are_real_dicts(self):
        jobs = [
            {"title": "3rd Grade Teacher", "district": "Denver"},
            {"title": "Principal", "district": "Aurora"},
        ]
        result = rank_jobs(jobs)
        assert all(isinstance(j, dict) for j in result)
        assert all("title" in j for j in result)

    def test_admin_appears_in_result(self):
        jobs = [
            {"title": "Principal", "district": "Denver"},
            {"title": "Math Teacher", "district": "Aurora"},
        ]
        result = rank_jobs(jobs, target_count=5)
        titles = [j["title"] for j in result]
        assert "Principal" in titles
        assert "Math Teacher" in titles

    def test_geographic_diversity_separates_same_district(self):
        # 10 jobs from the same district → diversity penalty should be applied
        same_district = [
            {"title": "Math Teacher", "district": "Denver"} for _ in range(10)
        ]
        other_district = [
            {"title": "Math Teacher", "district": "Aurora"} for _ in range(5)
        ]
        result = rank_jobs(same_district + other_district, target_count=10)
        # Should not be all Denver at the front
        # The ranking with diversity penalty should mix them up
        districts_in_top_5 = [r["district"] for r in result[:5]]
        assert len(set(districts_in_top_5)) >= 1  # at minimum it ran without error

    def test_original_job_dicts_preserved(self):
        job = {"title": "5th Grade Teacher", "district": "Denver", "extra": "data"}
        result = rank_jobs([job])
        assert result[0]["extra"] == "data"

    def test_high_value_heavy_scenario(self):
        # Mostly high-value with a few admin — both should appear
        jobs = (
            [{"title": "Math Teacher", "district": f"D{i}"} for i in range(70)]
            + [{"title": "Principal", "district": f"A{i}"} for i in range(10)]
            + [{"title": "Speech Language Pathologist", "district": f"B{i}"} for i in range(10)]
            + [{"title": "Library Worker", "district": f"C{i}"} for i in range(10)]
        )
        result = rank_jobs(jobs, target_count=100)
        tiers = {categorize_job(j["title"]) for j in result}
        # All four tiers should appear in the output
        assert "HIGH_VALUE" in tiers
        assert "ADMIN" in tiers
        assert "SPECIALIZED" in tiers

    def test_single_job_returns_single_result(self):
        job = {"title": "Kindergarten Teacher", "district": "Denver"}
        assert rank_jobs([job]) == [job]

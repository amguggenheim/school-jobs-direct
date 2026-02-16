"""Job ranking and prioritization for front page display.

Implements the 70/30 rule:
- 70% high-value positions (teachers, counselors, instructional coaches)
- 10% specialized (SLP, SPED, nurses, psychologists, social workers)
- 10% admin (principals, coordinators, directors)
- 10% other positions

Also ensures geographic diversity to prevent clustering by district.
"""
import re
from typing import List, Dict, Any
from collections import defaultdict


# High-value positions (70% target)
HIGH_VALUE_KEYWORDS = [
    # Elementary teachers
    "elementary", "kindergarten", "1st grade", "2nd grade", "3rd grade", "4th grade", "5th grade",
    "grade 1", "grade 2", "grade 3", "grade 4", "grade 5", "k-3", "k-5",

    # Secondary teachers
    "teacher, math", "math teacher", "teacher, english", "english teacher", "ela teacher",
    "teacher, science", "science teacher", "teacher, social studies", "social studies teacher",
    "teacher, spanish", "world language", "teacher, art", "art teacher", "teacher, music", "music teacher",
    "middle school teacher", "high school teacher", "secondary teacher",
    "6th grade", "7th grade", "8th grade", "9th grade", "10th grade", "11th grade", "12th grade",

    # Counselors & coaches
    "school counselor", "counselor", "instructional coach", "dual language teacher",
]

# Specialized positions (10% target)
SPECIALIZED_KEYWORDS = [
    "speech language pathologist", "speech/language pathologist", "slp",
    "special education", "sped", "intervention", "affective needs", "life skills",
    "school psychologist", "psychologist", "social worker", "therapist",
    "occupational therapist", "physical therapist", "nurse", "school nurse",
    "multi intensive", "center program",
]

# Admin positions (10% target)
ADMIN_KEYWORDS = [
    "principal", "assistant principal", "vice principal", "associate principal",
    "dean of students", "dean of culture", "dean of instruction",
    "director", "coordinator", "superintendent", "chief", "president",
    "department chair", "division head", "campus administrator",
]

# Everything else falls into OTHER (10% target)


def categorize_job(title: str, category: str = "") -> str:
    """Categorize a job into HIGH_VALUE, SPECIALIZED, ADMIN, or OTHER.

    Args:
        title: Job title (case-insensitive)
        category: Optional category field from scraper

    Returns:
        One of: "HIGH_VALUE", "SPECIALIZED", "ADMIN", "OTHER"
    """
    title_lower = title.lower()
    category_lower = category.lower() if category else ""
    combined = f"{title_lower} {category_lower}"

    # Check each tier in priority order
    # Admin first (most specific)
    for keyword in ADMIN_KEYWORDS:
        if keyword in combined:
            return "ADMIN"

    # Then specialized (also specific)
    for keyword in SPECIALIZED_KEYWORDS:
        if keyword in combined:
            return "SPECIALIZED"

    # Then high-value (teachers, counselors)
    for keyword in HIGH_VALUE_KEYWORDS:
        if keyword in combined:
            return "HIGH_VALUE"

    # Everything else
    return "OTHER"


def calculate_diversity_penalty(job: Dict[str, Any], recent_districts: List[str], window_size: int = 5) -> float:
    """Calculate a penalty for geographic clustering.

    If the same district appears multiple times in recent jobs, apply a penalty
    to discourage consecutive listings from the same district.

    Args:
        job: Job dictionary with 'district' field
        recent_districts: List of districts from recently ranked jobs
        window_size: How many recent jobs to consider for diversity

    Returns:
        Penalty value (0.0 = no penalty, 1.0 = maximum penalty)
    """
    district = job.get("district", "")
    if not district or not recent_districts:
        return 0.0

    # Look at last N districts
    recent_window = recent_districts[-window_size:]

    # Count occurrences of this district in the window
    count = recent_window.count(district)

    # Apply increasing penalty for repeated districts
    # 0 occurrences = 0.0 penalty
    # 1 occurrence = 0.3 penalty
    # 2 occurrences = 0.6 penalty
    # 3+ occurrences = 0.9 penalty
    penalty = min(count * 0.3, 0.9)

    return penalty


def rank_jobs(jobs: List[Dict[str, Any]], target_count: int = 100) -> List[Dict[str, Any]]:
    """Rank and sort jobs according to the 70/30 rule with geographic diversity.

    Args:
        jobs: List of job dictionaries (must have 'title', 'district' fields)
        target_count: Target number of jobs to return (default 100 for front page)

    Returns:
        Sorted list of jobs with balanced distribution and geographic diversity
    """
    if not jobs:
        return []

    # Categorize all jobs
    categorized = []
    tier_counts = defaultdict(int)

    for job in jobs:
        tier = categorize_job(job.get("title", ""), job.get("category", ""))
        tier_counts[tier] += 1
        categorized.append({
            "job": job,
            "tier": tier,
            "base_score": 0.0,
        })

    # Calculate base scores based on tier targets (70/10/10/10)
    tier_targets = {
        "HIGH_VALUE": 0.70,
        "SPECIALIZED": 0.10,
        "ADMIN": 0.10,
        "OTHER": 0.10,
    }

    for item in categorized:
        tier = item["tier"]
        # Higher score if we need more of this tier to hit target
        target_ratio = tier_targets[tier]
        current_ratio = tier_counts[tier] / len(jobs) if len(jobs) > 0 else 0

        # Base score favors under-represented tiers
        # Scale from 0-10 based on how much we need this tier
        if current_ratio > 0:
            item["base_score"] = (target_ratio / current_ratio) * 10
        else:
            item["base_score"] = 10.0

    # Sort by base score (tier priority) first
    categorized.sort(key=lambda x: x["base_score"], reverse=True)

    # Now apply geographic diversity
    ranked_jobs = []
    recent_districts = []

    # Build result with diversity awareness
    for item in categorized[:target_count * 2]:  # Consider 2x target for diversity shuffling
        job = item["job"]
        base_score = item["base_score"]

        # Calculate diversity penalty
        diversity_penalty = calculate_diversity_penalty(job, recent_districts, window_size=5)

        # Final score = base_score - (diversity_penalty * base_score)
        final_score = base_score * (1.0 - diversity_penalty)

        ranked_jobs.append({
            "job": job,
            "score": final_score,
        })

    # Sort by final score (with diversity penalty applied)
    ranked_jobs.sort(key=lambda x: x["score"], reverse=True)

    # Build final result and track districts
    result = []
    for item in ranked_jobs[:target_count]:
        result.append(item["job"])
        recent_districts.append(item["job"].get("district", ""))

    return result

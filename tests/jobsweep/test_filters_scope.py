"""jobsweep/filters.py -- is the role scope actually right?

Two directions of error, and they are not equally bad:

* A false negative (dropping a real assistant-principal posting) is invisible.
  He never learns the job existed. That is the expensive failure.
* A false positive (an instructional-coach posting in the digest) is noise he
  can see and ignore.

So the KEEP list below is the load-bearing one. The DROP list is built from
the traps: titles that contain an in-scope keyword but are out of scope --
"Secretary to the Principal", "Database Administrator", "Instructional
Coach", "Director of Facilities".
"""

from __future__ import annotations

import pytest

from jobsweep.filters import classify_role, is_unsure

VALID_BUCKETS = {
    "school_admin",
    "district_admin",
    "curriculum_instruction",
    "executive",
    "excluded",
}


# ---------------------------------------------------------------------------
# Shape of the return value
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "title",
    ["Principal", "3rd Grade Teacher", "", "Wrestling Coach", "Chief Academic Officer"],
)
def test_result_shape(title):
    result = classify_role(title)
    assert isinstance(result, dict), f"classify_role returned {type(result)}"
    for key in ("keep", "bucket", "reason"):
        assert key in result, f"missing key {key!r} in {result!r}"
    assert isinstance(result["keep"], bool), f"keep must be a bool, got {type(result['keep'])}"
    assert result["bucket"] in VALID_BUCKETS, f"unknown bucket {result['bucket']!r}"
    assert isinstance(result["reason"], str) and result["reason"].strip(), (
        f"reason must explain the decision, got {result['reason']!r}"
    )


@pytest.mark.parametrize("title", ["Principal", "Custodian", "Director of Curriculum and Instruction", ""])
def test_keep_and_bucket_agree(title):
    """'excluded' and keep=True must never co-occur in either direction."""
    result = classify_role(title)
    if result["keep"]:
        assert result["bucket"] != "excluded", f"kept but bucketed excluded: {result!r}"
    else:
        assert result["bucket"] == "excluded", f"dropped but bucketed {result['bucket']!r}: {result!r}"


def test_result_is_a_fresh_dict_each_call():
    """A shared/cached result dict lets one caller's mutation corrupt the next
    decision -- the kind of bug that only shows up under batching."""
    first = classify_role("Principal")
    first["keep"] = False
    first["bucket"] = "excluded"
    second = classify_role("Principal")
    assert second["keep"] is True, "classify_role handed out a shared mutable dict"
    assert second["bucket"] != "excluded"


# ---------------------------------------------------------------------------
# In scope
# ---------------------------------------------------------------------------

KEEP_TITLES = [
    # Instructional coaching. Originally out of scope ("past that level"),
    # then brought back in by explicit instruction. The distinction the filter
    # has to hold is instructional coaching IN, athletic/non-academic
    # coaching OUT -- see the coaching entries in DROP_TITLES.
    "Instructional Coach",
    "Instructional Coach - Literacy",
    "Literacy Coach",
    "Teacher on Special Assignment",
    "Teacher On Special Assignment (TOSA)",
    "TOSA - Instructional Technology",
    "Instructional Coach/TOSA",
    "Mentor Teacher",
    "Instructional Specialist",
    "Instructional Partner - English Language Arts",
    # School administration
    "Principal",
    "Assistant Principal",
    "Associate Principal",
    "Asst. Principal",
    "ASST. PRINCIPAL",
    "ASSISTANT PRINCIPAL",
    "asst principal",
    "Asst Principal (0.5 FTE)",
    "Assistant Principal - Middle School",
    "Assistant Principal, Lincoln High School",
    "Elementary School Principal",
    "Middle School Principal",
    "High School Principal",
    "Interim Principal",
    "Principal (2026-2027 School Year)",
    "Principal - Dual Language Immersion Elementary",
    "Dean of Students",
    "Dean of Academics",
    "Dean",
    "Campus Administrator",
    "School Administrator",
    "Assistant Principal/Athletic Director",
    # Curriculum and instruction leadership
    "Director of Curriculum and Instruction",
    "Director of Curriculum & Instruction",
    "Executive Director of Curriculum and Instruction",
    "Coordinator of Curriculum and Instruction",
    "Director of Curriculum",
    "Director of Instruction",
    "Director of Teaching and Learning",
    "Executive Director, Curriculum, Instruction and Assessment",
    "Curriculum and Instruction Coordinator",
    # District leadership / executive
    "Assistant Superintendent",
    "Assistant Superintendent of Curriculum and Instruction",
    "Associate Superintendent",
    "Deputy Superintendent",
    "Chief Academic Officer",
    "Chief of Schools",
    "Chief Academic Officer (CAO)",
]


@pytest.mark.parametrize("title", KEEP_TITLES)
def test_in_scope_titles_are_kept(title):
    result = classify_role(title)
    assert result["keep"] is True, f"dropped an in-scope title {title!r}: {result!r}"


BUCKET_EXPECTATIONS = [
    ("Principal", {"school_admin"}),
    ("Assistant Principal", {"school_admin"}),
    ("Dean of Students", {"school_admin"}),
    ("Campus Administrator", {"school_admin"}),
    ("Director of Curriculum and Instruction", {"curriculum_instruction"}),
    ("Executive Director of Curriculum and Instruction", {"curriculum_instruction"}),
    ("Coordinator of Curriculum and Instruction", {"curriculum_instruction"}),
    ("Assistant Superintendent", {"district_admin", "executive"}),
    ("Deputy Superintendent", {"district_admin", "executive"}),
    ("Chief Academic Officer", {"executive", "district_admin", "curriculum_instruction"}),
]


@pytest.mark.parametrize("title,allowed", BUCKET_EXPECTATIONS)
def test_bucket_assignment(title, allowed):
    result = classify_role(title)
    assert result["bucket"] in allowed, f"{title!r} bucketed as {result['bucket']!r}, expected one of {allowed}"


# ---------------------------------------------------------------------------
# Out of scope -- including every keyword trap
# ---------------------------------------------------------------------------

DROP_TITLES = [
    # Classroom teaching
    "3rd Grade Teacher",
    "Teacher - Special Education",
    "Special Education Teacher",
    "Math Teacher",
    "English Language Arts Teacher",
    "Teacher, Elementary (Grade 4)",
    "Student Teacher",
    "Substitute Teacher",
    "Long-Term Substitute Teacher - Math",
    "Guest Teacher (Substitute)",
    # Out-of-discipline subject coaching. Math coaching was briefly a keep,
    # when instructional coaching came back into scope but before the subject
    # rule existed. The user then said plainly "no math district jobs needed".
    "Math Instructional Coach",
    "Science Instructional Coordinator & Coach",
    "Director of Mathematics",
    # Instructional coaching USED to be out of scope here. The user reversed
    # that ("fuck it, add instructional coaches too"), so these titles moved
    # to KEEP_TITLES below. Non-instructional coaching stays out.
    "Head Coach",
    "Assistant Coach - Boys Volleyball - HS",
    "Job Coach",
    "Life Coach",
    "Success Coach",
    "Athletic Coach",
    # Athletics
    "Head Football Coach",
    "Assistant Volleyball Coach",
    "Head Coach - Girls Basketball",
    "Assistant Track Coach",
    # Paraprofessional
    "Paraprofessional",
    "Special Education Paraprofessional",
    "Para-Educator",
    "Instructional Paraprofessional",
    "Health Paraprofessional",
    # Clerical -- these contain in-scope keywords and must still drop
    "Secretary to the Principal",
    "Principal's Secretary",
    "Administrative Assistant to the Principal",
    "Administrative Assistant - Curriculum and Instruction",
    "School Secretary",
    "Office Manager",
    "Registrar",
    "Data Entry Clerk",
    "Payroll Clerk",
    # Facilities
    "Custodian",
    "Head Custodian",
    "Maintenance Technician",
    "Groundskeeper",
    "Director of Facilities",
    "Facilities Manager",
    # Food service
    "Food Service Worker",
    "Cafeteria Manager",
    "Nutrition Services Assistant",
    "Director of Food and Nutrition Services",
    # IT -- "Administrator" trap
    "Network Administrator",
    "Systems Administrator",
    "Database Administrator",
    "IT Support Specialist",
    "Help Desk Technician",
    "Director of Information Technology",
    # Transport and misc support
    "Bus Driver",
    "Crossing Guard",
    "Bus Paraprofessional",
]


@pytest.mark.parametrize("title", DROP_TITLES)
def test_out_of_scope_titles_are_dropped(title):
    result = classify_role(title)
    assert result["keep"] is False, f"kept an out-of-scope title {title!r}: {result!r}"


@pytest.mark.parametrize(
    "title",
    [
        "Instructional Coach Aide",
        "Middle School Dean's Assistant",
        "Secretary to the Principal",
        "Database Administrator",
        "Assistant Volleyball Coach",
    ],
)
def test_the_five_worst_traps_stay_out(title):
    """These are the titles most likely to slip past a naive keyword match:
    each one contains a word from the in-scope vocabulary."""
    assert classify_role(title)["keep"] is False


# ---------------------------------------------------------------------------
# Genuinely ambiguous -- assert only that nothing blows up
# ---------------------------------------------------------------------------

AMBIGUOUS_TITLES = [
    "Athletic Director",
    "Curriculum Specialist",
    "Instructional Coaching Coordinator",
    "Chief Financial Officer",
    "Director of Human Resources",
    "Director of Student Services",
    "Director of Special Education",
    "Assistant Principal Intern",
    "Principal Accountant",
    "Principal Engineer",
    "Dean of Enrollment",
    "School Counselor",
    "School Psychologist",
    "Assessment Coordinator",
    "Superintendent",
    "Teacher Leader",
    "Department Chair - Science",
]


@pytest.mark.parametrize("title", AMBIGUOUS_TITLES)
def test_ambiguous_titles_classify_without_error(title):
    """No opinion on the verdict -- just that the shape holds. The point is
    that debatable titles must not crash the daily run."""
    result = classify_role(title)
    assert isinstance(result["keep"], bool)
    assert result["bucket"] in VALID_BUCKETS


# ---------------------------------------------------------------------------
# Vocabulary audit 2026-12-06: real titles from a full 1,834-posting sweep
# ---------------------------------------------------------------------------
# Each of these was dropped by the filter before the audit. Titles are quoted
# verbatim from district boards (district in the comment).

AUDIT_FALSE_NEGATIVES_MUST_KEEP = [
    "Instructional Excellence RAiSE Coach (Pool Posting, Location To Be Determined)",  # Cherry Creek
    "CURRICULUM SPECIALIST, LITERACY",                                                 # Denver
    "English Learners Curriculum Specialist - 2027-28 School Year",                    # Park Ridge-Niles 64
    "DIRECTOR, NURSING SERVICES AND HEALTH EDUCATION",                                 # Denver (nursing kill vs. a director)
    "Coordinator - Language and Cultural Engagement",                                  # Douglas County
    "Bilingual Mongolian Multilingual Support Coach (Part-Time)",                      # Stevenson
]


@pytest.mark.parametrize("title", AUDIT_FALSE_NEGATIVES_MUST_KEEP)
def test_audit_false_negatives_are_kept(title):
    result = classify_role(title)
    assert result["keep"] is True, f"{title!r} dropped again: {result!r}"


AUDIT_NOISE_STAYS_DROPPED = [
    "Vocal Music Ensemble Director",                              # Evanston Twp 202
    "Assistant Modern Dance Director",                            # Glenbrook 225
    "BASE Teacher Leader - PM Weekdays",                          # Douglas County before/after care
    "Assistant Badminton Coach",                                  # New Trier
    "Boys Dive Coach",                                            # Community HSD 128
    "Assistant Track Coach",                                      # Sheridan
    "GIRLS BAKSETBALL, (C-TEAM) COACH, HIGH SCHOOL",              # Denver
    "General Coach Application for Brighton High School",         # Brighton 27J
    "COORDINATOR, CUSTOMER COMMUNICATION",                        # Denver
    "After School Site Supervisor - Edison",                      # Skokie/Morton Grove 69
    "Part-Time Custodian (Temporary)",                            # Township 214
    "Temporary Head Custodian, Middle School",                    # Adams 12
]


@pytest.mark.parametrize("title", AUDIT_NOISE_STAYS_DROPPED)
def test_audit_noise_stays_dropped(title):
    result = classify_role(title)
    assert result["keep"] is False, f"{title!r} should drop: {result!r}"


def test_math_leadership_is_no_longer_a_confident_domain():
    """README: ELA/literacy in scope, other subjects deliberately not. The
    domain table used to list mathematics/humanities/world languages, which
    made 'Director of Mathematics' a confident keep."""
    from jobsweep.filters import is_unsure
    for title in ("Director of Mathematics", "Director of World Languages"):
        result = classify_role(title)
        assert not result["keep"] or is_unsure(result), f"{title!r}: {result!r}"


# ---------------------------------------------------------------------------
# Subject gate on coaching and specialist roles
# ---------------------------------------------------------------------------
# The user asked for ELA and literacy and said of the rest, "we don't need math
# and below". But the instructional-coaching rule fired regardless of subject,
# so "Math Instructional Coach" was a *confident* keep — contradicting both the
# instruction and jobsweep/README.md. These are demoted to `unsure:` rather
# than dropped, because a drop is silent and a miss costs a job.

@pytest.mark.parametrize("title", [
    "Math Instructional Coach",
    "Science Instructional Coordinator & Coach",
    "General Music Curriculum Specialist",
    "Physical Education Instructional Coach",
    "World Languages Instructional Coach",
])
def test_out_of_discipline_coaching_is_dropped(title):
    """Flagged `unsure:` at first, then dropped outright once the user said
    plainly "no math district jobs needed". The rejection still appears in the
    report's filtered-out audit, so the choice stays visible and reversible."""
    verdict = classify_role(title)
    assert verdict["keep"] is False, f"should drop, not surface: {verdict!r}"
    assert "outside the ELA/literacy focus" in verdict["reason"]


@pytest.mark.parametrize("title", [
    "Instructional Coach",
    "Literacy Coach",
    "CURRICULUM SPECIALIST, LITERACY",
    "English Learners Curriculum Specialist",
    "Instructional Excellence RAiSE Coach",
    # Names both disciplines: in-discipline wins, because burying a literacy
    # role to avoid showing a math one is the expensive direction of error.
    "Instructional Coach - Math and Literacy",
])
def test_in_discipline_coaching_stays_a_confident_keep(title):
    verdict = classify_role(title)
    assert verdict["keep"] is True
    assert not is_unsure(verdict), f"should be confident, not unsure: {verdict!r}"


# ---------------------------------------------------------------------------
# Narrow calls found by auditing the real filtered-out pile
# ---------------------------------------------------------------------------

def test_specialist_over_a_domain_survives_word_order():
    """DPS writes "SPECIALIST, CAREER & TECHNICAL EDUCATION (CTE) CURRICULUM".
    The keep phrase wants "curriculum specialist" adjacent, so this real
    district C&I posting was dropped as having no leadership signal at all —
    the same failure shape as the RAiSE Coach miss."""
    verdict = classify_role("SPECIALIST, CAREER & TECHNICAL EDUCATION (CTE) CURRICULUM")
    assert verdict["keep"] is True, verdict


def test_clde_is_a_recognised_domain():
    """CLDE is Colorado's term for Culturally and Linguistically Diverse
    Education. Cherry Creek, Aurora and Adams 14 all use it in titles, and
    without it "ADM - Specialist CLDE Support" had no domain to pair with."""
    assert classify_role("ADM - Specialist CLDE Support")["keep"] is True
    assert classify_role("Coordinator of CLDE Services")["keep"] is True


def test_a_math_specialist_still_drops_for_the_right_reason():
    """It must drop because of the subject, not because the filter failed to
    recognise the role — otherwise the audit reason misleads."""
    verdict = classify_role("ADM - Specialist of Curriculum (Elementary Math)")
    assert verdict["keep"] is False
    assert "outside the ELA/literacy focus" in verdict["reason"]


def test_executive_over_an_out_of_scope_portfolio_is_flagged_not_confident():
    """"Assistant Superintendent for Human Resources" was a confident keep
    while "Director of Human Resources" was dropped — the same portfolio, two
    verdicts, because `superintendent` bypassed the domain check. A cabinet
    seat is worth seeing, but not unmarked in the confident list."""
    verdict = classify_role("Assistant Superintendent for Human Resources")
    assert verdict["keep"] is True
    assert is_unsure(verdict), verdict
    # And the C&I portfolio stays a confident keep.
    ci = classify_role("Assistant Superintendent for Curriculum and Instruction")
    assert ci["keep"] is True and not is_unsure(ci)


# ---------------------------------------------------------------------------
# Reviewed on the live board and rejected by the user
# ---------------------------------------------------------------------------
# These four were kept by the systematic vocabulary pass, then read in the
# real report and rejected: childcare site roles and programme/operations
# coordinators are not the administration work being hunted. They still show
# in the filtered-out audit with their reason, so the decision stays visible.

@pytest.mark.parametrize("title", [
    "Early Childhood Onsite Director - Arrowhead Elementary School",
    "Preschool Site Director - TEMPORARY",
    "Options Program Coordinator",
    "Testing Coordinator",
    "SUPERVISOR, EXTENDED LEARNING",
    "Director - Planning",
])
def test_programme_and_operations_roles_are_dropped(title):
    assert classify_role(title)["keep"] is False, classify_role(title)


def test_language_and_cultural_engagement_survives_that_change():
    """Collateral of dropping domain-less coordinators. It is multilingual/EL
    work, which is in scope, so the domain was added rather than the role
    lost."""
    assert classify_role("Coordinator - Language and Cultural Engagement")["keep"] is True

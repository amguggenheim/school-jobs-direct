"""TARGET_FAMILIES: the one map of target role families.

The sweep targets exactly six role groups (Aaron, 2026-12-07):

1. **AP** — assistant / associate / vice principal roles.
2. **English C&I** — curriculum & instruction leadership scoped to English
   education / English leadership (Director of English Curriculum, ELA
   Instructional Coordinator, Director of Literacy, Coordinator of English
   Language Arts). Generic C&I (Director of Curriculum and Instruction,
   Director of Teaching and Learning, Coordinator of Curriculum, Director of
   Professional Development) is NOT a target — it is a near miss.
3. **Equity** — district-level equity / DEI roles.
4. **Discipline / culture** — deans, house leaders, disciplinarians,
   student-support leaders, culture & climate roles.
5. **Instructional coaching** — coaches and instructional leaders.
   Explicitly wanted (this overrides an older charter note that said the user
   was "past instructional coach").
6. **English learners** — EL / ELL / ESL / ELD leadership (Director of
   English Learner Programs, EL Coordinator, ESL Coordinator). Its own
   family, separate from English (ELA): it matches BEFORE generic English,
   so an EL title never lands in English C&I or English chair. Both
   families are targets.

Three more families are first-class in the map because the report groups by
family and the filter treats them as their own shapes:

7. **English chair / coordinator** — department chair / coordinator roles
   across English / ELA / humanities / literacy / reading, kept directly
   (family-first) rather than killed-then-rescued.
8. **TOSA admin** — administrative Teacher-on-Special-Assignment roles,
   the recognized stepping stone into an AP seat.

Classroom teaching is OUT, including classroom English teachers ("not
interested in going back to the classroom yet").

Governing rule, in Aaron's words: tight enough not to get garbage, loose
enough not to accidentally miss something good. Borderline goes to Other
with a reason (a near miss), never silently dropped.

This module is the single source of truth for family identity: the keys,
the display labels, the report order, and the word lists the new families
(C&I, TOSA admin, English chair/coordinator) match on. The matching logic
lives in :mod:`jobsweep.target` (and the family-first chair keep in
:mod:`jobsweep.filters`); the legacy helpers there still own their own
vetoes and strictness, but they read the lists below rather than keeping
private copies.
"""
from __future__ import annotations

from .vocabulary import (
    _TARGET_AP_PHRASES,
    _TARGET_CHAIR_PHRASES,
    _TARGET_COACH_MODIFIERS,
    _TARGET_COACH_PHRASES,
    _TARGET_ENGLISH_WORDS,
    _TARGET_EQUITY_WORDS,
    _TARGET_LEARNER_WORDS,
    _TARGET_LITERACY_WORDS,
)

FAMILY_AP = "ap"
FAMILY_ENGLISH_CI = "english_ci"
FAMILY_ENGLISH_LEARNERS = "english_learners"
FAMILY_EQUITY = "equity"
FAMILY_DISCIPLINE_CULTURE = "discipline_culture"
FAMILY_COACHING = "coaching"
FAMILY_ENGLISH_CHAIR = "english_chair"
FAMILY_TOSA_ADMIN = "tosa_admin"

# Report order. AP first (the core hunt), then the English leadership
# families, then the rest.
FAMILY_ORDER: tuple[str, ...] = (
    FAMILY_AP,
    FAMILY_ENGLISH_CI,
    FAMILY_ENGLISH_LEARNERS,
    FAMILY_EQUITY,
    FAMILY_DISCIPLINE_CULTURE,
    FAMILY_COACHING,
    FAMILY_ENGLISH_CHAIR,
    FAMILY_TOSA_ADMIN,
)

# Words that make a C&I title English-scoped. The C&I family requires one
# English-domain word AND one C&I word AND a leadership rank.
_CI_WORDS: tuple[str, ...] = (
    "curriculum",
    "instruction",
    "instructional",
    "teaching and learning",
    "professional learning",
    "professional development",
)
_CI_RANK_WORDS: tuple[str, ...] = (
    "director",
    "coordinator",
    "supervisor",
    "chief",
)
# English-domain words for the C&I family: the English subject words plus the
# literacy words (a Director of Literacy is English C&I).
_CI_DOMAIN_WORDS: tuple[str, ...] = tuple(
    dict.fromkeys(_TARGET_ENGLISH_WORDS + _TARGET_LITERACY_WORDS)
)

# English-learner domain words (Aaron, 2026-12-07): the EL family matches
# these before generic English does. "ell" and "english learners" are in
# the list as written; normalize_title collapses both to the token "el"
# before matching, and "english language development" is listed in
# vocabulary._TARGET_LEARNER_WORDS (it has no such collapse). Matching runs
# through target._learner_strict, so the bare-"bilingual" companion rule
# rides along: "Bilingual Coordinator of Family Engagement" is not EL.
_EL_DOMAIN_WORDS: tuple[str, ...] = (
    "english learner", "english learners", "ell", "esl", "eld", "mll",
    "esol", "enl", "tesol", "clde", "multilingual learner",
    "multilingual learners", "dual language", "newcomer", "newcomers",
    "language acquisition", "english language development",
)
# Leadership ranks for the EL family: an EL-domain word plus one of these
# is an EL leader. "teacher" / "lead teacher" are deliberately absent —
# classroom EL teaching is out, and a lead teacher files under the
# school-level EL topic path, not this family.
_EL_RANK_WORDS: tuple[str, ...] = (
    "director",
    "coordinator",
    "supervisor",
    "manager",
    "specialist",
    "chief",
    "administrator",
)

# Words that make a TOSA posting administrative rather than instructional.
_TOSA_ADMIN_MARKERS: tuple[str, ...] = (
    "administration",
    "administrative",
    "administrator",
    "admin",
    "principal",
    "dean",
    "leadership",
)

TARGET_FAMILIES: dict[str, dict] = {
    FAMILY_AP: {
        "label": "Assistant principal",
        "phrases": _TARGET_AP_PHRASES,
    },
    FAMILY_ENGLISH_CI: {
        "label": "English C&I",
        # All three must be present: an English-domain word, a C&I word,
        # and a leadership rank. Generic C&I has the last two but not the
        # first, which is exactly the line Aaron drew.
        "domain_words": _CI_DOMAIN_WORDS,
        "ci_words": _CI_WORDS,
        "rank_words": _CI_RANK_WORDS,
        # Never, even with an English word: the executive tier stays out.
        "excluded_phrases": ("executive director", "superintendent"),
    },
    FAMILY_ENGLISH_LEARNERS: {
        "label": "English learners",
        # An EL-domain word AND a leadership rank. No district-evidence
        # gate: an EL leadership rank is district-shaped the way a C&I
        # rank is (a school-scoped EL coordinator files like a department
        # chair; the grade-level check still demotes elementary). A "chief"
        # over EL is a target, not an executive exclusion — see
        # target._decide, which exempts chiefs with an EL hit.
        "domain_words": _EL_DOMAIN_WORDS,
        "rank_words": _EL_RANK_WORDS,
    },
    FAMILY_EQUITY: {
        "label": "Equity",
        "words": _TARGET_EQUITY_WORDS,
    },
    FAMILY_DISCIPLINE_CULTURE: {
        "label": "Discipline / culture",
        # Dean ranks and the discipline / student-support / culture phrases
        # (the latter live in vocabulary._OTHER_LEADERSHIP_PHRASES and in
        # target.py's other_reason path; listed here for the map's sake).
        "phrases": (
            "dean",
            "disciplinarian",
            "house leader",
            "student support leader",
            "culture and climate",
            "climate and culture",
            "school culture",
            "student culture",
            "school climate",
        ),
    },
    FAMILY_COACHING: {
        "label": "Instructional coaching",
        "modifiers": _TARGET_COACH_MODIFIERS,
        "phrases": _TARGET_COACH_PHRASES,
    },
    FAMILY_ENGLISH_CHAIR: {
        "label": "English chair / coordinator",
        "domain_words": _TARGET_ENGLISH_WORDS,
        "rank_words": _TARGET_CHAIR_PHRASES,
    },
    FAMILY_TOSA_ADMIN: {
        "label": "TOSA admin",
        "phrases": ("tosa", "teacher on special assignment", "on special assignment"),
        "admin_markers": _TOSA_ADMIN_MARKERS,
    },
}


def family_label(family: str) -> str:
    """Display label for a family key; unknown keys pass through unchanged."""
    entry = TARGET_FAMILIES.get(family)
    return str(entry["label"]) if entry else str(family)


def family_index(family: str) -> int:
    """Report sort order for a family key; unknown families sort last."""
    try:
        return FAMILY_ORDER.index(family)
    except ValueError:
        return len(FAMILY_ORDER)

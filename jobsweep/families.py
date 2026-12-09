"""TARGET_FAMILIES: the one map of target role families.

The sweep targets six role groups (Aaron, 2026-12-07), plus two first-class
families:

1. **AP** — assistant / associate / vice principal roles.
2. **English C&I** — curriculum & instruction leadership scoped to English
   education / English leadership (Director of English Curriculum, ELA
   Instructional Coordinator, Director of Literacy, Coordinator of English
   Language Arts). Generic C&I (Director of Curriculum and Instruction,
   Director of Teaching and Learning, Coordinator of Curriculum, Director of
   Professional Development) is NOT a target — it is a near miss. And a
   literacy word alone makes an English C&I target with no rank and no C&I
   word needed (Reading Specialist, Literacy Specialist, Interventionist -
   Reading, Assistant Director of Literacy) — Aaron's explicit Dec 8, 2026
   ruling that rank-less literacy roles stay targets (target.py, the
   literacy rule; test_fable_review.py pins "Literacy Specialist").
3. **Equity** — district-level equity / DEI roles.
4. **Discipline / culture** — deans, house leaders, disciplinarians,
   student-support leaders. NOT restorative or climate roles: Restorative
   Practices Coordinator and Coordinator, Climate and Culture are Other /
   near misses, per Aaron's explicit Dec 8, 2026 ruling (target.py:445,
   "User decision c").
5. **Instructional coaching** — coaches and instructional leaders.
   Explicitly wanted (this overrides an older charter note that said the user
   was "past instructional coach").
6. **English learners** — EL / ELL / ESL / ELD leadership (Director of
   English Learner Programs, EL Coordinator, ESL Coordinator). Its own
   family, separate from English (ELA): it matches BEFORE generic English,
   so an EL title never lands in English C&I or English chair. Both
   families are targets.

Two more families are first-class in the map because the report groups by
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

This module is the single source of truth for family *identity* only: the
keys, the display labels, and the report order. It is NOT the single
source of truth for what matches: AP, equity, discipline/culture, and
coaching have only a label here, and their word lists live in
:mod:`jobsweep.vocabulary` and :mod:`jobsweep.target` (this module imports
a few of those lists, underscore-private names included, rather than
owning them). The lists below are the ones this module owns — the C&I
words, the EL ranks, the TOSA markers, and the chair phrases — and the
matching logic lives in :mod:`jobsweep.target` (and the family-first chair
keep in :mod:`jobsweep.filters`).
"""
from __future__ import annotations

from .vocabulary import (
    _TARGET_CHAIR_PHRASES,
    _TARGET_ENGLISH_WORDS,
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
# English-domain word AND one C&I word AND a leadership rank — except a
# literacy word alone is enough, no rank or C&I word needed (Aaron's Dec 8,
# 2026 ruling; the literacy rule lives in target.py, not here).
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
# A Teacher on Special Assignment is normally out of scope — the user said
# he is past coach/TOSA level. But an *administrative* TOSA is the
# recognized stepping stone into an AP seat, and he asked for "dean, TOSA
# Admin all that" by name. So a TOSA posting is rescued when it carries an
# administrative marker, and only then.
#
# "TOSA - Instructional Coach" has no marker and is not an admin TOSA.
# "TOSA - Administrative Intern" is caught by the below-tier/para lists
# first, because an internship sits under the rank he already holds.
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
    },
    FAMILY_ENGLISH_CI: {
        "label": "English C&I",
        # All three must be present: an English-domain word, a C&I word,
        # and a leadership rank. Generic C&I has the last two but not the
        # first, which is exactly the line Aaron drew. Exception: a
        # literacy word alone is a target with no rank or C&I word needed
        # (Reading Specialist, Literacy Specialist, Interventionist -
        # Reading) — Aaron's Dec 8, 2026 ruling; the rule is in target.py.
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
        # The domain words live in vocabulary._TARGET_LEARNER_WORDS and
        # are matched through target._learner_strict (which carries the
        # bare-"bilingual" companion rule); no second copy here.
        "rank_words": _EL_RANK_WORDS,
    },
    FAMILY_EQUITY: {
        "label": "Equity",
    },
    FAMILY_DISCIPLINE_CULTURE: {
        "label": "Discipline / culture",
    },
    FAMILY_COACHING: {
        "label": "Instructional coaching",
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

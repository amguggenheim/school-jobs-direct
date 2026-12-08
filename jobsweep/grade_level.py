"""Grade level from a title or school name: ``grade_level_detail``.

Pure, independently testable: which grades a posting serves —
``"elementary"``, ``"secondary"`` (including K-8, K-12, 6-12) or
``"unknown"`` — read off the title first, then the school name. Used by
the verdict core (:mod:`jobsweep.target`) and by :mod:`jobsweep.run`
when it records a posting. Nothing here decides Target vs Other; that
stays in ``target.py``.
"""

from __future__ import annotations

import re

from .filters import contains, first_match, normalize_title
from .vocabulary import (
    _GRADE_ELEMENTARY,
    _GRADE_SECONDARY,
    _ORDINAL_WORDS,
    _TARGET_TOKEN_FIXES,
)

GRADE_ELEMENTARY = "elementary"
GRADE_SECONDARY = "secondary"
GRADE_UNKNOWN = "unknown"

CPS_ELEMENTARY_NOTE = "CPS elementary, usually K-8"

# "El Sol Academy": a Spanish article in a school name, not "English learner".
_EL_ARTICLE_RE = re.compile(r"\bEl(?=\s+[A-Z][a-z])")


def _norm(text: object) -> str:
    """Padded normalized text, mirroring :func:`jobsweep.target._norm`.

    Grade parsing needs the same normalization the verdict core uses
    (``normalize_title`` plus the target layer's token repairs), but
    importing it from ``target`` would be circular — ``target`` imports
    ``grade_level_detail`` from here. The two are intentionally the same
    steps; the grade-level tests pin the behavior.
    """
    if isinstance(text, str):
        text = _EL_ARTICLE_RE.sub("Elx", text)
    padded = f" {normalize_title(text)} "
    for source, target in _TARGET_TOKEN_FIXES:
        padded = padded.replace(f" {source} ", f" {target} ")
    return " ".join(padded.split()).join((" ", " "))


def _tokens(padded: str) -> list[str]:
    return padded.split()


# ---------------------------------------------------------------------------
# Grade level
# ---------------------------------------------------------------------------

_LOW_ALPHA = r"prek|pre k|pk|tk|ece|ec|kindergarten|k|p"
_RANGE_RE = re.compile(
    rf"(?<![a-z0-9])({_LOW_ALPHA}|\d{{1,2}})(?:st|nd|rd|th)?(?: (?:to|thru|through))? "
    rf"(\d{{1,2}})(?:st|nd|rd|th)?(?: grades?)?(?![a-z0-9])"
)
_SINGLE_GRADE_RES = (
    re.compile(r"(?<![a-z0-9])grades? (\d{1,2})(?![a-z0-9])"),
    re.compile(r"(?<![a-z0-9])(\d{1,2})(?:st|nd|rd|th) grades?(?![a-z0-9])"),
    re.compile(rf"(?<![a-z0-9])({'|'.join(_ORDINAL_WORDS)}) grades?(?![a-z0-9])"),
)


def _range_grade(low: str, high: int) -> str | None:
    """Numeric rule: upper >= 7 secondary; <= 5 elementary; 6 -> elementary only
    when the range starts at K or below (K-6)."""
    if high > 12 or high < 1:
        return None
    if low.isdigit():
        low_n = int(low)
        if low_n > high or low_n < 1:
            return None
    else:
        low_n = 0
    if high >= 7:
        return GRADE_SECONDARY
    if high <= 5:
        return GRADE_ELEMENTARY
    return GRADE_ELEMENTARY if low_n == 0 else GRADE_SECONDARY


def _segment_grade(padded: str) -> tuple[str, set[str]]:
    """(grade, elementary keywords hit) for ONE text segment (title or school).

    Range beats keyword; within keywords a secondary marker wins ("Elementary
    and Middle School" is eligible).
    """
    grades = [g for g in (
        _range_grade(m.group(1), int(m.group(2))) for m in _RANGE_RE.finditer(padded)
    ) if g]
    if grades:
        return (GRADE_SECONDARY if GRADE_SECONDARY in grades else GRADE_ELEMENTARY), set()

    singles: list[str] = []
    for regex in _SINGLE_GRADE_RES:
        for match in regex.finditer(padded):
            word = match.group(1)
            number = _ORDINAL_WORDS.get(word) if not word.isdigit() else int(word)
            if number:
                singles.append(GRADE_SECONDARY if number >= 6 else GRADE_ELEMENTARY)
    if singles:
        return (GRADE_SECONDARY if GRADE_SECONDARY in singles else GRADE_ELEMENTARY), set()

    scrubbed = padded.replace(" post secondary ", " ").replace(" postsecondary ", " ")
    if first_match(scrubbed, _GRADE_SECONDARY):
        return GRADE_SECONDARY, set()
    elementary = {w for w in _GRADE_ELEMENTARY if contains(scrubbed, w)}
    tokens = _tokens(scrubbed)
    if tokens and tokens[-1] == "es":
        elementary.add("es")
    if elementary:
        return GRADE_ELEMENTARY, elementary
    return GRADE_UNKNOWN, set()


def grade_level_detail(title: object, school: object = "", elementary_means_k8: bool = False) -> tuple[str, str]:
    """``(grade, note)``: 'secondary' (incl. K-8, K-12, 6-12), 'elementary' or 'unknown'.

    Title and school are read separately and the title wins. A string containing
    "district" is never treated as a school name. With ``elementary_means_k8``
    (CPS), a school NAMED "Elementary" is grade unknown with a note, because
    those schools are usually K-8; title-level elementary still demotes.
    """
    grade, _ = _segment_grade(_norm(title))
    if grade != GRADE_UNKNOWN:
        return grade, ""
    school_padded = _norm(school)
    if not school_padded.strip() or contains(school_padded, "district"):
        return GRADE_UNKNOWN, ""
    grade, elementary_words = _segment_grade(school_padded)
    if grade == GRADE_ELEMENTARY and elementary_means_k8 and elementary_words <= {"elementary"}:
        return GRADE_UNKNOWN, CPS_ELEMENTARY_NOTE
    return grade, ""



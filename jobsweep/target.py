"""Target profile: the stricter second layer (default; ``--profile broad`` off).

Pipeline per posting, see :func:`resolve_verdict` and :func:`target_decision`:

0. A recorded decision (``jobsweep/decisions.py``, ``data/jobsweep_decisions.json``)
   wins outright: an exact normalized-title match is Target / Other / dropped
   before any word table is consulted.
1. ``classify_role`` decides keep / drop.
2. :func:`rescue_rejected` (safety net): a posting classify_role dropped for a
   rank / signal / domain judgment that still names a target-family word, or
   that matches one of the explicit "show it as Other" rules, is re-admitted so
   it lands in Target or "Other leadership" with a reason (or as a plain keep
   carrying ``other_reason``). Only clear
   non-leadership drops (non-literacy classroom teaching, aides, clerks,
   facilities, food, transport, IT, security, athletics coaching,
   grade-level / team-lead stipends, non-ELA subject chairs and coaches) may
   vanish.
3. :func:`target_decision` says Target or Other, with a reason, and applies the
   secondary-school-only rule (elementary -> Other, "elementary level") and the
   district-level rule (equity / English-instruction roles, and rank-less EL
   titles, are Target only when there is evidence the role is district-level).
   EL *leadership* roles are their own family and carry no district gate: an
   EL-domain word plus a leadership rank is district-shaped the way a C&I
   rank is.

Families are synonym sets matched order-independently on the normalized title;
the tables live in vocabulary.py and the family map in families.py
(``TARGET_FAMILIES`` — the one place that defines the families, their labels
and their report order). The six target groups are AP, English C&I, English
learners, equity, discipline / culture, and instructional coaching, plus the
first-class English chair / coordinator and TOSA admin families. Classroom
teaching is out. Governing rule: tight enough not to get garbage, loose
enough not to accidentally miss something good. Pure, deterministic, never
raises.
"""

from __future__ import annotations

import re

from .decisions import lookup_decision
from .families import (
    FAMILY_AP,
    FAMILY_COACHING,
    FAMILY_DISCIPLINE_CULTURE,
    FAMILY_ENGLISH_CHAIR,
    FAMILY_ENGLISH_CI,
    FAMILY_ENGLISH_LEARNERS,
    FAMILY_EQUITY,
    FAMILY_TOSA_ADMIN,
    TARGET_FAMILIES,
)
from .filters import (
    BUCKET_CURRICULUM_INSTRUCTION,
    BUCKET_EXECUTIVE,
    BUCKET_SCHOOL_ADMIN,
    _ap_dash_rank,
    _chair_family_hit,
    _contains,
    _first_match,
    _out_of_discipline,
    classify_role,
    normalize_title,
)
from .vocabulary import (
    _AP_COURSE_WORDS,
    _AP_SUBJECT_WORDS,
    _BILINGUAL_COMPANIONS,
    _BILINGUAL_REQUIREMENT_RE,
    _CLASSROOM_LITERACY_WORDS,
    _DEAN_FOLLOWING_WORDS,
    _DEAN_PRECEDING_MODIFIERS,
    _DEPT_LEAD_PHRASES,
    _DISTRICT_PLACE_WORDS,
    _DISTRICT_ROLE_NOUNS,
    _DISTRICT_TITLE_WORDS,
    _GRADE_ELEMENTARY,
    _GRADE_SECONDARY,
    _ORDINAL_WORDS,
    _OTHER_LEADERSHIP_PHRASES,
    _OUT_OF_SCOPE_DOMAINS,
    _RESCUABLE_REASON_MARKERS,
    _SCHOOL_LEVEL_TITLE_WORDS,
    _STIPEND_PHRASES,
    _TARGET_AP_PHRASES,
    _TARGET_CHAIR_PHRASES,
    _TARGET_COACH_MODIFIERS,
    _TARGET_COACH_PHRASES,
    _TARGET_DEAN_NOT,
    _TARGET_DEAN_WORDS,
    _TARGET_ENGLISH_WORDS,
    _TARGET_EQUITY_WORDS,
    _TARGET_EXCLUDE_WORDS,
    _TARGET_FAMILY_VETO_PHRASES,
    _TARGET_INCLUSION_COMPANIONS,
    _TARGET_LEARNER_WORDS,
    _TARGET_LITERACY_WORDS,
    _TARGET_OFF_FOCUS_SUBJECTS,
    _TARGET_RANK_BEFORE_ASSISTANT,
    _TARGET_SUPPORT_NOUNS,
    _TARGET_TOKEN_FIXES,
    NON_LEADERSHIP_DROP_MARKERS,
)

GRADE_ELEMENTARY = "elementary"
GRADE_SECONDARY = "secondary"
GRADE_UNKNOWN = "unknown"

REASON_CLASSROOM_LITERACY = "classroom literacy role"
REASON_SCHOOL_LEVEL_EL_EQUITY = "school-level EL/equity role"
REASON_SCHOOL_LEVEL_ENGLISH = "school-level English/ELA role"
CPS_ELEMENTARY_NOTE = "CPS elementary, usually K-8"

_REQ_RE = re.compile(_BILINGUAL_REQUIREMENT_RE)
# "El Sol Academy": a Spanish article in a school name, not "English learner".
_EL_ARTICLE_RE = re.compile(r"\bEl(?=\s+[A-Z][a-z])")
_ASSISTANT_RANK_RE = re.compile(
    r" assistant (?=(?:\w+ ){0,3}(?:chair|chairperson|head|coordinator|director|dean|principal|manager|superintendent) )"
)
_C_AND_I_WORDS = ("curriculum", "instruction", "instructional", "academic",
                  "academics", "teaching", "learning")
# Rank words among _BILINGUAL_COMPANIONS (added 2026-12-07): see _learner_strict.
_BILINGUAL_RANK_COMPANIONS = ("coordinator", "director", "manager", "supervisor", "specialist")


# ---------------------------------------------------------------------------
# Normalization and family detection
# ---------------------------------------------------------------------------

def _norm(text: object) -> str:
    """Padded normalized text with the target-layer token repairs applied."""
    if isinstance(text, str):
        text = _EL_ARTICLE_RE.sub("Elx", text)
    padded = f" {normalize_title(text)} "
    for source, target in _TARGET_TOKEN_FIXES:
        padded = padded.replace(f" {source} ", f" {target} ")
    return " ".join(padded.split()).join((" ", " "))


def _tokens(padded: str) -> list[str]:
    return padded.split()


def _has_rank_ap(title: object, padded: str) -> str | None:
    """Assistant/associate/vice principal, including a bare "AP".

    "AP" is also Advanced Placement and Accounts Payable. A finance/test/course
    word ANYWHERE vetoes it; a subject word vetoes it only directly after "AP"
    ("AP English") and not after a dash ("AP - Language Academy").
    """
    hit = _first_match(padded, _TARGET_AP_PHRASES)
    if hit:
        return hit
    tokens = _tokens(padded)
    if "ap" not in tokens:
        return None
    if any(word in tokens for word in _AP_COURSE_WORDS):
        return None
    index = tokens.index("ap")
    following = tokens[index + 1] if index + 1 < len(tokens) else ""
    if following in _AP_SUBJECT_WORDS and not _ap_dash_rank(title):
        return None
    return "ap"


def is_support_role(title_or_padded: object) -> bool:
    """Aide / clerk / tutor etc. ('assistant' only when not a rank)."""
    stripped = _norm(title_or_padded)
    for rank in _TARGET_RANK_BEFORE_ASSISTANT:
        stripped = stripped.replace(f" {rank} ", " ")
    stripped = _ASSISTANT_RANK_RE.sub(" ", stripped)
    return any(_contains(stripped, noun) for noun in _TARGET_SUPPORT_NOUNS)


def _dean_hit(padded: str) -> bool:
    """A dean rank: not the dean's staff, not "Dean's List", not a person named Dean."""
    if not _first_match(padded, _TARGET_DEAN_WORDS) or _first_match(padded, _TARGET_DEAN_NOT):
        return False
    if is_support_role(padded):
        return False
    tokens = _tokens(padded)
    for index, token in enumerate(tokens):
        if token not in ("dean", "deans"):
            continue
        previous = tokens[index - 1] if index else ""
        following = tokens[index + 1] if index + 1 < len(tokens) else ""
        if index == 0 or previous in _DEAN_PRECEDING_MODIFIERS or following in _DEAN_FOLLOWING_WORDS \
                or index == len(tokens) - 1:
            return True
    return False


def _family_text(padded: str) -> str:
    """Padded text without hiring requirements ("Bilingual Preferred") and
    phrases where a family word means something else ("Grant Writing")."""
    text = _REQ_RE.sub(" ", padded)
    for phrase in _TARGET_FAMILY_VETO_PHRASES:
        text = text.replace(f" {phrase} ", " ")
    return f" {' '.join(text.split())} "


def _equity_hit(fam: str) -> str | None:
    hit = _first_match(fam, _TARGET_EQUITY_WORDS)
    if hit:
        return hit
    if _contains(fam, "inclusion") and _first_match(fam, _TARGET_INCLUSION_COMPANIONS):
        return "inclusion"
    return None


def _learner_any(fam: str) -> str | None:
    """Any English-learner word (bare 'bilingual' included): safety net / coaches."""
    return _first_match(fam, _TARGET_LEARNER_WORDS)


def _learner_strict(fam: str) -> str | None:
    """English-learner word for district-level roles. Bare 'bilingual' counts
    only beside education / program / services / instruction / coach / ..."""
    tokens = _tokens(fam)
    for word in _TARGET_LEARNER_WORDS:
        if word == "bilingual":
            for index, token in enumerate(tokens):
                if token != "bilingual":
                    continue
                prev = tokens[index - 1] if index else ""
                nxt = tokens[index + 1] if index + 1 < len(tokens) else ""
                after_next = tokens[index + 2] if index + 2 < len(tokens) else ""
                for neighbour in (prev, nxt):
                    if neighbour not in _BILINGUAL_COMPANIONS:
                        continue
                    # A rank companion ("coordinator", "director", ...) counts
                    # only when it does not head a different domain:
                    # "Bilingual Coordinator of Family Engagement" is a
                    # family-engagement role whose coordinator happens to be
                    # bilingual, not an EL role — unless what follows "of"
                    # is itself EL work ("Bilingual Coordinator of EL
                    # Services"). Added with the rank companions, 2026-12-07.
                    if neighbour in _BILINGUAL_RANK_COMPANIONS and neighbour == nxt \
                            and after_next == "of":
                        rest = tokens[index + 3:]
                        if not any(t in _TARGET_LEARNER_WORDS for t in rest):
                            continue
                    return "bilingual"
            continue
        if _contains(fam, word):
            return word
    return None


# Words that make an English leadership title a department chair / coordinator
# shape (as opposed to admin-shaped English C&I). See _positive_reason.
_CHAIR_SHAPE_WORDS = ("chair", "chairperson", "head", "lead", "leader",
                      "department", "division", "team lead")


def _chair_hit(fam: str, padded: str) -> str | None:
    """English-chair shape, via the filter's single chair-hit function.

    The domain is checked against the family text (``fam``), which strips
    hiring requirements and phrases where a family word means something
    else — a chair over grant writing is not an English chair. The veto
    and rank checks run against the title as printed. The shape-word
    handling that tells a chair apart from an admin-shaped English C&I
    title lives in :func:`_positive_reason` (``_CHAIR_SHAPE_WORDS``).
    """
    return _chair_family_hit(padded, domain_text=fam)


def _coach_hit(fam: str) -> str | None:
    """Instructional-coach family, any word order."""
    if _contains(fam, "coach") or _contains(fam, "coaches"):
        modifier = _first_match(fam, _TARGET_COACH_MODIFIERS)
        if modifier:
            return f"{modifier} coach"
    return _first_match(fam, _TARGET_COACH_PHRASES)


def _ci_english_hit(padded: str, fam: str) -> str | None:
    """English-scoped C&I leadership: an English-domain word AND a C&I word
    AND a leadership rank. All three are required — that is the line Aaron
    drew (2026-12-07): "Director of English Curriculum" is a target, generic
    "Director of Curriculum and Instruction" is not. "Executive director"
    and superintendent never match, whatever else the title says.
    """
    entry = TARGET_FAMILIES[FAMILY_ENGLISH_CI]
    if _first_match(padded, entry["excluded_phrases"]):
        return None
    domain = _first_match(fam, entry["domain_words"])
    if not domain:
        return None
    ci_word = _first_match(padded, entry["ci_words"])
    if not ci_word:
        return None
    rank = _first_match(padded, entry["rank_words"])
    if not rank:
        return None
    return f"{rank} of {domain} ({ci_word})"


def _el_hit(padded: str, fam: str) -> str | None:
    """English-learner leadership: an EL-domain word AND a leadership rank.

    Matches BEFORE generic English (C&I, chairs, the topic path): "Director
    of English Learner Programs" and "EL Coordinator" are English learners,
    not English C&I. The bilingual-companion rule rides along via
    _learner_strict, so "Bilingual Coordinator of Family Engagement" does
    NOT match — family engagement is not EL work. A "chief" over EL is a
    target, not an executive exclusion (see _decide). No district-evidence
    gate for district-shaped titles: an EL leadership rank is district-shaped
    the way a C&I rank is; the grade-level check still demotes elementary,
    and classroom EL teaching has no rank word here so it never matches.

    School-based leadership is in scope (Aaron, 2026-12-07): a title
    that names a specific school ("ESL Coordinator - Lincoln High School")
    is a Target, the same as a bare "EL Coordinator" — the old Dec 6
    district-level rule no longer applies to rank-bearing EL titles.
    """
    entry = TARGET_FAMILIES[FAMILY_ENGLISH_LEARNERS]
    domain = _learner_strict(fam)
    if not domain:
        return None
    rank = _first_match(padded, entry["rank_words"])
    if not rank:
        return None
    return f"{rank} of {domain}"


def _tosa_admin_hit(padded: str, verdict: dict | None = None) -> str | None:
    """Administrative TOSA: a TOSA / special-assignment title carrying an
    administrative marker. The recognized stepping stone into an AP seat.

    Title-based on purpose: the classifier's Tier 0a coaching rescue claims
    every "tosa" title first (bucket ``curriculum_instruction``), so the
    Tier 0 admin-TOSA rescue almost never runs — the bucket cannot tell an
    admin TOSA from an instructional one. The marker does: "TOSA -
    Administrative" has one, "TOSA - Instructional Coach" does not.
    """
    entry = TARGET_FAMILIES[FAMILY_TOSA_ADMIN]
    assignment = _first_match(padded, entry["phrases"])
    if not assignment:
        return None
    marker = _first_match(padded, entry["admin_markers"])
    if not marker:
        return None
    return f"{assignment} + {marker}"


def _non_instructional_domain(fam: str) -> str | None:
    """An out-of-scope domain (finance, communications, grants...) beside a
    family word, with no curriculum/instruction word to say it is academic."""
    blanked = fam.replace(" communication arts ", " english ")
    if any(_contains(blanked, w) for w in _C_AND_I_WORDS):
        return None
    return _first_match(blanked, _OUT_OF_SCOPE_DOMAINS)


def family_words(title: object) -> list[str]:
    """Every target-family word a title contains (for the safety net)."""
    padded = _norm(title)
    fam = _family_text(padded)
    found: list[str] = []
    ap = _has_rank_ap(title, padded)
    if ap:
        found.append(ap)
    if _dean_hit(padded):
        found.append("dean")
    coach = _coach_hit(fam)
    if coach:
        found.append(coach)
    for words in (_TARGET_LITERACY_WORDS, _TARGET_ENGLISH_WORDS, _TARGET_LEARNER_WORDS):
        hit = _first_match(fam, words)
        if hit:
            found.append(hit)
    eq = _equity_hit(fam)
    if eq:
        found.append(eq)
    if _ci_english_hit(padded, fam):
        found.append("english ci")
    if _el_hit(padded, fam):
        found.append("english learners")
    if _chair_hit(fam, padded):
        found.append("english chair")
    if _tosa_admin_hit(padded):
        found.append("tosa admin")
    return found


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
    if _first_match(scrubbed, _GRADE_SECONDARY):
        return GRADE_SECONDARY, set()
    elementary = {w for w in _GRADE_ELEMENTARY if _contains(scrubbed, w)}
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
    if not school_padded.strip() or _contains(school_padded, "district"):
        return GRADE_UNKNOWN, ""
    grade, elementary_words = _segment_grade(school_padded)
    if grade == GRADE_ELEMENTARY and elementary_means_k8 and elementary_words <= {"elementary"}:
        return GRADE_UNKNOWN, CPS_ELEMENTARY_NOTE
    return grade, ""


# ---------------------------------------------------------------------------
# Safety net
# ---------------------------------------------------------------------------

def is_clear_non_leadership(reason: str) -> bool:
    """True when a classify_role drop reason is a clear non-leadership role.

    Kept as a test helper: its only caller is
    tests/jobsweep/test_target_profile.py, which uses it to check that no
    family-named title is silently dropped. Not used in production.
    """
    lowered = (reason or "").lower()
    return any(marker in lowered for marker in NON_LEADERSHIP_DROP_MARKERS)


def _hit_word(reason: str) -> str:
    match = re.search(r"\('([^']+)'\)", reason or "")
    return match.group(1) if match else ""


def rescue_rejected(title: object, verdict: dict) -> dict | None:
    """Re-admit a posting classify_role dropped that should stay visible.

    Returns a replacement keep=True verdict (``rescued`` True, with the original
    reason; ``other_reason`` when it must be shown as Other with that label), or
    None when the drop stands. What may still vanish: non-literacy classroom
    teaching, paras / aides / clerical / facilities / food / transport / IT /
    security, athletics coaching, grade-level / team-lead stipends, and
    non-ELA academic subjects.
    """
    try:
        if (verdict or {}).get("keep"):
            return None
        reason = str((verdict or {}).get("reason", ""))
        if "empty or unreadable" in reason or "athletics subject" in reason or "subject outside" in reason:
            return None
        padded = _norm(title)
        fam = _family_text(padded)
        words = family_words(title)
        support = is_support_role(padded)

        def rescued(why: str, other_reason: str | None = None) -> dict:
            leader = _first_match(padded, _TARGET_CHAIR_PHRASES + ("coach", "specialist", "dean", "principal"))
            out = {
                "keep": True,
                "bucket": BUCKET_CURRICULUM_INSTRUCTION if leader else "unclassified",
                "reason": f"classifier rejected it ({reason}); rescued: {why}",
                "rescued": True,
                "original_reason": reason,
                "family_word": words[0] if words else "",
            }
            if other_reason:
                out["other_reason"] = other_reason
            return out

        # Grade-level / team-lead stipends stay dropped, unless an English-type
        # subject makes it a department lead ("ELA Team Lead").
        if _first_match(padded, _STIPEND_PHRASES) and not _chair_hit(fam, padded):
            return None

        # User decision c: culture & climate, discipline / student-support
        # leaders and admin-adjacent coordinators are Other, never dropped.
        other = next((label for phrase, label in _OTHER_LEADERSHIP_PHRASES if _contains(padded, phrase)), None)
        # A bare "interventionist" is Other only when no target-family word is
        # present; "Literacy Interventionist" keeps flowing to the target path.
        if other and other.startswith("interventionist") and words:
            other = None
        if other and not support:
            return rescued("shown as other leadership", other)

        if "classroom teaching" in reason:
            # "Specialist, ELA Teacher Qualification" (DPS central office): the
            # word "teacher" names the subject of the job, not the job.
            # "Reading Teacher/Specialist" stays a classroom literacy role.
            if words and not support and not _first_match(
                    padded, ("teacher specialist", "specialist teacher")) and _first_match(
                    padded, ("specialist", "coordinator", "manager", "director", "supervisor")):
                return rescued(f"program role naming '{words[0]}'")
            teacherish = _contains(padded, "teacher") or _contains(padded, "teachers")
            if teacherish and not support:
                # Department lead of an English-type subject: "Lead Teacher, English".
                if _chair_hit(fam, padded):
                    return rescued("English/ELA/literacy department lead (lead teacher)")
                # User decision a: classroom reading / literacy teachers are Other.
                if _first_match(fam, _CLASSROOM_LITERACY_WORDS):
                    return rescued("classroom literacy teacher", REASON_CLASSROOM_LITERACY)
                # "Lead ESL Teacher", "Bilingual Lead Teacher".
                if _learner_any(fam) and (_contains(padded, "lead") or _contains(padded, "leader")):
                    return rescued("lead teacher in an EL / bilingual program", REASON_SCHOOL_LEVEL_EL_EQUITY)
            # "Early Childhood Professional Learning Specialist (Teacher-Citywide)":
            # a specialist/coordinator over professional learning or curriculum
            # that only mentions a teacher in a qualifier.
            if _first_match(padded, ("specialist", "coordinator", "manager", "director")) and _first_match(
                padded, ("professional learning", "professional development", "curriculum",
                         "instruction", "instructional")
            ) and not support and not _out_of_discipline(padded):
                return rescued("instructional specialist whose title mentions a teacher",
                               "specialist over professional learning / curriculum")
            return None

        if "health / therapy" in reason:
            if _contains(padded, "interventionist") or _contains(padded, "interventionists"):
                if _first_match(fam, _TARGET_LITERACY_WORDS):
                    return rescued("literacy interventionist")
                if _first_match(fam, _TARGET_ENGLISH_WORDS) or _learner_any(fam):
                    return rescued("English / EL interventionist")
                if any(_contains(padded, w) for w in ("coach", "lead", "mtss", "academic", "rti")):
                    return rescued("interventionist with a coach / lead / MTSS role",
                                   "interventionist / coach (not classroom)")
            return None

        # Tier-1 kill words that are legitimate beside a family word.
        hit = _hit_word(reason)
        if hit in ("developer", "developers") and words and not support:
            return rescued("curriculum developer")
        if hit in ("monitor", "monitors") and words and (
            _contains(padded, "compliance") or _contains(padded, "title iii")
        ):
            return rescued("compliance monitor", REASON_SCHOOL_LEVEL_EL_EQUITY)

        if any(marker in reason for marker in _RESCUABLE_REASON_MARKERS):
            # Department / division leader with no subject named.
            if (_first_match(padded, _DEPT_LEAD_PHRASES) and not _chair_hit(fam, padded)
                    and not _out_of_discipline(padded) and not words):
                return rescued("department / division leader (subject not named)",
                               "department leader, subject not stated")
            # A strong leadership noun over a domain the tables do not know.
            if "no recognized education domain" in reason and not support and re.search(
                r"'(?:executive director|directors?|administrator|supervisor|officer|chief|vice president)'", reason
            ):
                return rescued("leadership title in an unrecognized domain",
                               "leadership role, domain not recognized")
            if words and not support:
                return rescued(f"names target-family word '{words[0]}'")
        return None
    except Exception:
        return None


def resolve_verdict(title: object, *, rescue: bool = True, decisions: dict | None = None,
                    pay_grade: str | None = None) -> dict:
    """classify_role, then the safety-net rescue. What run.py calls.

    A recorded decision wins before any of that: an exact normalized-title
    match in the decisions file is Target / Other / dropped outright.
    ``decisions=None`` loads the default file; pass ``{}`` to disable
    overrides (tests that need the bare tables do this).
    ``pay_grade`` is the posting's pay grade (see filters.classify_role):
    an administrative pay grade is a leadership-level signal for titles the
    word tables would otherwise drop for lack of a recognized domain.
    """
    decision = lookup_decision(normalize_title(title), decisions)
    if decision is not None:
        verdict = str(decision.get("verdict", ""))
        label = f"recorded decision ({decision.get('date', 'undated')}): {decision.get('reason', '')}"
        if verdict == "drop":
            return {"keep": False, "bucket": "excluded", "reason": label,
                    "decision": True, "decision_verdict": verdict}
        return {"keep": True,
                "bucket": str(decision.get("bucket") or "curriculum_instruction"),
                "reason": label, "decision": True, "decision_verdict": verdict}
    verdict = classify_role(title, pay_grade=pay_grade)
    if rescue and not verdict.get("keep"):
        return rescue_rejected(title, verdict) or verdict
    return verdict


# ---------------------------------------------------------------------------
# Target decision
# ---------------------------------------------------------------------------

def target_decision(title: object, verdict: dict, school: object = "", *,
                    location: object = "", district_level_location: bool = False,
                    elementary_means_k8: bool = False,
                    decisions: dict | None = None) -> tuple[bool, str]:
    """``(is_target, reason)``.

    ``school`` feeds the grade-level check; ``location`` / ``district_level_location``
    (the posting sits at the district office) feed the district-level check.
    ``decisions=None`` loads the recorded-decisions file; pass ``{}`` to
    disable overrides.
    """
    match, reason, _family = target_decision_with_family(
        title, verdict, school, location=location,
        district_level_location=district_level_location,
        elementary_means_k8=elementary_means_k8, decisions=decisions)
    return match, reason


def target_decision_with_family(title: object, verdict: dict, school: object = "", *,
                                location: object = "", district_level_location: bool = False,
                                elementary_means_k8: bool = False,
                                decisions: dict | None = None) -> tuple[bool, str, str | None]:
    """``(is_target, reason, family)`` — the family key is one of
    :mod:`jobsweep.families` (``None`` when not a target). The report groups
    target matches by family; ``target_decision`` is the 2-tuple wrapper.
    """
    try:
        return _decide(title, verdict or {}, school, str(location or ""),
                       bool(district_level_location), bool(elementary_means_k8),
                       decisions)
    except Exception as exc:  # pragma: no cover
        return False, f"target check error: {type(exc).__name__}", None


def _district_evidence(padded: str, school: object, location: str, at_district_office: bool) -> str:
    """Why this looks district-level, or "" when it is school-level / unclear."""
    if at_district_office:
        return "posted at the district office"
    place = _norm(f"{school or ''} {location}")
    place_hit = _first_match(place, _DISTRICT_PLACE_WORDS)
    if place_hit:
        return f"location names '{place_hit}'"
    # A bare district-wide location ("District", "Districtwide", "District 207").
    loc = _norm(location).strip()
    if re.fullmatch(r"(school )?district( wide|wide)?( \d+)?|districtwide", loc):
        return "location is district-wide"
    # "... 2027-28 School Year" / "SY26-27" is a date, not a school.
    padded = re.sub(r" (sy )?\d{2,4} \d{2,4} school year | school year | sy ?\d{2} \d{2} ", " ", padded)
    title_hit = _first_match(padded, _DISTRICT_TITLE_WORDS)
    if title_hit:
        return f"title says '{title_hit}'"
    if _first_match(padded, _SCHOOL_LEVEL_TITLE_WORDS):
        return ""
    noun = _first_match(padded, _DISTRICT_ROLE_NOUNS)
    if noun:
        return f"program {noun} title"
    return ""


def _decide(title: object, verdict: dict, school: object, location: str,
            at_district_office: bool, k8_flag: bool,
            decisions: dict | None = None) -> tuple[bool, str, str | None]:
    padded = _norm(title)
    fam = _family_text(padded)
    bucket = verdict.get("bucket", "")

    # A dropped posting is never a target, even if the title names a family
    # word ("TOSA - Administrative Intern" names the TOSA family but is an
    # internship below the rank). run.py only calls this on kept postings;
    # this is the backstop for direct callers. A verdict with no "keep" key
    # (synthetic test verdicts) still flows through.
    if verdict.get("keep") is False:
        return False, "classifier dropped it", None

    # The recorded decision and the English-C&I / English-learner hits are
    # computed once here and passed down to _positive_reason, which used to
    # re-look all three up for the same title.
    decision = lookup_decision(normalize_title(title), decisions)

    # The English-C&I and English-learner hits are computed up front: a
    # "chief" over English curriculum / instruction or over EL programs is a
    # target, not an executive exclusion.
    ci_hit = _ci_english_hit(padded, fam)
    el_hit = _el_hit(padded, fam)

    if _contains(padded, "executive director"):
        return False, "executive level", None
    # "Assistant Principal - Chief Sealth High School": "chief" inside a school
    # name does not make the role executive when an AP rank is present.
    ap_rank = _has_rank_ap(title, padded)
    for word, label in _TARGET_EXCLUDE_WORDS:
        if _contains(padded, word) and not (word == "chief" and ap_rank) \
                and not (word == "chief" and (ci_hit or el_hit)):
            return False, f"{label} level", None
    if bucket == BUCKET_EXECUTIVE:
        return False, "executive level", None
    if verdict.get("other_reason"):
        label = str(verdict["other_reason"])
        # User decision 2026-12-06: discipline / student-support leadership is
        # real admin work and belongs on the list (secondary / unknown only).
        if label.startswith("discipline / student-support"):
            grade = grade_level_detail(title, school, k8_flag)[0]
            if grade == GRADE_ELEMENTARY:
                return False, "elementary level", None
            return True, label + (" [grade level unknown]" if grade == GRADE_UNKNOWN else ""), FAMILY_DISCIPLINE_CULTURE
        return False, label, None

    match, why, family = _positive_reason(
        title, padded, fam, bucket, school, location, at_district_office, verdict, decisions,
        decision=decision, ci_hit=ci_hit, el_hit=el_hit)
    if not match:
        if verdict.get("rescued") and not why.startswith("school-level"):
            return False, (f"classifier rejected it ({verdict.get('original_reason', '')}) but it "
                           f"names '{verdict.get('family_word', '')}'; shown so nothing is silently dropped"), None
        if str(verdict.get("reason", "")).startswith("unsure:"):
            # An unsure keep no family claims: keep the filter's reason
            # visible, so the evidence that kept it (e.g. an admin pay
            # grade) is not replaced by a generic "outside your target
            # list". Same " [...]" annotation convention as the grade-level
            # flag above.
            return False, f"{why} [{verdict['reason']}]", None
        return False, why, None

    grade, note = grade_level_detail(title, school, k8_flag)
    if grade == GRADE_ELEMENTARY:
        return False, "elementary level", None
    if grade == GRADE_UNKNOWN:
        why += f" [{note}]" if note else " [grade level unknown]"
    return True, why, family


# Sentinel for _positive_reason: _decide passes the decision and the CI / EL
# hits it already computed; a direct caller leaves them unset and they are
# looked up inside.
_NOT_COMPUTED = object()


def _positive_reason(title: object, padded: str, fam: str, bucket: str, school: object,
                     location: str, at_district_office: bool, verdict: dict,
                     decisions: dict | None = None, decision: object = _NOT_COMPUTED,
                     ci_hit: object = _NOT_COMPUTED, el_hit: object = _NOT_COMPUTED
                     ) -> tuple[bool, str, str | None]:
    # A recorded decision wins before the word tables (the family is recorded
    # with it when the decision was made; without one the report groups it
    # under "Other targets").
    if decision is _NOT_COMPUTED:
        decision = lookup_decision(normalize_title(title), decisions)
    if decision is not None:
        dverdict = str(decision.get("verdict", ""))
        why = f"recorded decision ({decision.get('date', 'undated')}): {decision.get('reason', '')}"
        if dverdict == "target":
            return True, why, str(decision.get("family") or "")
        return False, why, None

    ap = _has_rank_ap(title, padded)
    if ap:
        return True, f"assistant/associate principal ('{ap}')", FAMILY_AP

    # "(Lead Coach) Regular Teacher": a classroom posting that mentions coaching.
    if _contains(padded, "regular teacher"):
        return False, "classroom teacher posting that mentions a coach role", None

    if bucket == BUCKET_SCHOOL_ADMIN and _contains(padded, "principal"):
        return False, "principal (not assistant/associate)", None

    tosa = _tosa_admin_hit(padded, verdict)
    if tosa:
        return True, f"administrative TOSA ('{tosa}')", FAMILY_TOSA_ADMIN

    # English learners BEFORE generic English: an EL title never lands in
    # English C&I or English chair.
    if el_hit is _NOT_COMPUTED:
        el_hit = _el_hit(padded, fam)
    if el_hit:
        return True, f"English-learner leader ('{el_hit}')", FAMILY_ENGLISH_LEARNERS

    if ci_hit is _NOT_COMPUTED:
        ci_hit = _ci_english_hit(padded, fam)
    if ci_hit:
        return True, f"English curriculum & instruction leader ('{ci_hit}')", FAMILY_ENGLISH_CI

    if _dean_hit(padded):
        return True, "dean", FAMILY_DISCIPLINE_CULTURE

    coach = _coach_hit(fam)
    on_focus = bool(
        _first_match(fam, _TARGET_LITERACY_WORDS) or _first_match(fam, _TARGET_ENGLISH_WORDS)
        or _learner_any(fam) or _equity_hit(fam)
    )
    off_subject = None if on_focus else (
        _out_of_discipline(fam) or _first_match(fam, _TARGET_OFF_FOCUS_SUBJECTS)
    )
    if (coach or _contains(padded, "coach")) and off_subject:
        return False, f"coach in a subject outside ELA / EL / equity / literacy ('{off_subject}')", None
    if coach:
        return True, f"coach / instructional leader ('{coach}')", FAMILY_COACHING
    if _contains(padded, "coach") and on_focus:
        return True, "coach in an ELA / EL / equity / literacy area", FAMILY_COACHING

    offdomain = _non_instructional_domain(fam)

    chair = _chair_hit(fam, padded)
    if chair:
        if offdomain:
            return False, f"leadership role outside your target list (non-instructional domain '{offdomain}')", None
        if _first_match(padded, _CHAIR_SHAPE_WORDS):
            return True, f"English/ELA/humanities department leader ('{chair}')", FAMILY_ENGLISH_CHAIR
        if _first_match(padded, _SCHOOL_LEVEL_TITLE_WORDS):
            # School-scoped English coordinator ("ELA Program Coordinator
            # (High School)"): department-level leadership at one school,
            # not district C&I — same family as the department chairs.
            return True, f"English/ELA/humanities department leader ('{chair}')", FAMILY_ENGLISH_CHAIR
        # Admin-shaped English leadership (director / coordinator / ...) with
        # no department-leader word ("department", "chair", "head", "lead")
        # and no school scope: not a chair — fall through to the literacy /
        # district-topic checks, which file it as English C&I. ("Director of
        # Literacy" and "Coordinator of English Language Arts" live here,
        # not in chairs.)

    lit = _first_match(fam, _TARGET_LITERACY_WORDS)
    if lit:
        if offdomain:
            return False, f"leadership role outside your target list (non-instructional domain '{offdomain}')", None
        return True, f"literacy-related ('{lit}')", FAMILY_ENGLISH_CI

    # EL / equity / English instruction: Target only when district-level.
    # (Rank-bearing EL titles never reach here — the EL family above claims
    # them first. What reaches here is a rank-less EL title, e.g. an EL
    # program name, which still needs district evidence.)
    topic = None
    eq = _equity_hit(fam)
    if eq:
        topic = ("equity", eq, FAMILY_EQUITY)
    else:
        learner = _learner_strict(fam)
        if learner:
            topic = ("English learner / bilingual", learner, FAMILY_ENGLISH_LEARNERS)
        else:
            english = _first_match(fam, _TARGET_ENGLISH_WORDS)
            if english:
                topic = ("English / ELA instruction", english, FAMILY_ENGLISH_CI)
    if topic:
        if offdomain:
            return False, f"leadership role outside your target list (non-instructional domain '{offdomain}')", None
        evidence = _district_evidence(padded, school, location, at_district_office)
        if evidence:
            return True, f"district-level {topic[0]} role ('{topic[1]}'; {evidence})", topic[2]
        return False, (REASON_SCHOOL_LEVEL_ENGLISH if topic[0].startswith("English /")
                       else REASON_SCHOOL_LEVEL_EL_EQUITY), None

    return False, "leadership role outside your target list", None

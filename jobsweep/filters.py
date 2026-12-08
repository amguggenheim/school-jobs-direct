"""Deterministic role classifier for the administrator job hunt.

The hunt targets six role groups (Aaron, 2026-12-07): AP roles, English
C&I roles, English-learner roles, equity roles, discipline / culture roles,
and instructional coaching roles — plus the first-class English chair /
coordinator and TOSA admin families. Instructional coaching is explicitly
wanted. Classroom teaching is out.

So, at the classifier level (the target profile in target.py narrows this
further to the five groups):

**IN**  — assistant / associate / vice principal, principal, dean, campus or
          building administrator, head of school, director / executive
          director / coordinator / supervisor of curriculum & instruction or
          of another instructional or student-support district function,
          assistant superintendent, superintendent, chief academic officer.

**OUT** — classroom teaching, paraprofessionals and aides, athletics and
          other non-instructional coaching, non-administrative TOSAs,
          clerical, facilities, food service, transportation, IT, security,
          health and therapy practitioner roles, substitutes, and
          leadership roles in non-instructional domains (finance, HR,
          technology, operations, communications, facilities).

Design rules for this module, all of which the test suite leans on:

* **Pure and deterministic.** No network, no API, no file I/O, no clock.
  The same title always produces the same verdict.
* **Never raises.** Any input at all — ``None``, ``b"bytes"``, 500 characters
  of emoji, an object whose ``__str__`` throws — returns a dict.
* **Kill beats keep, except that a real rank downgrades most kills to
  ``unsure:``.** Kill words CAN appear in legitimate administrator titles
  ("Assistant Principal - Cook Elementary"), so only the below-tier and
  clerical groups beat a rank outright; see tier 1 below. The kill list
  contains ``teacher`` but not ``teaching`` ("Director of Teaching and
  Learning" must survive), ``counselor`` but not ``counseling``
  ("Director of School Counseling" must survive), and why it does not contain
  ``technology`` (so "Director of Instructional Technology" survives while
  "Director of Technology" is dropped one tier later as an out-of-scope
  domain).
* **Recall over precision: a miss is worse than a borderline hit.**
  Governing rule, in the user's words: tight enough not to get garbage,
  loose enough not to accidentally miss something good. Titles that carry a
  real leadership noun in an unrecognized domain are kept with a reason
  prefixed ``unsure:``; the renderer breaks those out into a clearly labeled
  "Possible / unsure" section instead of mixing them in or dropping them.
  Borderline goes to Other with a reason (a near miss), never silently
  dropped — and the English chair / coordinator family is kept directly
  (tier 0b) instead of killed-then-rescued.

Pattern vocabulary was seeded from ``config/job_titles.txt`` and then
tightened for this single hunt. That file is now a frozen seed archive;
``jobsweep/vocabulary.py`` is the live source of truth — do not maintain
both. (An earlier version of this note said the "# Instructional Coach"
section moved from keep to kill; that was reversed -- instructional
coaching is in scope.)
"""

from __future__ import annotations

import html
import re
import unicodedata

# Vocabulary lives in its own module: these are long, purely declarative
# word tables, and keeping them here buried the tiering logic below.
from .families import FAMILY_ENGLISH_CHAIR, FAMILY_TOSA_ADMIN, TARGET_FAMILIES
from .vocabulary import (  # noqa: F401 — re-exported for tests
    _ABBREVIATIONS,
    _AP_RANK_PATTERN,
    _CURRICULUM_INSTRUCTION_DOMAINS,
    _IN_SCOPE_DOMAINS,
    _KEEP_EXECUTIVE,
    _KEEP_INSTRUCTIONAL_COACH,
    _KILL_ATHLETIC_PRACTITIONER,
    _KILL_BELOW_ADMIN_TIER,
    _KILL_CLERICAL,
    _KILL_FACILITIES,
    _KILL_FOOD,
    _KILL_HEALTH_PRACTITIONER,
    _KILL_IT,
    _KILL_MISC,
    _KILL_NON_INSTRUCTIONAL_COACHING,
    _KILL_PARA_SUPPORT,
    _KILL_SECURITY,
    _KILL_TEACHING,
    _KILL_TRANSPORT,
    _NEGATIVE_ATHLETICS,
    _NEGATIVE_CHILDCARE,
    _NEGATIVE_CLUBS,
    _NEGATIVE_CONTEXT_GROUPS,
    _NEGATIVE_PERFORMING_ARTS,
    _OUT_OF_SCOPE_DOMAINS,
    _PHRASE_REWRITES,
    _SOFT_SCHOOL_ADMIN,
    _STRONG_LEADERSHIP_NOUNS,
    _STRONG_SCHOOL_ADMIN,
    _TARGET_CHAIR_VETO,
    _TIER1_KILL_GROUPS,
    _VP_NOT_PRINCIPAL_WORDS,
    _WEAK_LEADERSHIP_NOUNS,
)

# Buckets in the public contract. Anything not kept is "excluded".
BUCKET_SCHOOL_ADMIN = "school_admin"
BUCKET_DISTRICT_ADMIN = "district_admin"
BUCKET_CURRICULUM_INSTRUCTION = "curriculum_instruction"
BUCKET_EXECUTIVE = "executive"
BUCKET_EXCLUDED = "excluded"

VALID_BUCKETS = frozenset(
    {
        BUCKET_SCHOOL_ADMIN,
        BUCKET_DISTRICT_ADMIN,
        BUCKET_CURRICULUM_INSTRUCTION,
        BUCKET_EXECUTIVE,
        BUCKET_EXCLUDED,
    }
)

# A kept job whose `reason` starts with this prefix is a borderline match.
# The renderer uses `is_unsure()` to split these into their own section, so
# the digest never silently passes a guess off as a confident hit.
UNSURE_REASON_PREFIX = "unsure:"


# Administrative pay grades (Aaron, 2026-12-07): a posting that carries one
# — Cherry Creek "Grade ADMIN09", Aurora "Salary Range: APT 3", Adams 14
# "ADM-04" — is on an administrator salary schedule, which is a
# leadership-level signal in classification. A classified hourly grade is
# NOT a signal: "Grade G18" ($28–$35/hr), "Classified Grade O/N", ESP08 /
# ESP11, "CS grade" have no admin/apt/adm token followed by digits and
# never match. The detector reads the grade the salary resolver sets on the
# posting (`pay_grade`), or the raw salary text when the resolver has
# not run — a posting with no pay information at all simply has no grade,
# and a missing dollar salary never counts against a posting (nothing in
# this module reads dollars; the boost below is additive only).
_ADMIN_PAY_GRADE_RES = (
    re.compile(r"\badmin\s*\d{1,3}\b", re.IGNORECASE),
    # Aurora writes APT 3; the schedule (and the resolver) write ATP 3.
    re.compile(r"\b(?:apt|atp)\s*\d{1,3}\b", re.IGNORECASE),
    re.compile(r"\badm-?\d{1,3}\b", re.IGNORECASE),
)


def admin_pay_grade_match(text: object) -> str | None:
    """The administrative pay grade named in `text`, or None.

    Accepts a bare grade ("ADMIN09") or a longer salary blurb ("Range 9,
    Grade ADMIN09"). Never raises; anything unparseable is not a grade.
    """
    try:
        if not isinstance(text, str) or not text.strip():
            return None
        for rx in _ADMIN_PAY_GRADE_RES:
            match = rx.search(text)
            if match:
                return match.group(0).strip()
        return None
    except Exception:  # pragma: no cover - defensive, mirrors module contract
        return None


def is_admin_pay_grade(text: object) -> bool:
    """True when `text` names an administrative pay grade (see above)."""
    return admin_pay_grade_match(text) is not None

# Longest title we will look at. Real postings are under ~200 characters;
# anything beyond this is a scraper grabbing a page of body text, and
# matching against megabytes of it buys nothing.
_MAX_TITLE_CHARS = 2000



_CAMEL_SPLIT = re.compile(r"(?<=[a-z]{3})(?=[A-Z][a-z])")
_DOTTED_INITIALISM = re.compile(r"(?<![a-z])(?:[a-z]\.){2,}[a-z]?(?![a-z])")


def normalize_title(raw: object) -> str:
    """Reduce any input to a lowercase, space-separated bag of words.

    Handles the hostile cases the digest actually sees: HTML entities (single
    and double-escaped), stray markup, smart quotes and en/em dashes,
    accented or full-width characters, emoji, control characters, tabs and
    newlines, and non-string input. Returns ``""`` for anything that reduces
    to nothing.

    After this function the only characters left are ``a-z``, ``0-9`` and
    single spaces, which is what lets the pattern tables use plain substring
    matching on a space-padded string instead of regex — exact word-boundary
    behavior with no escaping pitfalls.
    """
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        try:
            text = raw.decode("utf-8", "replace")
        except Exception:
            return ""
    elif isinstance(raw, str):
        text = raw
    else:
        try:
            text = str(raw)
        except Exception:
            # An object whose __str__ raises still must not take the run down.
            return ""

    if len(text) > _MAX_TITLE_CHARS:
        text = text[:_MAX_TITLE_CHARS]

    # Two unescape passes cover the double-encoded entities that show up when
    # an ATS escapes already-escaped markup ("&amp;amp;nbsp;").
    for _ in range(2):
        unescaped = html.unescape(text)
        if unescaped == text:
            break
        text = unescaped

    # Drop anything that looks like a tag; scrapers occasionally capture
    # "<b>Assistant Principal</b>" or a stray "<br/>".
    if "<" in text:
        out_chars: list[str] = []
        in_tag = False
        for char in text:
            if char == "<":
                in_tag = True
            elif char == ">":
                in_tag = False
                out_chars.append(" ")
            elif not in_tag:
                out_chars.append(char)
        text = "".join(out_chars)

    # NFKD then dropping combining marks folds accents and full-width forms
    # down to plain ASCII letters.
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))

    # "AssistantPrincipal": split a lowercase run of 3+ letters from a following
    # capitalized word. (Not "McKinney" or "PreK".)
    text = _CAMEL_SPLIT.sub(" ", text)

    text = text.casefold()
    # Dotted initialisms collapse to one token: "A.P." -> "ap", "E.L.L." ->
    # "ell", "V.P." -> "vp". A letter run glued to a word ("Asst.Principal")
    # is left alone.
    text = _DOTTED_INITIALISM.sub(lambda m: m.group(0).replace(".", ""), text)
    text = text.replace("&", " and ")

    # Everything that is not a letter or digit becomes a space. Emoji,
    # punctuation, control characters and unicode whitespace all collapse here.
    cleaned = [ch if (ch.isascii() and ch.isalnum()) else " " for ch in text]
    tokens = "".join(cleaned).split()

    tokens = _expand_vp(tokens)
    tokens = [_ABBREVIATIONS.get(token, token) for token in tokens]
    normalized = " ".join(tokens)
    # Re-split because an abbreviation can expand into two words ("sped").
    normalized = " ".join(normalized.split())

    # Word-boundary rewrites. A raw substring replace corrupted titles: "c and
    # i" matched inside "academi(c and i)nstructional", producing
    # "academicurriculum and instructionnstructional", and "t and l" turned
    # "assessment and learning" into "assessmenteaching and learningearning".
    # Padding with spaces and requiring the phrase to be space-delimited is
    # what makes these whole-word. Longest source first, so "multi tiered
    # system of supports" is not pre-empted by "multi tiered".
    padded_for_rewrite = f" {normalized} "
    for source, target in sorted(_PHRASE_REWRITES, key=lambda pair: -len(pair[0])):
        padded_for_rewrite = padded_for_rewrite.replace(f" {source} ", f" {target} ")
    normalized = " ".join(padded_for_rewrite.split())
    # "Principal, Assistant" / "Principal (Assistant)": the rank written
    # backwards. Only when the title STARTS with it ("Principal Assistant to
    # the Superintendent" is somebody's assistant).
    if normalized.startswith("principal assistant") and not normalized.startswith(
        ("principal assistant to", "principal assistant for")
    ):
        normalized = "assistant principal" + normalized[len("principal assistant"):]
    return normalized


def _expand_vp(tokens: list[str]) -> list[str]:
    """"VP" -> "vice principal", unless a finance/HR/etc. word follows it."""
    out: list[str] = []
    for index, token in enumerate(tokens):
        if token != "vp":
            out.append(token)
            continue
        following = [t for t in tokens[index + 1:index + 4] if t not in ("of", "for", "and")]
        if following and following[0] in _VP_NOT_PRINCIPAL_WORDS:
            out.extend(["vice", "president"])
        else:
            out.extend(["vice", "principal"])
    return out


_AP_DASH_RE = re.compile(r"^\s*A\.?\s?P\.?\s*[-\u2013\u2014|:]\s*\S")
_AP_DASH_VETO = (
    "teacher", "specialist", "finance", "financial", "payable", "accounts",
    "invoice", "payroll", "reader", "test", "proctor", "clerk", "analyst",
    "coordinator", "manager", "exam", "course", "seminar",
)


def _ap_dash_rank(title: object) -> bool:
    """True for a title that starts "AP - <something>" and is not finance/course."""
    try:
        raw = html.unescape(str(title or ""))
    except Exception:
        return False
    if not _AP_DASH_RE.match(raw):
        return False
    padded = f" {normalize_title(raw)} "
    return not any(_contains(padded, word) for word in _AP_DASH_VETO)


def _chair_family_hit(padded: str, domain_text: str | None = None) -> str | None:
    """English / ELA / humanities / literacy department chair or coordinator
    shape: a subject word from the chair family plus a chair / coordinator
    rank word. Reads the lists from :mod:`jobsweep.families` so the family
    map stays the single source of truth.

    The domain is checked against ``domain_text`` when given, else against
    ``padded``: the target layer passes its family text, which strips
    hiring requirements and phrases where a family word means something
    else ("Grant Writing"), so a chair over grant writing is not an
    English chair there — while this tier reads the title as printed.
    """
    entry = TARGET_FAMILIES[FAMILY_ENGLISH_CHAIR]
    if _first_match(padded, _TARGET_CHAIR_VETO):
        return None
    if not _first_match(domain_text if domain_text is not None else padded,
                       entry["domain_words"]):
        return None
    return _first_match(padded, entry["rank_words"])


def _contains(padded: str, phrase: str) -> bool:
    """Whole-word phrase test against a space-padded normalized title."""
    return f" {phrase} " in padded


def _first_match(padded: str, phrases: tuple[str, ...]) -> str | None:
    """Return the first phrase from ``phrases`` present in ``padded``."""
    for phrase in phrases:
        if _contains(padded, phrase):
            return phrase
    return None



# Academic subjects outside the user's own discipline. A coaching or specialist
# posting in one of these is real work, but it is not HIS work — he asked for
# ELA and literacy and said plainly of the rest, "we don't need math and
# below". The README says the same.
#
# These are NOT dropped, because a drop is silent and expensive: "Instructional
# Coach - Math and Literacy" would be a genuine miss. They are demoted to the
# labeled `unsure:` section instead, which costs one skim line and keeps the
# confident list his.
_OUT_OF_DISCIPLINE_SUBJECTS = (
    "math", "mathematics", "numeracy", "algebra", "geometry", "calculus",
    "science", "biology", "chemistry", "physics", "stem", "steam",
    "social studies", "social science", "history", "civics", "geography",
    "world language", "world languages", "foreign language", "spanish",
    "french", "mandarin", "german", "latin",
    "music", "general music", "vocal", "band", "orchestra", "choral",
    "art", "visual art", "visual arts", "fine arts",
    "physical education", "health education", "driver education",
    "computer science", "technology education", "engineering", "robotics",
)


def _out_of_discipline(padded: str) -> str | None:
    """The out-of-discipline subject named in a title, if any and if no ELA one.

    A title naming BOTH an in-discipline and an out-of-discipline subject
    ("Math and Literacy Coach") is treated as in-discipline — the asymmetry
    says keep it confidently rather than bury it.
    """
    in_discipline = _first_match(padded, (
        "literacy", "biliteracy", "english language arts", "language arts",
        "ela", "english", "reading", "writing", "composition",
        # A title that ALSO names an EL / equity / humanities word is in
        # discipline: "Bilingual Spanish Instructional Coach", "Math & ELD
        # Instructional Coach", "Director of Science and Humanities".
        "humanities", "elar", "rla", "bilingual", "multilingual", "el", "esl",
        "eld", "mll", "esol", "enl", "tesol", "dual language", "newcomer",
        "equity", "dei", "diversity", "belonging", "culturally responsive",
    ))
    if in_discipline:
        return None
    return _first_match(padded, _OUT_OF_DISCIPLINE_SUBJECTS)


def _coaching_verdict(padded: str, phrase: str) -> dict:
    """Keep an instructional-coaching title; drop out-of-discipline subjects.

    These were briefly flagged `unsure:` instead of dropped, on the usual
    reasoning that a drop is silent. The user settled it directly — "no math
    district jobs needed" — so they are dropped outright and do not take up a
    line. They still appear in the report's "Filtered out" audit with this
    reason, so the decision stays visible and reversible.
    """
    subject = _out_of_discipline(padded)
    if subject:
        return _verdict(
            False,
            BUCKET_EXCLUDED,
            f"subject outside the ELA/literacy focus ('{subject}')",
        )
    return _verdict(
        True, BUCKET_CURRICULUM_INSTRUCTION, f"instructional coaching role ('{phrase}')"
    )


def _verdict(keep: bool, bucket: str, reason: str) -> dict:
    """Build the contract's return dict, defensively."""
    if bucket not in VALID_BUCKETS:
        bucket = BUCKET_EXCLUDED if not keep else BUCKET_DISTRICT_ADMIN
    return {"keep": bool(keep), "bucket": bucket, "reason": str(reason)}


def classify_role(title: str, pay_grade: str | None = None) -> dict:
    """Classify one job title.

    Returns ``{"keep": bool, "bucket": str, "reason": str}`` where ``bucket``
    is one of ``school_admin``, ``district_admin``, ``curriculum_instruction``,
    ``executive`` or ``excluded``.

    A kept verdict whose ``reason`` begins with ``"unsure:"`` is a borderline
    match that the renderer surfaces in its own labeled section — use
    :func:`is_unsure` rather than string-matching the prefix at call sites.

    ``pay_grade`` is the posting's pay grade as posted (e.g. "ADMIN09",
    "APT 3", "ADM-04") or the raw salary text. An administrative pay grade
    is a leadership-level signal: a title that would otherwise be dropped
    only for lack of a recognized domain / leadership signal is kept as
    `unsure:` instead. It never overrides a positive out-of-scope or
    off-discipline drop, and a missing grade changes nothing — absence of
    pay information is not evidence about the role.

    Never raises. Any unexpected input, including ``None``, returns a dict.
    """
    try:
        return _classify_role_inner(title, pay_grade)
    except Exception as exc:  # pragma: no cover - last-resort safety net
        # The contract says this function cannot raise. If the pattern tables
        # ever grow something pathological, the sweep degrades to "this one
        # title was dropped, and the reason says why" instead of dying.
        return _verdict(False, BUCKET_EXCLUDED, f"classifier error: {type(exc).__name__}")


def _classify_role_inner(title: str, pay_grade: str | None = None) -> dict:
    normalized = normalize_title(title)
    if not normalized:
        return _verdict(False, BUCKET_EXCLUDED, "empty or unreadable title")

    padded = f" {normalized} "

    # An administrative pay grade is a leadership-level signal (see
    # is_admin_pay_grade). Where the tiers below drop a title ONLY for lack
    # of a recognized domain / leadership signal, the grade supplies the
    # missing signal and the posting is kept as `unsure:` instead. It does
    # not touch positive out-of-scope / off-discipline / kill-word drops.
    grade = admin_pay_grade_match(pay_grade)

    def _no_signal_drop(reason: str) -> dict:
        if grade:
            return _verdict(
                True,
                BUCKET_DISTRICT_ADMIN,
                f"{UNSURE_REASON_PREFIX} admin pay grade ('{grade}') but {reason}",
            )
        return _verdict(False, BUCKET_EXCLUDED, reason)

    # --- Tier 0a: instructional coaching rescue ---------------------------
    # Has to run ahead of tier 1 because "Mentor Teacher" and "Teacher on
    # Special Assignment - Literacy" both contain "teacher", which is a
    # classroom-role kill. The negative-subject and support-role lists are
    # consulted here so a sport or an aide still loses: "Wrestling Coach"
    # never matches an instructional phrase in the first place, and
    # "Instructional Coach Aide" is caught as support staff.
    coaching_phrase = _first_match(padded, _KEEP_INSTRUCTIONAL_COACH)
    # Districts brand their coaching roles ("Instructional Excellence RAiSE
    # Coach" at Cherry Creek), so the two words need not be adjacent.
    if not coaching_phrase and _contains(padded, "instructional") and _contains(padded, "coach"):
        coaching_phrase = "instructional ... coach"
    # "Teacher Mentor/Coach", "Teacher Development Coach", "Teacher
    # Effectiveness Coach": coaching OF teachers. A sport coach is still caught
    # by the negative-subject check below.
    if not coaching_phrase and _contains(padded, "teacher") and _contains(padded, "coach") and any(
        _contains(padded, w) for w in (
            "mentor", "development", "effectiveness", "induction", "support",
            "growth", "improvement", "evaluation", "quality", "leader",
        )
    ):
        coaching_phrase = "teacher ... coach"
    if coaching_phrase:
        blocked_by = (
            _first_match(padded, _KILL_PARA_SUPPORT)
            or _first_match(padded, _KILL_BELOW_ADMIN_TIER)
            or _first_match(padded, _KILL_NON_INSTRUCTIONAL_COACHING)
        )
        negative_subject = None
        for _label, phrases in _NEGATIVE_CONTEXT_GROUPS:
            negative_subject = _first_match(padded, phrases)
            if negative_subject:
                break
        if not blocked_by and not negative_subject:
            return _coaching_verdict(padded, coaching_phrase)

    # --- Tier 0: administrative TOSA rescue -------------------------------
    # Runs ahead of tier 1 because the kill lists contain both "tosa" and
    # "teacher", either of which would otherwise drop an administrative
    # special assignment. The below-tier and paraprofessional lists are
    # consulted first so an "Administrative Intern" still falls through.
    # The phrases and markers come from the families map — the single
    # source of truth — not a second copy.
    tosa_entry = TARGET_FAMILIES[FAMILY_TOSA_ADMIN]
    assignment_phrase = _first_match(padded, tosa_entry["phrases"])
    if assignment_phrase:
        admin_marker = _first_match(padded, tosa_entry["admin_markers"])
        below_tier = _first_match(padded, _KILL_BELOW_ADMIN_TIER)
        support_role = _first_match(padded, _KILL_PARA_SUPPORT)
        if admin_marker and not below_tier and not support_role:
            return _verdict(
                True,
                BUCKET_SCHOOL_ADMIN,
                f"administrative special assignment "
                f"('{assignment_phrase}' + '{admin_marker}')",
            )

    # --- Tier 0b: English department chair / coordinator, kept directly --
    # Department chairs are a below-tier kill, but an English / ELA /
    # humanities / literacy chair or coordinator is a target family in its
    # own right, so it is kept here instead of being killed in tier 1 and
    # rescued in target.py. Support / clerical words still win ("English
    # Department Secretary" is not a chair), and the chair veto still
    # applies ("Head Start" is not a department head).
    chair_hit = _chair_family_hit(padded)
    if chair_hit and not _first_match(padded, _KILL_PARA_SUPPORT) \
            and not _first_match(padded, _KILL_CLERICAL):
        return _verdict(
            True,
            BUCKET_CURRICULUM_INSTRUCTION,
            f"English/ELA department leader ('{chair_hit}')",
        )

    # --- Tier 1: absolute disqualifiers -----------------------------------
    # A rank present in the title protects it from most kill words. Real
    # postings carry building names and qualifiers that collide with the kill
    # vocabulary: "Assistant Principal - Carpenter Elementary" (a real school
    # in Park Ridge-Niles SD 64) was dropped as a trades role, "Assistant
    # Principal - Cook Elementary" as food service, "Interim Assistant
    # Principal (Temporary)" as a support role, and "Dean of Students/Teacher"
    # as a classroom role. Those are exactly the postings this tool exists to
    # surface, so a kill word can no longer silently beat a rank -- it
    # downgrades the verdict to `unsure:` instead, which keeps it visible.
    #
    # The one group that still beats a rank is the below-tier list, because
    # that is where the possessive and clerical phrases live on purpose
    # ("Dean's Assistant", "Assistant to the Principal", "Principal's
    # Secretary") -- there the rank belongs to somebody else.
    # Only a genuine school-administrator rank protects. A generic leadership
    # noun must NOT: "administrator" and "director" appear in plenty of jobs
    # that are somebody else's ("Network Administrator", "Director of
    # Facilities", "Director of Information Technology"), and protecting those
    # re-admitted every one of them.
    rank_present = (
        _first_match(padded, _KEEP_EXECUTIVE)
        or _first_match(padded, _STRONG_SCHOOL_ADMIN)
        or (_AP_RANK_PATTERN.search(padded) and "ap")
    )

    # Two kill groups outrank even a real rank, because there the rank belongs
    # to someone else: the below-tier possessives ("Dean's Assistant") and the
    # clerical list ("Secretary to the Principal").
    rank_beating_groups = (_KILL_BELOW_ADMIN_TIER, _KILL_CLERICAL)

    # Narrow exception for the teaching kill (and, for a director/chief, the
    # health kill below). District roles that develop
    # teachers legitimately contain the word: "Director of Teacher
    # Development", "Coordinator of New Teacher Induction". A leadership noun
    # plus an in-scope domain is enough to make those visible as `unsure:`.
    teaching_exempt = bool(
        _first_match(padded, _STRONG_LEADERSHIP_NOUNS)
        or _first_match(padded, _WEAK_LEADERSHIP_NOUNS)
    ) and bool(_first_match(padded, _IN_SCOPE_DOMAINS))

    for label, phrases in _TIER1_KILL_GROUPS:
        hit = _first_match(padded, phrases)
        if not hit:
            continue
        if phrases in rank_beating_groups:
            return _verdict(False, BUCKET_EXCLUDED, f"{label} ('{hit}')")
        if rank_present:
            return _verdict(
                True,
                BUCKET_SCHOOL_ADMIN,
                f"{UNSURE_REASON_PREFIX} administrator rank present "
                f"('{rank_present}') but also {label} ('{hit}')",
            )
        # Same exemption for the health group: 'Director of Student Services /
        # Nursing' is a district leadership role, and student services is
        # exactly this user's own discipline.
        # A director/chief over a health function ("Director, Nursing Services
        # and Health Education") is leadership, not a practitioner -- keep it
        # visible as unsure even though no in-scope domain word is present.
        health_leader = phrases is _KILL_HEALTH_PRACTITIONER and bool(
            _first_match(padded, ("executive director", "director", "directors", "chief"))
        )
        if phrases in (_KILL_TEACHING, _KILL_HEALTH_PRACTITIONER) and (teaching_exempt or health_leader):
            return _verdict(
                True,
                BUCKET_CURRICULUM_INSTRUCTION,
                f"{UNSURE_REASON_PREFIX} leadership role over an in-scope "
                f"domain, but the title contains '{hit}'",
            )
        return _verdict(False, BUCKET_EXCLUDED, f"{label} ('{hit}')")

    # --- Tier 2a: unambiguous administrator ranks -------------------------
    # Checked before the negative-subject context so that a genuine combined
    # title ("Assistant Principal/Athletic Director") survives.
    hit = _first_match(padded, _KEEP_EXECUTIVE)
    if hit:
        exec_off_domain = _first_match(padded, _OUT_OF_SCOPE_DOMAINS)
        if exec_off_domain:
            return _verdict(
                True,
                BUCKET_EXECUTIVE,
                f"{UNSURE_REASON_PREFIX} executive title ('{hit}') but over "
                f"'{exec_off_domain}', outside curriculum and instruction",
            )
        return _verdict(True, BUCKET_EXECUTIVE, f"executive leadership title ('{hit}')")

    hit = _first_match(padded, _STRONG_SCHOOL_ADMIN)
    if hit:
        return _verdict(True, BUCKET_SCHOOL_ADMIN, f"school administrator title ('{hit}')")

    # --- Tier 1b: negative subject context --------------------------------
    # No administrator rank was found above, so a senior-sounding noun over
    # one of these subjects is an activity, arts or childcare role.
    for label, phrases in _NEGATIVE_CONTEXT_GROUPS:
        hit = _first_match(padded, phrases)
        if hit:
            return _verdict(False, BUCKET_EXCLUDED, f"{label} ('{hit}')")

    # "AP - Language Academy": an AP written with a dash separator is a rank
    # unless a finance / course / test word says otherwise.
    if _ap_dash_rank(title):
        return _verdict(
            True, BUCKET_SCHOOL_ADMIN,
            "assistant principal (abbreviated, dash-separated school)",
        )

    # "AP - Middle School" carries a rank the phrase tables cannot hold,
    # because bare "ap" is unsafe to list. Honour the guarded pattern here.
    if _AP_RANK_PATTERN.search(padded):
        return _verdict(
            True, BUCKET_SCHOOL_ADMIN,
            "assistant principal (abbreviated, school level alongside)",
        )

    # --- Tier 2a2: instructional coaching --------------------------------
    # Deliberately after the negative-subject context above, so sport-named
    # coaching is already gone and only academic coaching reaches this.
    hit = _first_match(padded, _KEEP_INSTRUCTIONAL_COACH)
    if hit:
        return _coaching_verdict(padded, hit)

    # --- Tier 2b: softer administrator phrasings --------------------------
    hit = _first_match(padded, _SOFT_SCHOOL_ADMIN)
    if hit:
        return _verdict(True, BUCKET_SCHOOL_ADMIN, f"school administrator title ('{hit}')")

    # A "specialist" over an in-scope domain is the same role whether the
    # district writes "Curriculum Specialist, Literacy" or
    # "SPECIALIST, CAREER & TECHNICAL EDUCATION (CTE) CURRICULUM". The keep
    # phrase requires the two words adjacent, so the second spelling was
    # dropped as having no leadership signal at all.
    if _contains(padded, "specialist"):
        off_discipline = _out_of_discipline(padded)
        specialist_domain = _first_match(padded, _IN_SCOPE_DOMAINS)
        if off_discipline:
            return _verdict(
                False,
                BUCKET_EXCLUDED,
                f"subject outside the ELA/literacy focus ('{off_discipline}')",
            )
        if specialist_domain:
            return _verdict(
                True,
                BUCKET_CURRICULUM_INSTRUCTION,
                f"specialist over '{specialist_domain}'",
            )

    # --- Tier 3: leadership noun + domain ---------------------------------
    strong_noun = _first_match(padded, _STRONG_LEADERSHIP_NOUNS)
    weak_noun = _first_match(padded, _WEAK_LEADERSHIP_NOUNS)
    leadership_noun = strong_noun or weak_noun

    in_scope = _first_match(padded, _IN_SCOPE_DOMAINS)
    out_of_scope = _first_match(padded, _OUT_OF_SCOPE_DOMAINS)

    # The unambiguous curriculum-and-instruction phrases are leadership
    # signals in their own right — "Curriculum and Instruction" or "Teaching
    # and Learning" in a title is never a classroom posting (those were
    # already killed in tier 1).
    ci_phrase = _first_match(padded, ("curriculum and instruction", "teaching and learning"))

    if leadership_noun and in_scope:
        bucket = (
            BUCKET_CURRICULUM_INSTRUCTION
            if in_scope in _CURRICULUM_INSTRUCTION_DOMAINS
            else BUCKET_DISTRICT_ADMIN
        )
        if out_of_scope:
            # Both an in-scope and an out-of-scope domain are present
            # ("Director of Instructional Technology"). Keep it, but flag it
            # rather than pretending to be sure. ("Director of Technology and
            # Data" has no in-scope domain and is dropped below.)
            return _verdict(
                True,
                bucket,
                f"{UNSURE_REASON_PREFIX} '{leadership_noun}' over "
                f"'{in_scope}' but also '{out_of_scope}'",
            )
        return _verdict(
            True, bucket, f"'{leadership_noun}' of '{in_scope}'"
        )

    if ci_phrase and not out_of_scope:
        # e.g. "Curriculum and Instruction Specialist" — no classic leadership
        # noun, but squarely the district C&I work he asked for.
        return _verdict(
            True,
            BUCKET_CURRICULUM_INSTRUCTION,
            f"{UNSURE_REASON_PREFIX} '{ci_phrase}' without a leadership noun",
        )

    if leadership_noun and out_of_scope:
        return _verdict(
            False,
            BUCKET_EXCLUDED,
            f"leadership title in out-of-scope domain ('{out_of_scope}')",
        )

    if strong_noun:
        # A leadership rank over an out-of-discipline subject is still a
        # subject role: "Director of Mathematics" reached here and was being
        # surfaced as unsure. The user's instruction is explicit — "no math
        # district jobs needed" — so it drops, with the reason recorded in the
        # filtered-out audit.
        off_discipline = _out_of_discipline(padded)
        if off_discipline:
            return _verdict(
                False,
                BUCKET_EXCLUDED,
                f"subject outside the ELA/literacy focus ('{off_discipline}')",
            )
        # "Director of Innovation", "Administrator, Special Projects" — a real
        # leadership rank in a domain the tables don't recognize. Surfacing
        # these labeled is how an unknown-domain miss stays visible. An
        # administrative pay grade is the same signal from the district
        # itself: the role is on an admin schedule, so keep it as unsure.
        return _no_signal_drop(f"'{strong_noun}' but no recognized education domain")

    if _contains(padded, "coach"):
        # Every sport and every known non-instructional coaching phrase was
        # already dropped above, so a "coach" that reaches here is an unnamed
        # kind ("Bilingual Mongolian Multilingual Support Coach"). He asked for
        # instructional coaches, so surface it labeled instead of dropping it.
        return _verdict(
            True,
            BUCKET_CURRICULUM_INSTRUCTION,
            f"{UNSURE_REASON_PREFIX} 'coach' that names no sport or recognized role",
        )

    if weak_noun in ("coordinator", "coordinators"):
        # These were kept as `unsure:` on the reasoning that a skim line is
        # cheaper than a missed posting. In practice the bucket filled with
        # programme and operations roles — Options Program Coordinator,
        # Testing Coordinator, Director - Planning — so the user asked for them
        # gone. Dropping is safe because every rejection still appears in the
        # report's filtered-out audit with this reason, so a genuinely novel
        # C&I title stays findable rather than invisible. An administrative
        # pay grade re-admits it: the district itself grades the role as
        # admin, which the title alone does not say.
        return _no_signal_drop(f"'{weak_noun}' but no recognized education domain")

    if weak_noun:
        return _no_signal_drop(f"'{weak_noun}' without an in-scope domain")

    return _no_signal_drop("no administrator or leadership signal")


def is_unsure(verdict: dict) -> bool:
    """True if a kept verdict is a borderline / labeled-as-unsure match.

    Tolerates anything dict-like; a malformed verdict is treated as "not
    unsure" rather than raising inside the renderer.
    """
    try:
        if not verdict or not verdict.get("keep"):
            return False
        return str(verdict.get("reason", "")).startswith(UNSURE_REASON_PREFIX)
    except Exception:
        return False

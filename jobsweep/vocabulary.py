"""Vocabulary tables for the administrator / C&I job-title filter.

This module is **data only** — word lists, phrase tables and the one compiled
pattern that needs a guard. The matching logic that consumes them lives in
``jobsweep/filters.py``, which stays small enough to read in one sitting.

They were split apart because the tables are long by nature (a few hundred
lines of real-world job-title vocabulary) and they were burying the roughly
250 lines of tiering logic that actually decides anything. Editing scope is
almost always editing this file; changing *how* a decision is made is almost
always the other one.

Every list here was derived from titles observed on real district job boards,
not invented. When adding to one, prefer the exact phrase a district used.
"""
from __future__ import annotations

import re

# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------

# Token-level abbreviation expansions, applied after the string is reduced to
# lowercase words. Only unambiguous ones: "asst principal" must match the
# "assistant principal" patterns, but "ap" is too overloaded to expand.
_ABBREVIATIONS = {
    "asst": "assistant",
    "assist": "assistant",
    "assoc": "associate",
    "supt": "superintendent",
    "supterintendent": "superintendent",  # observed misspelling on job boards
    "dir": "director",
    "coord": "coordinator",
    "coor": "coordinator",
    "exec": "executive",
    "elem": "elementary",
    "sec": "secondary",
    "admin": "administrator",
    "prog": "program",
    "dept": "department",
    "sped": "special education",
    "hs": "high school",
    "ms": "middle school",
    "jhs": "junior high school",
    "k12": "k 12",
}

# Multi-word phrase rewrites, applied to the normalized string so that the
# pattern tables below only ever need one spelling of a concept.
_PHRASE_REWRITES = (
    ("c and i", "curriculum and instruction"),
    ("curr and inst", "curriculum and instruction"),
    ("t and l", "teaching and learning"),
    ("pre k", "prek"),
    ("pk", "prek"),
    ("multi tiered", "mtss"),
    ("multi tiered system of supports", "mtss"),
    ("response to intervention", "rti"),
    ("social emotional learning", "sel"),
    ("english language learner", "el"),
    ("english language learners", "el"),
    ("english learner", "el"),
    ("english learners", "el"),
    ("ell", "el"),
    ("career and technical education", "cte"),
    ("title 1", "title i"),
)

# ---------------------------------------------------------------------------
# Tier 1 — absolute disqualifiers
# ---------------------------------------------------------------------------
# Checked before anything else (after the two coaching/TOSA rescues in
# filters.py). These words are NOT guaranteed absent from legitimate
# administrator titles -- "Assistant Principal - Cook Elementary" and
# "Dean of Students/Teacher" both contain one -- so filters.py lets a real rank
# downgrade most groups to `unsure:` instead of dropping. Only the below-tier
# and clerical groups beat a rank. Grouped by reason so the log line explains
# itself.

_KILL_TEACHING = (
    "teacher", "teachers", "teacher i", "teacher ii",
    "teaching assistant", "teaching aide", "teaching fellow",
    "co teacher", "coteacher", "student teacher", "guest teacher",
    "substitute", "substitutes", "substituting", "sub teacher",
    "long term sub", "short term sub", "day to day sub",
    "instructor", "instructors", "adjunct", "lecturer", "faculty",
    "classroom aide", "classroom assistant", "classroom support",
    "instructional assistant", "instructional aide",
    "instructional support staff", "instructional paraprofessional",
)

# Coaching that is NOT instructional leadership. Instructional coaches were
# originally excluded here ("past that level"), but the user reversed that and
# asked for them. The word "coach" could not simply be deleted from the kill
# list, because it is also what keeps athletic coaching out — so the two kinds
# are now separated. Sport-named coaching ("Wrestling Coach", "Girls Soccer
# Head Coach") is caught by _NEGATIVE_ATHLETICS; this list catches the
# generic and non-academic cases that name no sport.
_KILL_NON_INSTRUCTIONAL_COACHING = (
    "head coach", "assistant coach", "associate coach", "coaching staff",
    "athletic coach", "sports coach", "strength coach", "conditioning coach",
    "general coach", "coach application", "out of district coach",
    "debate coach", "job coach", "life coach", "career coach", "transition coach",
    "success coach", "wellness coach", "health coach", "parent coach",
    "demonstration classroom",
)

_KILL_PARA_SUPPORT = (
    "para", "paras", "paraprofessional", "paraprofessionals",
    "paraeducator", "paraeducators", "para educator", "para professional",
    "aide", "aides", "assistant ii", "assistant i",
    "tutor", "tutors", "tutoring", "proctor", "monitor", "monitors",
    "supervisor aide", "hall monitor", "lunchroom", "playground",
    "recess", "weight room", "event supervisor", "study hall",
    "crossing guard", "student worker", "intern", "interns", "internship",
    "volunteer", "volunteers", "seasonal", "on call",
    "camp", "camps", "camp counselor", "babysitter", "childcare worker",
)

_KILL_ATHLETIC_PRACTITIONER = (
    # Athletics *practitioner* titles, which no administrative title can
    # redeem. The athletics *subject* words live in _NEGATIVE_CONTEXT below,
    # because "Assistant Principal/Athletic Director" is a real AP job.
    "trainer", "trainers", "equipment manager", "scorekeeper", "umpire",
    "referee", "official", "officials",
)

_KILL_BELOW_ADMIN_TIER = (
    # Real school leadership, but below assistant principal — the tier the
    # user explicitly said he is past. A department chair usually still
    # teaches a full load.
    "department chair", "department chairperson", "department head",
    "grade level chair", "grade level lead", "team chair", "team lead",
    "team leader", "teacher in charge", "lead teacher", "head teacher",
    "master teacher", "teacher specialist",
    # Support staff whose titles contain an administrator's rank because they
    # work FOR that administrator. "Middle School Dean's Assistant" is a real
    # posting (observed on Wheeling CCSD 21's board, where the position type
    # sits on a "Student Supervisor" role) and the bare word "dean" would
    # otherwise rescue it as school administration. These are checked in
    # tier 1, ahead of the strong-rank rescue, so the possessive wins.
    # normalize_title() turns an apostrophe into a space, so "Dean's
    # Assistant" arrives as "dean s assistant". Every possessive form needs
    # its spaced variant listed or the phrase silently never matches.
    "dean's assistant", "deans assistant", "dean s assistant",
    "dean's secretary", "deans secretary", "dean s secretary",
    "assistant to the principal", "assistant to the dean",
    "principal's assistant", "principals assistant", "principal s assistant",
    "principal's secretary", "principals secretary", "principal s secretary",
    "administrative assistant", "administrative secretary",
    # The token-level "admin" -> "administrator" expansion means an
    # "Admin Assistant" posting arrives here spelled this way.
    "administrator assistant", "administrator secretary",
    "admin assistant", "administrative aide", "administrative clerk",
    "student supervisor", "building supervisor", "campus supervisor",
)

_KILL_CLERICAL = (
    "secretary", "secretaries", "clerk", "clerks", "clerical",
    "receptionist", "bookkeeper", "administrative assistant",
    "office assistant", "office manager", "office support",
    "executive assistant", "data entry", "typist", "switchboard",
    "attendance clerk", "registrar", "records technician",
    "payroll", "accounts payable", "accounts receivable", "accountant",
    "accounting", "cashier", "courier", "mail room", "mailroom",
)

_KILL_FACILITIES = (
    "custodian", "custodians", "custodial", "janitor", "janitorial",
    "maintenance", "groundskeeper", "grounds", "landscaper",
    "plumber", "electrician", "hvac", "mechanic", "carpenter", "painter",
    "locksmith", "roofer", "roofing", "welder", "warehouse", "laundry",
    "engineer", "engineering", "boiler", "facility", "facilities",
    "construction", "trades", "housekeeping", "moving crew",
)

_KILL_FOOD = (
    "nutrition", "food service", "food services", "food and nutrition",
    "cook", "cooks", "chef", "cafeteria", "kitchen", "dishwasher",
    "catering", "caterer", "barista", "server", "lunch", "snack",
)

_KILL_TRANSPORT = (
    "bus driver", "driver", "drivers", "transportation", "fleet",
    "dispatcher", "bus attendant", "van driver", "cdl",
)

_KILL_IT = (
    "information technology", "systems administrator", "sysadmin",
    "network administrator", "network engineer", "help desk", "helpdesk",
    "database administrator", "software", "developer", "programmer",
    "cybersecurity", "technician", "technicians", "computer repair",
    "web master", "webmaster", "audio visual", "av support",
    "desktop support", "field technology", "device support",
)

_KILL_HEALTH_PRACTITIONER = (
    # Practitioner roles, not administrator roles. Note the careful word
    # choices: "counselor" is killed but "counseling" is not, so
    # "Director of School Counseling" survives to the keep tiers.
    "nurse", "nurses", "nursing", "health assistant", "health aide",
    "counselor", "counselors", "psychologist", "psychologists",
    "social worker", "social workers", "therapist", "therapists",
    "pathologist", "audiologist", "interventionist", "interventionists",
    "behavior technician", "registered behavior", "rbt",
    "occupational therapy assistant", "physical therapy assistant",
    "medical assistant", "phlebotomist", "dental",
)

_KILL_SECURITY = (
    "security", "watchman", "resource officer", "campus safety officer",
    "guard", "guards", "patrol", "dispatch",
)

_KILL_MISC = (
    "print shop", "printing", "bookstore", "concessions", "ticket taker",
    "game duty", "gate worker", "translator", "interpreter",
    "photographer", "videographer", "bus monitor", "parent liaison",
    "family liaison", "community liaison", "home visitor",
)

# (reason label, phrases) in evaluation order. The label lands in the
# verdict's `reason` so a surprising exclusion is debuggable from the log.
_TIER1_KILL_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("classroom teaching role", _KILL_TEACHING),
    ("non-instructional coaching role", _KILL_NON_INSTRUCTIONAL_COACHING),
    ("paraprofessional / support role", _KILL_PARA_SUPPORT),
    ("athletics practitioner role", _KILL_ATHLETIC_PRACTITIONER),
    ("below assistant-principal tier", _KILL_BELOW_ADMIN_TIER),
    ("clerical / business office role", _KILL_CLERICAL),
    ("facilities / trades role", _KILL_FACILITIES),
    ("food service role", _KILL_FOOD),
    ("transportation role", _KILL_TRANSPORT),
    ("IT role", _KILL_IT),
    ("health / therapy practitioner role", _KILL_HEALTH_PRACTITIONER),
    ("security role", _KILL_SECURITY),
    ("non-instructional support role", _KILL_MISC),
)


# ---------------------------------------------------------------------------
# Tier 1b — negative subject context
# ---------------------------------------------------------------------------
# Words that describe what a role is *about* rather than what rank it holds.
# A senior-sounding noun over one of these subjects is not an administrator
# job: "Director of Orchestras", "Drama Season Production Assistant Director",
# "Before and After School Assistant Director", "Early Childhood Onsite
# Director".
#
# This layer runs *after* the genuine administrator titles in
# _KEEP_EXECUTIVE / _STRONG_SCHOOL_ADMIN and *before* every generic
# leadership noun. That ordering is load-bearing:
#
#   "Assistant Principal/Athletic Director"  -> KEPT   (real AP, combined title)
#   "Athletic Director"                      -> dropped (no admin rank present)
#
# so a naive "contains athletic -> exclude" rule would be wrong.

_NEGATIVE_ATHLETICS = (
    "athletic", "athletics", "sport", "sports", "intramural", "intramurals",
    "football", "basketball", "baseball", "softball", "volleyball",
    "soccer", "wrestling", "lacrosse", "tennis", "golf", "hockey",
    "cross country", "track and field", "gymnastics", "rugby", "crew",
    "cheer", "cheerleading", "pom", "poms", "dance team", "drill team",
    "swim", "swimming", "aquatics", "diving", "strength and conditioning",
    # Sports seen on real boards that previously reached the end of the tiering
    # only because nothing named them: "Assistant Badminton Coach", "Boys Asst
    # Bowling Coach", "Boys Dive Coach", "Assistant Water Polo Coach", "Head
    # Girls Rowing Coach", "Assistant Track Coach", "Track - Head Boys".
    "badminton", "bowling", "dive", "water polo", "rowing", "track coach",
    "track assistant", "track head", "c team",   # "GIRLS BAKSETBALL, (C-TEAM) COACH"
)

_NEGATIVE_PERFORMING_ARTS = (
    "drama", "theatre", "theater", "thespian",
    "orchestra", "orchestras", "band", "bands", "marching band",
    "choir", "choirs", "chorus", "choral", "show choir",
    "musical", "play production", "color guard", "colour guard",
    "forensics", "speech team", "debate team", "mock trial",
    # "Vocal Music Ensemble Director", "Assistant Modern Dance Director".
    "ensemble", "dance", "jazz", "vocal music",
)

_NEGATIVE_CHILDCARE = (
    # Before/after-school care and early-childhood childcare site roles. The
    # user wants school and district administration, not childcare
    # supervision. Note "early childhood" alone is NOT here — a district
    # "Director of Early Childhood Education" is in scope; it is the site-level
    # childcare vocabulary that is not.
    "before and after school", "before after school", "before school",
    "after school", "afterschool", "extended day", "extended care",
    "out of school time", "latchkey", "childcare", "child care",
    "daycare", "day care", "school age care", "kids club", "kids care",
    # Douglas County's BASE = Before and After School Enrichment ("BASE Teacher
    # Leader - PM Weekdays", "Program Leader - BASE").
    "base",
    "site supervisor", "site leader", "site coordinator", "onsite coordinator",
)

_NEGATIVE_CLUBS = (
    "club", "clubs", "camp", "camps", "recreation", "enrichment program",
)

_NEGATIVE_CONTEXT_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("athletics subject, no administrator rank", _NEGATIVE_ATHLETICS),
    ("performing-arts / ensemble role", _NEGATIVE_PERFORMING_ARTS),
    ("before/after-school or childcare site role", _NEGATIVE_CHILDCARE),
    ("club / camp / recreation role", _NEGATIVE_CLUBS),
)


# ---------------------------------------------------------------------------
# Tier 2 — confident keeps
# ---------------------------------------------------------------------------

# Instructional coaching, now in scope by explicit instruction ("fuck it, add
# instructional coaches too"). Buckets as curriculum & instruction, because
# that is the work. filters.py consults this list twice: once as a rescue ahead
# of the tier-1 kills (so "Mentor Teacher" survives its 'teacher'), and once
# after the negative-subject context. In both places a sport or support-staff
# word wins: "Wrestling Coach" never gets through.
_KEEP_INSTRUCTIONAL_COACH = (
    "instructional coach", "academic coach", "teacher coach",
    "literacy coach", "reading coach", "writing coach", "ela coach",
    "math coach", "mathematics coach", "content coach", "curriculum coach",
    "data coach", "assessment coach", "mtss coach", "behavior coach",
    "inclusion coach", "equity coach", "technology coach", "digital coach",
    "instructional guide", "learning coach", "instructional specialist",
    "instructional facilitator", "curriculum facilitator",
    "curriculum specialist",
    "teacher leader", "lead coach", "coach mentor",
    "instructional mentor", "mentor teacher", "new teacher mentor",
    "induction coach", "peer observer", "peer coach",
    "tosa", "teacher on special assignment",
)

# A Teacher on Special Assignment is normally out of scope — the user said he
# is past coach/TOSA level. But an *administrative* TOSA is the recognized
# stepping stone into an AP seat, and he asked for "dean, TOSA Admin all
# that" by name. So a TOSA posting is rescued when it carries an
# administrative marker, and only then.
#
# "TOSA - Instructional Coach" has no marker and stays excluded.
# "TOSA - Administrative Intern" is caught by the below-tier/para lists first,
# because an internship sits under the rank he already holds.
_ADMIN_ASSIGNMENT_PHRASES = (
    "tosa", "teacher on special assignment", "on special assignment",
)
_ADMIN_ASSIGNMENT_MARKERS = (
    "administration", "administrative", "administrator", "admin",
    "principal", "dean", "leadership",
)

_KEEP_EXECUTIVE = (
    "superintendent",          # covers assistant / associate / deputy / area
    "chief academic officer",
    "chief academic",
    "chief academics officer",
    "chief of academics",
    "chief of schools",
    "chief schools officer",
    "chief school officer",
    "chief learning officer",
    "chief education officer",
    "chief educational officer",
    "chief of student services",
    "chief student services officer",
    "chief of staff",
    "head of schools",
    "cabinet",
)

# Unambiguous administrator ranks. These beat the negative-subject context in
# tier 1b, which is what keeps "Assistant Principal/Athletic Director".
# "AP" means Assistant Principal only when a school level sits beside it.
# On its own it is Advanced Placement far more often than a rank.
_AP_RANK_PATTERN = re.compile(
    r"\bap\b[\s\-/,]*(elementary|middle|high|intermediate|junior|primary|"
    r"ms|hs|jh|k\s*8|school)\b|\b(elementary|middle|high|intermediate|junior|"
    r"primary|ms|hs|jh)\b[\s\-/,]*\bap\b"
)

_STRONG_SCHOOL_ADMIN = (
    "principal",               # covers assistant / associate / vice / interim
    # Abbreviated forms seen on real boards. Bare "ap" is deliberately NOT
    # here -- in a school it usually means Advanced Placement ("AP Biology
    # Teacher"), so it is handled by a guarded rule that requires a school
    # level next to it (see _AP_RANK_PATTERN).
    "asst prin", "assist prin", "assistant prin", "associate prin",
    "assoc prin", "asstprincipal", "vice prin", "interim prin",
    "dean",                    # dean of students / instruction / culture
    "deans",
    "head of school",
    "head of upper school",
    "head of middle school",
    "head of lower school",
    "upper school head",
    "middle school head",
    "lower school head",
    "assistant head of school",
    "associate head of school",
    "campus administrator",
    "building administrator",
    "student support administrator",   # his current title
    "instructional support administrator",
    "administrator of student services",
    "administrator on special assignment",
)

# Real but softer administrator phrasings. "School Leader" is charter-speak for
# principal — but "Before and After School Leader" is childcare supervision, so
# these are checked *after* the negative-subject context, not before it.
_SOFT_SCHOOL_ADMIN = (
    "school administrator",
    "site administrator",
    "school leader",
    "school leadership",
    "building leader",
    "division head",
    "campus director",
)

# Domain words that make a leadership title instructional or student-facing.
# A leadership noun plus one of these is a confident keep.
_IN_SCOPE_DOMAINS = (
    "curriculum", "instruction", "instructional", "teaching and learning",
    "academic", "academics", "academic services", "academic affairs",
    "educational services", "education services", "learning services",
    "learning and teaching", "whole child",
    "student services", "student support", "student affairs",
    "student achievement", "student success", "student wellness",
    "student discipline", "student conduct", "student engagement",
    "special education", "special services", "exceptional student",
    "exceptional children", "mtss", "rti", "intervention", "interventions",
    # Equity work is explicitly in scope. The acronym and the newer
    # vocabulary ("belonging", "culturally responsive") are listed because
    # districts name these roles inconsistently and "DEI Coordinator" was
    # being dropped for having no recognized domain.
    "equity", "inclusion", "inclusive", "inclusive practices",
    "diversity", "dei", "deib", "jedi", "belonging",
    "culturally responsive", "culturally relevant", "culturally sustaining",
    "access and opportunity", "educational equity", "racial equity",
    "assessment", "assessments", "accountability", "testing",
    "data and assessment", "research and evaluation", "evaluation",
    "federal programs", "title i", "categorical programs",
    "early childhood", "prek", "preschool", "early learning",
    "elementary education", "secondary education",
    "multilingual", "bilingual", "dual language", "el", "esl", "tesol",
    # CLDE is Colorado's term for Culturally and Linguistically Diverse
    # Education — the state's name for EL/multilingual work. Cherry Creek,
    # Aurora and Adams 14 all use it in posting titles, and without it
    # "ADM - Specialist CLDE Support" read as having no domain at all.
    "clde", "culturally and linguistically diverse",
    "language acquisition", "newcomer",
    "gifted", "talented", "advanced academics", "cte",
    "counseling", "counseling services", "guidance",
    "sel", "social emotional", "behavior supports", "positive behavior",
    "restorative", "attendance and engagement", "family engagement",
    "professional learning", "professional development",
    "staff development", "leadership development", "principal supervisor",
    "teacher development", "induction", "new teacher support",
    # Academic subjects — ELA and literacy only, by instruction. A
    # district-level "Coordinator of English Language Arts" was being
    # silently dropped because the leadership noun had no recognized domain
    # to pair with. Bare subject words are safe here: a classroom "English
    # Teacher" is already killed in tier 1, before any domain is consulted.
    # Math, science, social studies, world languages and the arts are
    # deliberately absent — he does not want subject-leadership roles
    # outside his own discipline.
    "literacy", "biliteracy",
    "english language arts", "language arts", "ela", "english",
    "reading", "writing", "composition",
    "library services",
    "schools", "school improvement", "turnaround", "innovation and improvement",
    "section 504", "504", "mckinney vento", "homeless education",
    "alternative education", "alternative programs", "online learning",
    "blended learning", "summer learning", "extended learning",
)

# Which in-scope domains make a role curriculum-and-instruction rather than
# general district leadership. Academic subjects belong here: a "Coordinator
# of English Language Arts" is doing C&I work, not running an office.
_CURRICULUM_INSTRUCTION_DOMAINS = (
    "curriculum", "instruction", "instructional", "teaching and learning",
    "academic", "academics", "academic services", "academic affairs",
    "learning and teaching", "educational services", "education services",
    "learning services", "professional learning", "professional development",
    "elementary education", "secondary education",
    # Academic subjects — deliberately ELA and literacy only. Other subjects
    # (math, science, social studies, world languages, the arts) are left out
    # per the user: he does not want to be shown subject-leadership roles
    # outside his own discipline.
    "literacy", "biliteracy",
    "english language arts", "language arts", "ela", "english",
    "reading", "writing", "composition",
    "gifted", "talented", "advanced academics", "cte",
    "dual language", "multilingual", "bilingual", "language acquisition",
)

# Domain words that mark a leadership title as somebody else's job.
# Checked together with the in-scope list: a leadership noun plus an in-scope
# domain plus one of these is kept as `unsure:` ("Director of Instructional
# Technology"), but a leadership noun over one of these alone is DROPPED
# ("Director of Student Information Systems", "Director of Technology and
# Data", "Chief Technology Officer").
_OUT_OF_SCOPE_DOMAINS = (
    "technology", "information", "information systems", "data systems",
    "finance", "financial", "fiscal", "budget", "treasury",
    "purchasing", "procurement", "contracts", "risk management",
    "insurance", "benefits", "compensation", "human resources",
    "human capital", "personnel", "talent acquisition", "recruitment",
    "staffing", "labor relations", "employee relations",
    "operations", "operational", "logistics", "supply",
    "communications", "communication", "customer", "marketing", "public relations", "media relations",
    "business development", "resource development", "fund development",
    "economic development", "community development", "fundraising", "advancement", "philanthropy",
    "alumni", "alumni relations",
    "grants", "grant", "partnerships", "government relations",
    "legal", "general counsel", "compliance and audit", "audit",
    "enrollment", "admissions", "registration", "transportation planning",
    "capital projects", "planning and construction", "real estate",
    "emergency management", "environmental", "sustainability",
    "business services", "business operations", "auxiliary services",
    "print services", "nutrition services", "wellness center",
)

# Leadership nouns strong enough to carry an unknown domain into the
# "Possible / unsure" section on their own.
_STRONG_LEADERSHIP_NOUNS = (
    "executive director",
    "director",
    "directors",
    "administrator",
    "supervisor",
    "officer",
    "chief",
)

# Leadership nouns that need an in-scope domain to count. "Coordinator" is the
# most overloaded title in K-12 — a bare "Coordinator" is as likely to be
# clerical as instructional, so it never reaches the unsure section alone.
#
# Deliberately *not* here: "specialist", "lead" and "chair". Those are
# practitioner and teacher-leader ranks below the tier the user is hunting —
# "Bilingual Specialist for Dually Identified Students" and "Literacy Lead"
# are teaching jobs, not administration, and treating them as leadership nouns
# was promoting them into district leadership.
_WEAK_LEADERSHIP_NOUNS = (
    "coordinator",
    "coordinators",
    "manager",
    "head",
    # "Instructional Partner - English Language Arts" is in scope by explicit
    # instruction. It reads coach-adjacent, but districts use "partner" for
    # genuine district C&I roles, so it pairs with an in-scope domain the same
    # way "coordinator" does. Note "instructional guide" and "learning coach"
    # are in fact keep-tier coaching phrases (_KEEP_INSTRUCTIONAL_COACH), not
    # kills -- the original wording here claimed otherwise.
    "instructional partner",
    "teaching partner",
    "learning partner",
    "curriculum partner",
)

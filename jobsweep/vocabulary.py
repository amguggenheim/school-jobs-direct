"""Vocabulary tables for the administrator / C&I job-title filter.

This module is **data only** — word lists, phrase tables and the one compiled
pattern that needs a guard. The matching logic that consumes them lives in
``jobsweep/filters.py``, the tier machine (803 lines of ordered tiers; tier
order is the logic).

They were split apart because the tables are long by nature (a few hundred
lines of real-world job-title vocabulary) and they were burying the tiering
logic that actually decides anything. Editing scope is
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
    # Abbreviations and misspellings seen on real boards (Fable review 2026-12-06).
    "eng": "english", "engl": "english", "englsh": "english", "engish": "english",
    "englis": "english", "enlgish": "english",
    "rdg": "reading",
    "instr": "instructional", "instruc": "instructional", "inst": "instructional",
    "lit": "literacy",
    "isl": "instructional support leader",
    "hd": "head",
    "chairman": "chairperson", "chairwoman": "chairperson", "chairmen": "chairperson",
    "assitant": "assistant", "assistent": "assistant", "asistant": "assistant",
    "assitent": "assistant", "assisstant": "assistant",
    "ells": "el", "els": "el",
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
    ("ass t", "assistant"),                      # "Ass't Principal"
    ("assistantprincipal", "assistant principal"),
    ("eng la", "english language arts"),         # "Eng/LA Dept Chair"
    ("r la", "reading language arts"),           # "R/LA Coach"
)

# "VP" is a vice principal in a school posting but a vice president of
# finance/HR/etc. at a central office; the following words decide.
_VP_NOT_PRINCIPAL_WORDS = (
    "finance", "financial", "business", "hr", "human", "operations", "technology",
    "it", "communications", "marketing", "development", "advancement",
    "admissions", "enrollment", "facilities", "legal", "sales", "engineering",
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
    # Only ATHLETIC trainers: "Literacy Trainer" is a professional-learning role.
    "athletic trainer", "athletic trainers", "sports trainer", "head trainer",
    "assistant trainer", "equipment manager", "scorekeeper", "umpire",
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
    "onsite director", "on site director", "site director",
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
    # CPS network-level instructional leaders ("Instructional Support Leader,
    # Network 4"). No rank noun, so without this they die as "no leadership
    # signal" -- a real miss the CPS harvest exposed.
    "instructional support leader",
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
    # Charter / independent-school names for principal and AP.
    "school director",
    "upper school director",
    "middle school director",
    "associate head",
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
    "assessment", "assessments", "accountability",
    "data and assessment", "research and evaluation", "evaluation",
    "federal programs", "title i", "categorical programs",
    "early childhood", "prek", "preschool", "early learning",
    "elementary education", "secondary education",
    "multilingual", "bilingual", "dual language", "el", "esl", "tesol",
    "eld", "eb", "emergent bilingual", "emergent bilinguals", "mll", "mlls", "ml",
    "esol", "enl", "lep", "tbe", "tpi", "multilingual learners",
    "multilingual learner",
    # School culture / climate work (user: shown as Other, never dropped).
    "culture and climate", "climate and culture", "school culture",
    "student culture", "school climate", "culture", "climate",
    "humanities", "elar", "rla", "read act",
    # CLDE is Colorado's term for Culturally and Linguistically Diverse
    # Education — the state's name for EL/multilingual work. Cherry Creek,
    # Aurora and Adams 14 all use it in posting titles, and without it
    # "ADM - Specialist CLDE Support" read as having no domain at all.
    "clde", "culturally and linguistically diverse",
    "cultural engagement", "language and cultural", "cultural competency",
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
    "blended learning",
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
    "humanities", "elar", "rla", "read act",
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
    "extended learning", "summer learning", "student activities",
    "planning and construction", "fleet", "construction",
    "grants", "grant", "partnerships", "government relations",
    "legal", "general counsel", "compliance and audit", "audit",
    "enrollment", "admissions", "registration", "transportation planning",
    "capital projects", "planning and construction", "real estate",
    "emergency management", "environmental", "sustainability",
    "business services", "business operations", "auxiliary services",
    "print services", "nutrition services", "wellness center",
)

# Academic subjects outside the user's own discipline. A coaching or
# specialist posting in one of these is real work, but it is not HIS work
# — he asked for ELA and literacy and said plainly of the rest, "we don't
# need math and below". The README says the same. The filter drops these
# outright ("no math district jobs needed"); a title naming BOTH an
# in-discipline and an out-of-discipline subject ("Math and Literacy
# Coach") is treated as in-discipline — see _out_of_discipline.
#
# Why this is a separate list from _OUT_OF_SCOPE_DOMAINS above and
# _TARGET_OFF_FOCUS_SUBJECTS below, rather than one merged list: the
# three lists encode three different decisions, and merging them changes
# who is shown as a target. Measured 2026-12-07 with a 47-title probe:
# a merged list drops the coaches the target layer is supposed to veto
# to Other ("Special Education Instructional Coach", "CTE Instructional
# Coach", "Technology Coach" — the suite pins the first as kept), and
# _non_instructional_domain starts vetoing literacy titles that also
# name a subject ("Director of Literacy and Mathematics" and "Literacy
# Coordinator - Math" fall out of Target). So the lists stay three, all
# owned here, each consulted only where its decision applies.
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

# Leadership nouns strong enough to carry an unknown domain into the
# "Possible / unsure" section on their own.
_STRONG_LEADERSHIP_NOUNS = (
    "executive director",
    "vice president",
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


# ---------------------------------------------------------------------------
# Target profile (default; --profile broad turns it off)
# ---------------------------------------------------------------------------
# Every family below is a SET OF SYNONYMS matched against the normalized title
# (normalize_title: lowercase, punctuation -> spaces, "dept" -> "department",
# "asst" -> "assistant", "ell"/"english learner" -> "el", "&" -> "and",
# apostrophes become spaces so "Dean's" is "dean s"), then _TARGET_TOKEN_FIXES.
# Matching is whole-word and order-independent, because districts reorder
# titles ("Chair, English Dept" / "English Department Chairperson").
# See jobsweep/target.py for how the families combine.


# Extra token/phrase repairs applied after normalize_title, target layer only.
_TARGET_TOKEN_FIXES = (
    ("prin", "principal"),
    ("lang", "language"),
    ("multi lingual", "multilingual"),
    ("co chair", "chair"),
    ("co chairs", "chair"),
    ("chairpersons", "chairperson"),
    ("chairs", "chair"),
    ("communications arts", "communication arts"),
    ("english language art", "english language arts"),
    ("asst", "assistant"),
)

# Rank: assistant / associate / vice principal. "ap" is handled separately
# (it is also Advanced Placement and Accounts Payable).
_TARGET_AP_PHRASES = (
    "assistant principal", "associate principal", "vice principal",
    "assistant head of school", "associate head of school",
    "assistant school director", "assistant middle school director",
    "assistant upper school director", "assistant lower school director",
)
# Words that make a bare "AP" something other than Assistant Principal when
# they appear ANYWHERE in the title.
_AP_COURSE_WORDS = (
    "teacher", "exam", "course", "class", "capstone", "seminar", "coordinator",
    "ar", "specialist", "finance", "financial", "payable", "accounts", "invoice",
    "payroll", "reader", "test", "tests", "testing", "proctor", "clerk", "analyst",
    "accountant", "manager",
)
# Subject words that make "AP" a course only when they come DIRECTLY after it
# ("AP English"), so "AP - Language Academy" is still an assistant principal.
_AP_SUBJECT_WORDS = (
    "calculus", "biology", "chemistry", "physics", "english", "literature",
    "psychology", "statistics", "history", "government", "economics", "language",
    "spanish", "french", "art", "music", "computer", "environmental", "world",
    "human", "us", "european", "macroeconomics", "microeconomics", "research",
)

# A dean, but never the dean's support staff or a person named Dean.
_TARGET_DEAN_WORDS = ("dean",)
_TARGET_DEAN_NOT = (
    "dean s assistant", "deans assistant", "dean assistant", "dean s aide",
    "dean s secretary", "dean secretary", "dean s clerk", "dean s clerical",
    "dean s office assistant", "dean s intern", "dean s admin assistant",
    "dean s list",
)
# A "dean" token counts as a rank when at the start, followed by of/for/comma
# words, or preceded by one of these modifiers. "Coordinator - Dean Morgan
# Middle School" is a person's name inside a school name.
_DEAN_PRECEDING_MODIFIERS = (
    "assistant", "associate", "interim", "acting", "lead", "junior", "senior",
    "vice", "temporary", "anticipated", "school", "high", "middle", "upper",
    "lower", "academic", "executive", "head", "of", "and", "or", "the", "a",
    "student", "students", "culture", "instructional", "grade",
)
_DEAN_FOLLOWING_WORDS = ("of", "for", "and", "or", "in", "at", "over")

# Coaching / instructional-leader family (the user put these IN). A title with
# "coach" and any of the modifiers below is a coach regardless of word order
# ("Coach, Instructional"; "Lit. Coach"; "R/LA Coach").
_TARGET_COACH_MODIFIERS = (
    "instructional", "literacy", "reading", "ela", "english",
    "english language arts", "language arts", "reading language arts",
    "content", "academic", "teacher", "curriculum", "learning", "lead",
    "writing", "humanities", "equity", "el", "bilingual", "multilingual",
    "esl", "eld", "mll", "elar", "rla", "mentor",
)
_TARGET_COACH_PHRASES = (
    "instructional specialist", "instructional support leader",
    "instructional facilitator", "instructional lead", "instructional leader",
    "instructional mentor", "peer coach",
)

# Literacy-related, any level, any role that survived classify_role.
_TARGET_LITERACY_WORDS = (
    "literacy", "biliteracy", "reading", "phonics", "dyslexia", "literate",
    "writing", "balanced literacy", "read act",
)
# "Writing" and "reading" mean something else in these phrases.
_TARGET_FAMILY_VETO_PHRASES = (
    "grant writing", "technical writing", "report writing", "proposal writing",
    "content writing", "copy writing", "copywriting", "speech writing",
    "reading room", "head start",
)
# Classroom literacy teachers: user decision, shown as Other.
_CLASSROOM_LITERACY_WORDS = (
    "literacy", "reading", "phonics", "dyslexia", "reading recovery",
)

# English-language-arts subject words (for chair/lead/coordinator family).
_TARGET_ENGLISH_WORDS = (
    "english", "ela", "english language arts", "language arts", "humanities",
    "communication arts", "reading", "literacy", "writing", "literature",
    "rhetoric", "composition", "journalism", "elar", "rla",
    "reading language arts",
)

# English-learner family. "ell" and "english learners" are absent on purpose:
# normalize_title collapses them to the token "el" before matching
# ("ELL Program Manager" -> "el program manager"), so they are already
# covered. "english language development" has no such collapse and must be
# listed.
_TARGET_LEARNER_WORDS = (
    "el", "esl", "eld", "eb", "emergent bilingual", "emergent bilinguals",
    "bilingual", "bilingual education", "multilingual", "dual language",
    "newcomer", "newcomers", "language acquisition", "cld",
    "culturally and linguistically diverse", "english learner",
    "english language development",
    "clde", "language and cultural",
    "mll", "mlls", "ml", "esol", "enl", "lep", "tbe", "tpi", "tesol",
    "multilingual learners", "multilingual learner",
)
# Bare "bilingual" is a topic only beside one of these words.
_BILINGUAL_COMPANIONS = (
    "education", "program", "programs", "services", "service", "instruction",
    "instructional", "coach", "department", "learner", "learners", "students",
    "student", "teaching", "curriculum",
    # 2026-12-07: "Bilingual Coordinator" missed on this one word while
    # "Coordinator, Bilingual Education" and "EL Coordinator" both hit.
    "coordinator", "director", "manager", "supervisor", "specialist",
)
# "Bilingual Preferred" / "Spanish Bilingual Required" is a hiring requirement,
# not a topic. Stripped from a COPY of the title before family detection.
_BILINGUAL_REQUIREMENT_RE = r"\b(?:\w+\s+)?bilingual\s+(?:\w+\s+)?(?:preferred|required|req|pref|desired|a plus)\b"

# Equity family. "inclusion" counts only beside an equity word (it is also
# special-education inclusion).
_TARGET_EQUITY_WORDS = (
    "equity", "equitable", "dei", "deib", "diversity", "belonging",
    "culturally responsive", "access and opportunity", "social justice",
    "anti racism", "antiracism", "anti racist",
)
_TARGET_INCLUSION_COMPANIONS = ("equity", "diversity", "belonging", "dei", "culturally", "justice")

# Leadership words that make an English/ELA/literacy/humanities subject word
# into a department-leader role, in either word order.
_TARGET_CHAIR_PHRASES = (
    "chair", "chairperson", "head", "lead", "team lead", "leader",
    "coordinator", "supervisor", "facilitator", "director", "manager",
)
# "head start" is a preschool program, not a department head.
_TARGET_CHAIR_VETO = ("head start",)

# Subjects outside the user's ELA / EL / equity / literacy focus that the
# classifier's own list does not cover; a generic coach in one of these is
# Other (vetoed by the target layer), not dropped by the filter — see the
# note at _OUT_OF_DISCIPLINE_SUBJECTS for why this stays a separate list.
_TARGET_OFF_FOCUS_SUBJECTS = (
    "special education", "career and technical education", "cte", "career",
    "digital", "blended", "technology", "tech", "educational technology",
)

# Never in the target profile, whatever else the title says.
_TARGET_EXCLUDE_WORDS = (
    ("superintendent", "superintendent"),
    ("chief", "chief"),
)

# ---- District-level vs school-level (user decision d) -----------------------
# EL / equity / English-instruction roles are Target only when district-level.
_DISTRICT_TITLE_WORDS = (
    "district", "districtwide", "district wide", "k 12", "network", "networks",
    "citywide", "city wide", "systemwide", "system wide", "central office",
    "regional", "office of",
)
_DISTRICT_PLACE_WORDS = (
    "central office", "district office", "service center", "services center",
    "administration center", "administrative center", "administration building",
    "education center", "educational services", "support center",
    # Named central-office sites seen in real postings (Fable round 2):
    # DPS central office, Douglas County admin building, Adams 14 ESS.
    "emily griffith campus", "wilcox", "educational support services",
)
_DISTRICT_ROLE_NOUNS = (
    "coordinator", "manager", "director", "specialist", "supervisor",
    "administrator", "officer", "consultant", "executive director",
    "program lead", "program leader",
)
# Title words that say the role sits in one school.
_SCHOOL_LEVEL_TITLE_WORDS = (
    "teacher", "teachers", "teacher leader", "chair", "chairperson", "department",
    "school", "campus", "building", "classroom", "high school", "middle school",
    "elementary", "academy", "hs", "ms", "grade", "lead teacher",
)

# ---- Grade level -------------------------------------------------------------
# Keyword tables. Ranges ("K-8", "PreK-12", "Grades K to 5") are parsed
# numerically first (see target.grade_level); these catch the rest.
_GRADE_SECONDARY = (
    "middle school", "middle level", "middle grades", "middle years",
    "junior high", "jr high", "junior high school", "high school",
    "senior high", "sr high", "jr sr high", "upper school", "college prep",
    "college preparatory", "freshman", "academic center", "early college",
    "secondary",
)
_GRADE_ELEMENTARY = (
    "elementary", "primary", "early childhood", "prek", "pre kindergarten",
    "kindergarten", "lower school", "preschool", "pre school", "early learning",
    "child parent center", "head start", "early literacy",
)
# Spelled-out ordinals for "Fifth Grade", "Third Grade Center".
_ORDINAL_WORDS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6,
    "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10, "eleventh": 11,
    "twelfth": 12,
}

# ---- Other-leadership phrases (user decision c) ------------------------------
# classify_role may drop these; they are shown as Other with this label.
_OTHER_LEADERSHIP_PHRASES = (
    ("culture and climate", "culture & climate role"),
    ("climate and culture", "culture & climate role"),
    ("culture coordinator", "culture & climate role"),
    ("climate coordinator", "culture & climate role"),
    ("school culture", "culture & climate role"),
    ("student culture", "culture & climate role"),
    ("school climate", "culture & climate role"),
    ("disciplinarian", "discipline / student-support leader"),
    ("student support leader", "discipline / student-support leader"),
    ("house leader", "discipline / student-support leader"),
    # User decision 2026-12-06 after the first real sweep: shown, not dropped.
    ("grading practices", "academic program coordinator"),
    ("transition specialist", "student transition / pathways role"),
    ("interventionist", "interventionist (focus not stated)"),
    ("title ix", "administrative-adjacent coordinator"),
    ("summer school coordinator", "administrative-adjacent coordinator"),
    ("ap test coordinator", "administrative-adjacent coordinator"),
    ("ap coordinator", "administrative-adjacent coordinator"),
    ("testing coordinator", "administrative-adjacent coordinator"),
    ("test coordinator", "administrative-adjacent coordinator"),
    ("professional development facilitator", "administrative-adjacent coordinator"),
    ("peer evaluator", "administrative-adjacent coordinator"),
)
# Grade-level / team-lead stipends stay dropped (user decision c).
_STIPEND_PHRASES = (
    "grade level chair", "grade level lead", "grade level leader",
    "grade chair", "grade lead", "team leader", "team lead", "team chair",
    "site leader",
)
# Department/division leaders with no subject named (shown as Other).
_DEPT_LEAD_PHRASES = (
    "department chair", "department chairperson", "department head",
    "division chair", "division chairperson", "division head",
)

# Non-leadership role nouns: with a family word they are still just a
# bilingual aide, a literacy tutor, a clerk. Used only by the rescue layer.
_TARGET_SUPPORT_NOUNS = (
    "aide", "assistant", "classrm", "classroom", "clerk", "secretary",
    "custodian", "custodial", "monitor", "translator", "interpreter",
    "driver", "paraprofessional", "para", "tutor", "substitute", "sub",
    "intern", "volunteer", "cook", "nurse",
)
_TARGET_RANK_BEFORE_ASSISTANT = (
    "assistant principal", "assistant director", "assistant superintendent",
    "assistant dean", "assistant head", "assistant chair", "assistant coordinator",
    "assistant manager", "assistant department chair",
)

# classify_role rejections the rescue layer may override (rank / signal /
# domain judgments). Everything else is a clear non-leadership drop.
_RESCUABLE_REASON_MARKERS = (
    "below assistant-principal tier",
    "no administrator or leadership signal",
    "without an in-scope domain",
    "no recognized education domain",
    "leadership title in out-of-scope domain",
)
# Reasons that mean "clear non-leadership": the only drops allowed to vanish.
NON_LEADERSHIP_DROP_MARKERS = (
    "classroom teaching role", "paraprofessional", "non-instructional support role",
    "health / therapy practitioner", "clerical", "facilities", "security role",
    "it role", "transportation role", "food service role", "athletics subject",
    "athletics practitioner", "non-instructional coaching", "subject outside",
    "empty or unreadable",
)

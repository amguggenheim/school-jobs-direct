"""Every title from data/jobsweep_review/fable_review.md with its correct outcome.

T = Target, O = Other leadership, X = may be dropped,
V = visible (T or O), N = not Target (O or X).
User decisions (2026-12-06) override the review where they conflict.
"""

def _all(outcome, *titles):
    return [(t, outcome) for t in titles]


FABLE_CASES = (
    # --- A. silent drops -------------------------------------------------
    _all("O", "Director of Culture & Climate", "Director of Climate and Culture",
         "Director of Student Culture", "Director of Innovation",
         "Director of Opportunity and Achievement", "Director of Network Support",
         "Director of OLCE", "Director of Language Services", "Director of Language & Culture",
         "Program Director", "Head Start Director", "Hearing Officer", "Network Chief",
         "School Director", "Upper School Director", "Middle School Director",
         "Associate Head", "Vice President of Academics")
    + _all("T", "Assistant School Director", "Assistant Middle School Director",
           "A.P. - Middle School", "VP - High School", "V.P. of Instruction",
           "AP - Language Academy")
    + _all("O", "AP Coordinator", "AP Test Coordinator")
    + _all("T", "MLL Coordinator", "ML Coordinator", "MLL Specialist", "ELLs Coordinator",
           "Coordinator of ELs", "E.L. Coordinator", "E.L.L. Coordinator", "ESOL Coordinator",
           "ENL Coordinator", "LEP Coordinator", "TBE/TPI Coordinator", "TESOL Coordinator",
           "ELAR Coordinator", "RLA Coordinator", "READ Act Coordinator",
           "Eng. Dept. Chair", "Engl. Dept. Chairperson", "Eng/LA Dept Chair",
           "Englsh Department Chair", "Engish Dept Chair", "Assistant English Department Chair",
           "Rdg. Specialist", "ISL - Network 1", "Bilingual Spanish Instructional Coach",
           "Math & ELD Instructional Coach", "Director of Science and Humanities")
    + _all("O", "Department Chair", "Division Chair", "Department Chairperson - TBD")
    + _all("V", "ELA Interventionist", "English Interventionist", "Teacher Mentor/Coach",
           "Teacher Development Coach", "Teacher Effectiveness Coach", "ELA Curriculum Developer")
    + _all("O", "Interventionist/Coach", "Lead Interventionist", "MTSS Interventionist",
           "Academic Interventionist", "Reading Teacher/Specialist", "Lead ESL Teacher",
           "Bilingual Lead Teacher", "Title III/EL Compliance Monitor",
           "Professional Development Facilitator", "Peer Evaluator",
           "Culture & Climate Coordinator", "Culture Coordinator", "Title IX Coordinator",
           "Summer School Coordinator", "Reading Teacher", "Literacy Teacher",
           "Title I Reading Teacher", "Reading Recovery Teacher")
    + _all("T", "Literacy Trainer", "AssistantPrincipal")
    # User decision 2026-12-06: discipline / student-support leaders are on the list.
    + _all("T", "Student Support Leader", "House Leader", "Disciplinarian", "Lead Disciplinarian")
    + _all("X", "Grade Level Lead - 9th", "Grade Level Chair", "Team Leader 7th Grade",
           "Climate Team Lead", "Site Leader")
    # --- B. false targets ------------------------------------------------
    + _all("X", "AP Specialist - Finance", "AP/AR Specialist", "AP Reader")
    + _all("N", "Dean's List Coordinator", "Coordinator - Dean Morgan Middle School",
           "Dean of Students Assistant", "Dean Intern", "Grant Writing Manager",
           "Technical Writing Coordinator", "Director of Communications and Writing",
           "Reading Room Supervisor")
    + _all("O", "Director - El Sol Academy", "Bilingual Coordinator of Family Engagement",
           "Director of Communications (Bilingual)", "Head Start Literacy Coach",
           "Early Literacy Coach", "Director of Early Literacy",
           "Assistant Principal - Lower School", "Assistant Principal - Preschool",
           "Assistant Principal - Early Learning Center", "Assistant Principal - Child Parent Center",
           "Assistant Principal - Fifth Grade", "Assistant Principal - Third Grade Center",
           "Assistant Principal - K-5th", "Assistant Principal - Grades K to 5",
           "Assistant Principal - 1st-5th", "Assistant Principal - ECE-5", "Assistant Principal - ES",
           "Digital Learning Coach", "Teacher Leader - Equity", "EL / ESL Department Chair",
           "Rangeview HS 1/2 CLDE Teacher Leader")
    # --- C. O but should be T ----------------------------------------------
    + _all("T", "Ass't Principal", "Assitant Principal", "Principal, Assistant",
           "Principal (Assistant)", "Instr. Coach", "Inst. Coach - Secondary",
           "Coach, Instructional", "Lit. Coach", "R/LA Coach", "English Dept Chairman",
           "English Chairwoman", "English Dept. Hd.", "PK-8 Assistant Principal",
           "PreK-8 Assistant Principal", "Pre-K - 8 Assistant Principal",
           "Kindergarten-8th Grade Assistant Principal", "PK-12 ELA Coordinator",
           "PreK-12 ELA Coordinator", "Assistant Principal - Chief Sealth High School")
    # --- "Fine" list: must keep working ----------------------------------------
    + _all("X", "Executive Assistant to the Principal", "AP Literature Teacher",
           "AP Seminar Teacher", "Principal Accountant", "Football Coach",
           "Assistant Volleyball Coach", "Literacy Night Volunteer", "Reading Tutor",
           "Bilingual Classroom Aide", "School Secretary", "Math Department Chair",
           "Science Department Chair", "World Languages Department Chair",
           "Fine Arts Department Chair", "Math Instructional Coach", "Science Instructional Coach")
    + _all("O", "Chief of Staff - Literacy")
    # --- D. Revival decisions 2026-12-07 (Aaron) ---------------------------
    # TOSA admin is a Target; English-scoped C&I is a Target; generic C&I
    # stays Other; Bilingual Coordinator is a Target.
    + _all("T", "TOSA - Administrative", "Admin. TOSA", "TOSA Admin",
           "Administrative Teacher on Special Assignment",
           "Director of English Curriculum", "Coordinator of ELA Instruction",
           "Director of Literacy", "Coordinator of English Language Arts",
           "Bilingual Coordinator", "Chief of English Curriculum")
    + _all("O", "Director of Curriculum and Instruction",
           "Director of Teaching and Learning", "Coordinator of Curriculum",
           "Director of Professional Development")
)

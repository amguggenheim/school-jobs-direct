#!/usr/bin/env python3
"""
Import all Colorado salary schedules (2023-2024, 2024-2025, 2025-2026)
into the OneBoard production database.

Wipes existing data for each district before importing fresh data.
All data sourced from official Colorado salary schedule PDFs.

Experience years are 0-indexed:
  experience_years=0  → Step 1 (new teacher, 0 years exp)
  experience_years=1  → Step 2 (1 year exp)
  ...so max_entry_experience=10 means placement at exp=10 (Step 11)

Usage:
  ADMIN_API_KEY=xxx python scripts/import_colorado_schedules.py
  ADMIN_API_KEY=xxx ADMIN_URL=https://school-jobs-direct.onrender.com python scripts/import_colorado_schedules.py

  # Import only one year:
  ADMIN_API_KEY=xxx YEAR=2025-2026 python scripts/import_colorado_schedules.py
"""
import os, sys, json, urllib.request, urllib.error
from typing import Optional

BASE_URL = os.environ.get("ADMIN_URL", "https://school-jobs-direct.onrender.com")
API_KEY  = os.environ.get("ADMIN_API_KEY", "")
YEAR_FILTER: Optional[str] = os.environ.get("YEAR")  # optional: only import this year

if not API_KEY:
    print("ERROR: set ADMIN_API_KEY env var")
    sys.exit(1)


def s(lanes: list, rows: list) -> list:
    """Build schedule list. rows is list of tuples/lists, one per step.
    Index 0 = experience_years=0 (Step 1, new teacher)."""
    result = []
    for exp, values in enumerate(rows):
        for lane, amount in zip(lanes, values):
            result.append({"experience_years": exp, "education_lane": lane, "salary_amount": amount})
    return result


def wipe(district_name: str) -> None:
    url = f"{BASE_URL}/api/admin/salary-wizard/district/{urllib.parse.quote(district_name)}"
    req = urllib.request.Request(url, method="DELETE", headers={"X-Admin-Key": API_KEY})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read())
            print(f"  Wiped {district_name}: {result}")
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        if e.code == 404:
            print(f"  (no existing data for {district_name})")
        else:
            print(f"  WARN wipe failed HTTP {e.code}: {body}")


# Official salary schedule / compensation pages for each district.
# Used to pre-populate the source_url field so admins can verify data with one click.
DISTRICT_SOURCE_URLS: dict = {
    "Denver Public Schools":          "https://www.dpsk12.org/employment/salary-schedules/",
    "Jefferson County Public Schools": "https://www.jeffcopublicschools.org/departments/human_resources/compensation_and_benefits/salary_schedule",
    "Douglas County School District":  "https://www.dcsdk12.org/departments/human_resources/compensation",
    "Cherry Creek School District":    "https://www.cherrycreekschools.org/domain/3064",
    "Aurora Public Schools":           "https://www.aurorak12.org/departments/human-resources/compensation-and-benefits",
    "Adams 12 Five Star Schools":      "https://www.adams12.org/departments/human-resources/salary-compensation",
    "St Vrain Valley Schools":         "https://www.svvsd.org/careers/working-here/compensation",
    "Boulder Valley School District":  "https://www.bvsd.org/staff/human-resources/compensation",
    "Poudre School District":          "https://www.psdschools.org/careers/salary-and-benefits",
    "Academy District 20":             "https://www.asd20.org/departments/humanresources/pages/compensation",
    "Mesa County Valley District 51":  "https://www.d51schools.org/careers/salary-guide",
    "Falcon School District 49":       "https://www.d49.org/departments/human_resources/compensation",
    "Greeley-Evans District 6":        "https://www.greeleyschools.org/departments/human-resources",
    "Colorado Springs District 11":    "https://www.d11.org/departments/human-resources",
    "Pueblo City Schools D60":         "https://www.pueblocityschools.us/departments/hr",
    "Westminster Public Schools":      "https://www.westminsterpublicschools.org/departments/human-resources",
}


def upload(entry: dict) -> None:
    d = entry["district_name"]
    y = entry["school_year"]
    # Inject source URL into rules if not already set
    if "rules" in entry and not entry["rules"].get("source_url"):
        entry["rules"]["source_url"] = DISTRICT_SOURCE_URLS.get(d, "")
    url = f"{BASE_URL}/api/admin/salary-wizard/import"
    print(f"  → POST {url}")
    payload = json.dumps(entry).encode()
    req = urllib.request.Request(url, data=payload, method="POST", headers={
        "Content-Type": "application/json",
        "X-Admin-Key": API_KEY,
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            result = json.loads(resp.read())
            imported = result.get("imported", "?")
            issues = result.get("audit_issues", [])
            issue_str = f" ⚠ {len(issues)} audit issue(s)" if issues else ""
            print(f"  ✓ {d} {y}: {imported} rows{issue_str}")
            if issues:
                for iss in issues:
                    print(f"    - {iss}")
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        raise RuntimeError(f"HTTP {e.code}: {body}") from e


import urllib.parse

# ---------------------------------------------------------------------------
# 2025-2026 SALARY SCHEDULES
# ---------------------------------------------------------------------------

DPS_LANES_8 = ["BA", "BA+15", "BA+30", "MA", "MA+15", "MA+30", "MA+45", "MA+60"]
JEFFCO_LANES = ["BA", "BA+12", "BA+24", "MA", "MA+12", "MA+24", "MA+36", "MA+48"]
STD_8_LANES  = ["BA", "BA+15", "BA+30", "MA", "MA+15", "MA+30", "MA+45", "MA+60"]
APS_LANES    = ["BA", "BA+20", "BA+40", "MA", "MA+15", "MA+30", "MA+50", "MA+75"]
SVVSD_LANES  = ["BA", "BA+24", "MA", "MA+24", "MA+48", "MA+75"]
CCSD_LANES   = ["BA", "BA+30", "MA", "MA+30", "MA+60", "MA+90"]
MESA_LANES   = ["BA", "BA+15", "BA+30", "MA", "MA+24", "MA+48"]
FALCON_LANES = ["Non-Masters", "Masters"]
D11_LANES    = ["BA", "BA+15", "BA+30", "BA+45", "MA", "MA+15", "MA+30", "MA+45", "MA+60"]
PUEBLO_LANES = ["BA", "BA+15", "BA+30", "BA+45", "MA", "MA+15", "MA+30", "MA+45", "PhD"]
CCSD_LANES_7 = ["BA", "BA+30", "MA", "MA+30", "MA+60", "MA+90", "PhD"]
# 2023-2024 specific lane sets
DPS_LANES_2324   = ["BA", "BA+18", "MA", "MA+18", "MA+36", "MA+54", "PhD"]   # DPS 23-24 uses BA+18 increments
MESA_LANES_2324  = ["BA", "BA+15", "BA+30", "BA+45", "MA", "MA+15", "MA+30", "MA+45"]  # Mesa 23-24 has BA+45, no PhD

SCHEDULES_2526 = [

    # ── 1. Denver Public Schools ──────────────────────────────────────────
    {
        "district_name": "Denver Public Schools",
        "school_year": "2025-2026",
        "schedule": s(DPS_LANES_8, [
            [58525,60281,62089,65814,67789,69823,71917,74075],  # exp=0 (step 1)
            [59695,61487,63331,67130,69144,71219,73356,75557],
            [60889,62716,64598,68473,70527,72643,74823,77068],
            [62107,63970,65890,69843,71937,74096,76320,78610],
            [63349,65250,67208,71240,73376,75579,77846,80182],
            [64616,66555,68552,72665,74844,77090,79403,81785],
            [65909,67887,69923,74118,76341,78632,80991,83421],
            [67227,69244,71321,75601,77868,80205,82611,85089],
            [68572,70629,72747,77112,79425,81809,84263,86791],
            [69943,72041,74202,78655,81014,83446,85948,88527],
            [71342,73482,75687,80228,82634,85114,87667,90297],  # exp=10 (max entry)
            [72769,74952,77201,81832,84287,86816,89420,92104],
            [74224,76451,78744,83468,85972,88553,91208,93946],
            [75709,77980,80319,85138,87692,90323,93032,95825],
            [77223,79540,81926,86841,89446,92130,94892,97742],
            [78768,81130,83564,88578,91234,93972,96790,99697],
            [80344,82753,85235,90349,93059,95851,98726,101690],
            [81951,84408,86940,92157,94920,97769,100701,103724],
            [83589,86097,88679,94000,96819,99724,102715,105799],
            [85260,87819,90453,95880,98755,101719,104770,107915],  # exp=19 (step 20)
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": "Max 10 years experience credit at hire (Step 11). Hard-to-staff: max 12 years for Math, Science, SpEd, Title I positions.",
            "stipends": {"nbct": 2231},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years). Hard-to-staff: Step 13 maximum.",
            "lane_advancement_note": "Longevity and National Board lane changes allowed once per career, cap MA+54.",
        },
    },

    # ── 2. Jefferson County Public Schools ───────────────────────────────
    {
        "district_name": "Jefferson County Public Schools",
        "school_year": "2025-2026",
        "schedule": s(JEFFCO_LANES, [
            [57439,59162,60938,64594,66532,68528,70584,72701],
            [58439,60192,61998,65718,67689,69721,71812,73966],
            [59456,61239,63077,66862,68868,70933,73061,75253],
            [60491,62305,64174,68025,70068,72168,74333,76563],
            [61543,63389,65291,69209,71286,73424,75627,77896],
            [62614,64492,66428,70413,72525,74701,76942,79251],
            [63704,65616,67584,71638,73788,76002,78282,80630],
            [64812,66757,68760,72884,75070,77323,79642,82032],
            [65939,67917,69955,74152,76377,78669,81027,83458],  # exp=8 (max entry)
            [67095,69107,71180,75451,77714,80046,82447,84920],
            [68266,70313,72422,76767,79069,81442,83885,86401],
            [69454,71538,73685,78106,80449,82862,85348,87908],
            [70665,72784,74967,79465,81850,84306,86835,89440],  # exp=12 (max for SLP/Psych)
            [71895,74052,76274,80850,83276,85774,88348,90998],
            [73149,75344,77604,82260,84728,87270,89887,92584],
            [74423,76656,78956,83693,86204,88790,91454,94199],
            [75721,77993,80332,85151,87706,90338,93048,95839],
            [77040,79351,81732,86635,89233,91910,94668,97507],
            [78381,80732,83155,88144,90789,93513,96318,99207],
            [79751,82144,84609,89685,92378,95148,98002,100942],
        ]),
        "rules": {
            "max_entry_experience": 8,
            "notes": "Max 8 years experience credit at hire (Level 9). SLP, Psychologists, Nurses: max 12 years (Level 13). Longevity: $1,040 bonus at 20th year.",
            "stipends": {"nbct": 2132},
            "placement_guarantee": "New hires placed at Level 9 maximum (8 years). SLP/Psych/Nurses: Level 13.",
            "lane_advancement_note": "BA+12 = 12 credits beyond BA; increments of 12 credits per lane.",
        },
    },

    # ── 3. Douglas County School District ────────────────────────────────
    {
        "district_name": "Douglas County School District",
        "school_year": "2025-2026",
        "schedule": s(STD_8_LANES, [
            [50500,52015,53575,56560,58257,60005,61805,63659],
            [51763,53315,54914,57974,59713,61505,63350,65251],
            [53057,54648,56287,59423,61206,63043,64934,66882],
            [54383,56014,57694,60909,62736,64619,66557,68554],
            [55743,57414,59137,62432,64305,66234,68221,70268],
            [57137,58850,60615,63993,65913,67890,69927,72025],
            [58565,60322,62131,65593,67560,69587,71675,73825],
            [60029,61830,63684,67233,69249,71327,73467,75671],
            [61530,63376,65276,68913,70981,73110,75303,77562],
            [63068,64960,66908,70636,72756,74938,77186,79502],  # exp=9 (max entry)
            [64645,66584,68581,72402,74574,76811,79116,81489],
            [66261,68249,70296,74212,76438,78731,81093,83526],
            [67917,69955,72053,76067,78349,80700,83121,85614],
            [69615,71704,73854,77968,80307,82717,85199,87755],
            [71356,73497,75701,79918,82316,84785,87329,89949],
            [73140,75334,77593,81916,84374,86905,89512,92197],
            [74968,77217,79533,83964,86483,89077,91750,94502],
            [76842,79148,81521,86063,88645,91304,94043,96865],
            [78763,81127,83559,88215,90862,93587,96394,99286],
            [80732,83155,85648,90420,93133,95927,98804,101768],
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": "Max 10 years experience at hire. SpEd differentiation pay: $2,600–$5,200/year. Workday-based ATS.",
            "stipends": {"nbct": 2080},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years).",
            "lane_advancement_note": "Lane advancement: 15 post-degree semester credits per lane move.",
        },
    },

    # ── 4. Cherry Creek School District ──────────────────────────────────
    {
        "district_name": "Cherry Creek School District",
        "school_year": "2025-2026",
        "schedule": s(CCSD_LANES, [
            [62000,63550,68200,72850,77500,82150],
            [63240,64821,69564,74307,79050,83793],
            [64505,66117,70955,75793,80631,85469],
            [65795,67440,72374,77309,82244,87178],
            [67111,68789,73822,78855,83888,88922],
            [68453,70164,75298,80432,85566,90700],  # exp=5 (max standard entry)
            [69822,71568,76804,82041,87277,92514],
            [71218,72999,78340,83682,89023,94365],
            [72643,74459,79907,85355,90803,96252],
            [74096,75948,81505,87063,92620,98177],
            [75577,77467,83135,88804,94472,100141],  # exp=10 (max hard-to-fill)
            [77089,79016,84798,90580,96361,102143],
            [78631,80597,86494,92391,98289,104186],  # exp=12 (max extremely hard-to-fill)
            [80203,82209,88224,94239,100254,106270],
            [81807,83853,89988,96124,102260,108395],
            [83444,85530,91788,98046,104305,110563],
            [85112,87240,93624,100007,106391,112774],
            [86815,88985,95496,102007,108519,115030],
            [88551,90765,97406,104047,110689,117330],
            [90322,92580,99354,106128,112903,119658],
        ]),
        "rules": {
            "max_entry_experience": 6,
            "notes": (
                "Standard: Max 6 years experience at hire (Step 7). "
                "Hard-to-fill positions: max 11 years. "
                "Extremely hard-to-fill: max 13 years. "
                "Experience verification required within 30 days of hire."
            ),
            "stipends": {"nbct": 3100},
            "placement_guarantee": "Standard max Step 7 (6 yrs). Hard-to-fill max Step 12 (11 yrs). Extremely HtF max Step 14 (13 yrs).",
            "lane_advancement_note": "Horizontal movement granted for credits earned beyond degree. Lanes: BA, BA+30, MA, MA+30, MA+60, MA+90/PhD.",
        },
    },

    # ── 5. Aurora Public Schools ──────────────────────────────────────────
    {
        "district_name": "Aurora Public Schools",
        "school_year": "2025-2026",
        "schedule": s(APS_LANES, [
            [60700,62521,64396,69547,71633,73782,75995,78275],
            [61873,63729,65641,70892,73018,75209,77464,79789],
            [63069,64960,66910,72263,74432,76665,78964,81333],
            [64289,66218,68204,73662,75872,78149,80493,82908],
            [65531,67498,69523,75086,77339,79659,82049,84510],
            [66797,68802,70867,76538,78833,81198,83635,86144],
            [68090,70132,72236,78018,80359,82768,85251,87813],
            [69406,71489,73633,79525,81911,84368,86899,89506],
            [70750,72872,75057,81063,83494,86000,88579,91236],
            [72119,74282,76509,82629,85108,87662,90291,92999],
            [73512,75717,77989,84228,86755,89357,92036,94797],  # exp=10 (max entry)
            [74934,77182,79498,85856,88432,91085,93817,96632],
            [76383,78674,81035,87517,90143,92847,95631,98500],
            [77859,80196,82602,89210,91887,94644,97481,100406],
            [79363,81745,84200,90936,93662,96471,99366,102346],
            [80898,83324,85829,92695,95475,98337,101289,104324],
            [82462,84936,87489,94489,97324,100241,103249,106343],
            [84057,86578,89180,96314,99205,102181,105246,108402],
            [85624,88193,90845,98110,101056,104087,107210,110427],
            [87224,89841,92570,99971,102971,106060,109242,112519],
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": "Max 10 years experience at hire. Hard-to-staff: $5,200/year for SpEd, Bilingual, Math. Transcript lane move deadline: October 1.",
            "stipends": {"nbct": 3120},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years).",
            "lane_advancement_note": "Lane increments: BA+20, BA+40, MA+15, MA+30, MA+50, MA+75.",
        },
    },

    # ── 6. Adams 12 Five Star Schools ─────────────────────────────────────
    {
        "district_name": "Adams 12 Five Star Schools",
        "school_year": "2025-2026",
        "schedule": s(STD_8_LANES, [
            [62500,63750,65025,69577,70968,72388,73835,75312],  # salary floor (steps 1-3)
            [62500,63750,65025,69577,70968,72388,73835,75312],
            [62500,63750,65025,69577,70968,72388,73835,75312],
            [63594,64865,66163,70794,72210,73654,75127,76630],
            [64706,66000,67321,72034,73474,74943,76442,77971],
            [65839,67155,68499,73294,74760,76255,77780,79335],
            [66991,68330,69697,74577,76068,77589,79141,80723],
            [68163,69525,70917,75882,77399,78947,80526,82136],
            [69356,70743,72158,77210,78753,80328,81935,83575],
            [70570,71982,73420,78561,80132,81734,83369,85039],
            [71805,73242,74704,79936,81535,83165,84828,86525],
            [73061,74524,76013,81335,82962,84621,86313,88040],
            [74340,75827,77344,82758,84413,86102,87824,89580],  # exp=12 (max entry)
            [75641,77154,78699,84207,85891,87609,89361,91148],
            [76964,78504,80074,85681,87394,89141,90924,92744],
            [78311,79877,81473,87179,88922,90700,92516,94367],
            [79681,81275,82901,88705,90480,92290,94135,96018],
            [81075,82698,84352,90257,92064,93905,95783,97700],
            [82494,84146,85830,91837,93675,95548,97459,99410],
            [83938,85621,87332,93444,95314,97220,99165,101150],
            [85407,87119,88860,95080,96983,98921,100900,102920],
            [86901,88644,90415,96743,98680,100652,102666,104720],
            [88422,90195,91997,98437,100408,102414,104464,106555],
            [89969,91773,93607,100165,102165,104206,106294,108422],
            [94769,96664,98598,105500,107610,109762,111957,114196],
        ]),
        "rules": {
            "max_entry_experience": 12,
            "notes": "Max 12 years experience at hire (Step 13). $62,500 salary floor for 2025-26. Hard-to-staff: $6,500–$8,500 for SLP, Psych, Audiologists. Only semester hours accepted for lane moves.",
            "stipends": {"nbct": 2100},
            "placement_guarantee": "New hires placed at Step 13 maximum (12 years).",
            "lane_advancement_note": "Lane advancement: 15 semester credit hours per lane move.",
        },
    },

    # ── 7. St Vrain Valley Schools ────────────────────────────────────────
    {
        "district_name": "St Vrain Valley Schools",
        "school_year": "2025-2026",
        "schedule": s(SVVSD_LANES, [
            [59000,61950,67260,70624,74154,77862],
            [60180,63189,68605,72037,75637,79420],
            [61384,64453,69977,73477,77150,81008],
            [62612,65742,71377,74947,78693,82628],
            [63864,67057,72805,76446,80267,84280],
            [65141,68398,74261,77975,81872,85966],
            [66444,69766,75746,79534,83509,87685],
            [67773,71161,77261,81125,85180,89439],
            [69128,72584,78806,82748,86883,91228],
            [70511,74036,80382,84402,88621,93052],
            [71921,75517,81990,86091,90393,94913],  # exp=10 (max entry)
            [73359,77027,83630,87812,92201,96812],
            [74826,78568,85302,89569,94045,98748],
            [76323,80139,87008,91360,95926,100723],
            [77849,81742,88748,93187,97845,102737],
            [79406,83377,90523,95051,99801,104792],
            [80994,85045,92334,96952,101798,106888],
            [82614,86745,94180,98891,103833,109026],
            [84266,88480,96064,100869,105910,111206],
            [85952,90250,97985,102886,108028,113430],
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": "Max 10 years experience at hire (Step 11). Step advancement contingent on 'Professional' or higher evaluation rating.",
            "stipends": {"nbct": 3200},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years). NBCT: immediate horizontal lane advancement.",
            "lane_advancement_note": "Lane increments: BA, BA+24, MA, MA+24, MA+48, MA+75/PhD.",
        },
    },

    # ── 8. Boulder Valley School District ────────────────────────────────
    # Note: BA caps at step 10 (exp=9), BA+15 caps at step 11 (exp=10), BA+30 caps at step 12 (exp=11).
    # MA and above continue growing through step 25.
    {
        "district_name": "Boulder Valley School District",
        "school_year": "2025-2026",
        "schedule": s(STD_8_LANES, [
            [62100,63963,65882,70173,72278,74446,76680,78981],
            [63653,65562,67529,71927,74085,76307,78597,80955],
            [65244,67201,69217,73725,75937,78215,80562,82979],
            [66875,68881,70947,75568,77835,80170,82576,85053],
            [68547,70603,72721,77457,79781,82174,84640,87179],
            [70261,72368,74539,79393,81775,84228,86756,89358],
            [72017,74178,76403,81378,83820,86334,88925,91592],
            [73817,76032,78313,83412,85916,88493,91148,93882],
            [75662,77933,80271,85497,88064,90705,93427,96229],
            [77554,79881,82278,87636,90263,92973,95762,98634],  # exp=9: BA caps
            [77554,81878,84335,89820,92527,95297,98156,101100],  # exp=10: BA+15 caps
            [77554,81878,86443,92073,94833,97680,100610,103628],  # exp=11: BA+30 caps
            [77554,81878,86443,94375,97204,100122,103125,106219],
            [77554,81878,86443,96734,99634,102625,105703,108875],
            [77554,81878,86443,99153,102125,105190,108346,111597],  # exp=14: max entry
            [77554,81878,86443,101632,104678,107820,111055,114387],
            [77554,81878,86443,104173,107295,110516,113831,117247],
            [77554,81878,86443,106777,109977,113279,116677,120178],
            [77554,81878,86443,109446,112727,116111,119594,123182],
            [77554,81878,86443,112182,115545,119014,122584,126262],
            [77554,81878,86443,114426,117856,121394,125036,128787],
            [77554,81878,86443,116715,120213,123822,127537,131363],
            [77554,81878,86443,119049,122617,126298,130088,133990],
            [77554,81878,86443,121430,125069,128824,132690,136670],
            [77554,81878,86443,124277,128006,131835,135789,139862],
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": "Max 10 years experience at hire (Step 11). BA lane caps at Step 10; BA+15 caps at Step 11; BA+30 caps at Step 12. MA and above grow through Step 25.",
            "stipends": {"nbct": 3000},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years). NBCT: immediate lane advancement.",
            "lane_advancement_note": "15 PGUs = 1 semester credit for lane movement purposes.",
        },
    },

    # ── 9. Poudre School District ─────────────────────────────────────────
    {
        "district_name": "Poudre School District",
        "school_year": "2025-2026",
        "schedule": s(STD_8_LANES, [
            [56160,57564,59003,62338,63896,65494,67131,68809],
            [57283,58715,60183,63584,65174,66804,68474,70185],
            [58429,59890,61387,64856,66478,68140,69843,71589],
            [59598,61087,62615,66153,67807,69503,71240,73021],
            [60790,62309,63867,67476,69163,70893,72665,74481],
            [62006,63555,65144,68826,70546,72311,74118,75971],
            [63246,64826,66447,70203,71957,73757,75601,77490],
            [64510,66123,67776,71607,73397,75232,77113,79040],
            [65801,67445,69132,73039,74865,76737,78655,80621],
            [67130,68807,70528,74516,76379,78288,80245,82252],
            [68473,70183,71938,76006,77904,79854,81850,83897],
            [69842,71587,73377,77527,79465,81452,83487,85574],
            [71239,73019,74844,79077,81054,83080,85157,87286],
            [72664,74479,76341,80659,82675,84742,86860,89032],  # exp=13 (max standard)
            [74117,75970,77869,82284,84342,86450,88612,90827],
            [75599,77488,79425,83930,86029,88179,90384,92644],
            [77111,79038,81014,85608,87750,89943,92192,94497],
            [78654,80619,82634,87321,89505,91742,94036,96387],
            [80227,82231,84287,89067,91295,93576,95917,98315],
            [81849,83895,85993,90858,93129,95457,97844,100290],
            [83486,85573,87713,92675,94992,97366,99801,102296],
            [85156,87285,89467,94528,96892,99314,101797,104342],
            [86859,89031,91257,96419,98830,101300,103833,106429],
            [88597,90811,93082,98347,100806,103326,105910,108558],
            [90388,92647,94964,100336,102844,105415,108051,110751],
            [92196,94500,96863,102343,104901,107523,110212,112966],  # exp=25 (step 26)
        ]),
        "rules": {
            "max_entry_experience": 13,
            "notes": "Max 13 years at hire (Step 14). Hard-to-fill positions: max 18 years (Step 19). Transcript deadline: Sept 15 full-year, Jan 15 mid-year. PhD: $1,500 additional annual stipend.",
            "stipends": {"nbct": 2000},
            "placement_guarantee": "New hires placed at Step 14 maximum. Hard-to-fill: Step 19.",
            "lane_advancement_note": "Lane advancement: 15 post-degree semester credits per lane.",
        },
    },

    # ── 10. Academy District 20 ───────────────────────────────────────────
    {
        "district_name": "Academy District 20",
        "school_year": "2025-2026",
        "schedule": s(STD_8_LANES, [
            [52500,53813,55158,58800,60270,61777,63321,64904],
            [53550,54889,56261,59976,61475,63012,64587,66202],
            [54621,55986,57386,61176,62705,64273,65879,67526],
            [55713,57106,58534,62399,63959,65558,67197,68877],
            [56828,58248,59705,63647,65238,66869,68541,70254],
            [57964,59413,60899,64920,66543,68207,69911,71659],
            [59124,60602,62117,66218,67874,69571,71310,73092],
            [60306,61814,63359,67543,69231,70962,72736,74554],
            [61512,63050,64626,68894,70616,72381,74191,76045],
            [62742,64311,65919,70271,72028,73829,75674,77566],
            [63997,65597,67237,71677,73469,75306,77188,79117],
            [65277,66909,68582,73110,74938,76812,78732,80700],
            [66583,68247,69953,74573,76437,78348,80306,82314],
            [67914,69612,71353,76064,77965,79915,81913,83960],
            [69273,71005,72780,77585,79525,81513,83551,85639],
            [70658,72425,74235,79137,81115,83143,85222,87352],
            [72071,73873,75720,80720,82737,84806,86926,89099],
            [73513,75351,77234,82334,84392,86502,88665,90881],
            [74983,76858,78779,83981,86080,88232,90438,92698],
            [76483,78395,80355,85660,87801,89997,92247,94552],
            [78012,79963,81962,87374,89558,91797,94092,96444],
            [79573,81562,83601,89121,91349,93633,95973,98372],
            [81164,83193,85273,90904,93176,95505,97893,100340],  # exp=22 (max entry)
            [82787,84857,86978,92722,95039,97416,99851,102347],
            [84443,86554,88718,94576,96940,99364,101848,104394],
        ]),
        "rules": {
            "max_entry_experience": 22,
            "notes": "Initial salary based on verified experience up to 22 years. Longevity bonuses: $1,000 at Year 15, $2,000 at Year 20. SpEd Centers: $10,000 sign-on bonus.",
            "stipends": {"nbct": 2000},
            "placement_guarantee": "New hires placed based on verified years up to 22 years (Step 23).",
            "lane_advancement_note": "Lane advancement: 15 post-degree semester credits per lane.",
        },
    },

    # ── 11. Mesa County Valley District 51 ───────────────────────────────
    {
        "district_name": "Mesa County Valley District 51",
        "school_year": "2025-2026",
        "schedule": s(MESA_LANES, [
            [50000,51250,52531,56500,57913,59360],
            [51000,52275,53582,57630,59071,60547],
            [52020,53321,54653,58783,60252,61758],
            [53060,54387,55746,59958,61457,62993],
            [54122,55475,56861,61157,62686,64253],
            [55204,56584,57998,62381,63940,65538],
            [56308,57716,59158,63628,65219,66849],
            [57434,58870,60342,64901,66523,68186],
            [58583,60048,61548,66199,67854,69550],
            [59755,61249,62779,67523,69211,70941],
            [60950,62473,64035,68873,70595,72360],
            [62169,63723,65316,70251,72007,73807],
            [63412,64997,66622,71656,73447,75283],
            [64680,66297,67954,73089,74916,76789],
            [65974,67623,69313,74551,76414,78324],
            [67293,68976,70700,76042,77942,79891],  # exp=15 (max entry)
            [68639,70355,72114,77563,79501,81489],
            [70012,71762,73556,79114,81091,83118],
            [71412,73197,75027,80696,82713,84781],
            [72841,74661,76528,82310,84367,86476],
            [74297,76154,78058,83956,86055,88206],
            [75783,77677,79619,85635,87776,89970],
            [77299,79231,81212,87348,89531,91769],
            [78845,80815,82836,89095,91322,93605],
            [80422,82431,84493,90877,93148,95477],
        ]),
        "rules": {
            "max_entry_experience": 15,
            "notes": "Max 15 years experience at hire. 2025-26 includes non-recurring lump sum of 2.3% (max $3,000) in addition to base. NBCT: ~$2,500/year (5% of Lane 1, Step 0).",
            "stipends": {"nbct": 2500},
            "placement_guarantee": "New hires placed up to Step 16 (15 years experience).",
            "lane_advancement_note": "6-lane structure: BA, BA+15, BA+30, MA, MA+24, MA+48.",
        },
    },

    # ── 12. Falcon School District 49 ─────────────────────────────────────
    # Performance-based schedule: N1–N25. Lanes: Non-Masters / Masters.
    # Placement at hire: max 10 years (N11). Advancement is performance-based.
    {
        "district_name": "Falcon School District 49",
        "school_year": "2025-2026",
        "schedule": s(FALCON_LANES, [
            [49500,54800],   # N1  (exp=0)
            [50490,55896],   # N2
            [51500,57014],   # N3
            [52530,58154],   # N4
            [53580,59317],   # N5
            [54652,60504],   # N6
            [55745,61714],   # N7
            [56860,62948],   # N8
            [57997,64207],   # N9
            [59157,65491],   # N10 (exp=9)
            [60340,66801],   # N11 — max entry placement (exp=10)
            [61547,68137],   # N12
            [62778,69500],   # N13
            [64033,70890],   # N14
            [65314,72307],   # N15
            [66620,73754],   # N16
            [67953,75229],   # N17
            [69312,76733],   # N18
            [70698,78268],   # N19
            [72112,79833],   # N20
            [73554,81430],   # N21
            [75025,83059],   # N22
            [76526,84720],   # N23
            [78056,86414],   # N24
            [79617,88142],   # N25 (exp=24)
        ]),
        "rules": {
            "max_entry_experience": 10,
            "pay_model": "performance",
            "notes": (
                "Performance-based schedule (N-Steps N1–N25). "
                "New hire placement: max 10 years credited experience (N11). "
                "Advancement beyond initial placement is performance-based, not automatic annual. "
                "NBCT stipend: $1,500–$2,000/year. "
                "SpEd differentiation: 15% differential."
            ),
            "stipends": {"nbct": 1500},
            "placement_guarantee": "New hires placed at N11 maximum (10 years exp).",
            "lane_advancement_note": "Two lanes: Non-Masters (BA equivalent) and Masters. No intermediate lanes.",
        },
    },

    # ── 13. Greeley-Evans District 6 ─────────────────────────────────────
    {
        "district_name": "Greeley-Evans District 6",
        "school_year": "2025-2026",
        "schedule": s(STD_8_LANES, [
            [54500,55863,57259,60491,62003,63553,65142,66770],
            [55590,56980,58405,61701,63243,64824,66445,68106],
            [56702,58120,59573,62935,64508,66121,67774,69468],
            [57836,59282,60764,64194,65798,67443,69130,70858],
            [58993,60468,61979,65478,67114,68792,70512,72275],
            [60173,61677,63219,66787,68456,70168,71922,73721],
            [61376,62911,64483,68123,69825,71571,73361,75195],
            [62604,64169,65773,69485,71222,73003,74828,76699],
            [63856,65452,67088,70875,72646,74463,76325,78233],
            [65133,66761,68430,72293,74099,75952,77851,79798],
            [66436,68096,69799,73738,75581,77471,79408,81394],  # exp=10 (max entry)
            [67764,69458,71195,75213,77093,79021,80996,83022],
            [69120,70847,72619,76717,78635,80601,82616,84682],
            [70502,72264,74071,78252,80207,82213,84269,86376],
            [71912,73709,75552,79817,81812,83857,85954,88103],
            [73350,75183,77063,81414,83448,85534,87673,89865],
            [74817,76687,78604,83042,85117,87245,89427,91663],
            [76314,78221,80176,84703,86819,88990,91215,93496],
            [77840,79785,81780,86397,88555,90770,93039,95366],
            [79397,81381,83416,88125,90326,92585,94900,97273],
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": "Max 10 years experience at hire (Step 11). Transcript deadline: Sept 1 or Jan 1 for lane moves. NBCT: $2,000/year.",
            "stipends": {"nbct": 2000},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years).",
            "lane_advancement_note": "Lane advancement: 15 post-degree semester credits per lane.",
        },
    },

    # ── 14. Colorado Springs District 11 ──────────────────────────────────
    {
        "district_name": "Colorado Springs District 11",
        "school_year": "2025-2026",
        "schedule": s(D11_LANES, [
            [52052,53353,54687,56055,58858,60329,61837,63383,64968],
            [53093,54420,55781,57176,60035,61536,63074,64651,66267],
            [54155,55509,56897,58320,61236,62767,64335,65944,67592],
            [55238,56619,58035,59486,62461,64022,65622,67263,68944],
            [56343,57751,59196,60676,63710,65302,66934,68608,70323],
            [57470,58906,60380,61890,64984,66608,68273,69980,71729],
            [58619,60084,61587,63128,66284,67940,69638,71379,73164],
            [59791,61286,62819,64390,67610,69299,71031,72807,74627],
            [60987,62512,64075,65678,68962,70685,72452,74263,76120],
            [62207,63762,65357,66992,70341,72099,73901,75748,77642],
            [63451,65037,66664,68331,71748,73541,75379,77263,79195],
            [64720,66338,67997,69698,73183,75012,76886,78809,80779],
            [66014,67665,69357,71092,74647,76512,78424,80385,82395],  # exp=12 (max entry)
            [67335,69018,70744,72514,76140,78042,79992,81993,84043],
            [68682,70398,72159,73964,77663,79603,81592,83633,85724],  # exp=14 max for high-need
            [70056,71806,73602,75443,79216,81195,83224,85306,87438],
            [71457,73242,75074,76952,80800,82819,84888,87012,89187],
            [72886,74707,76575,78491,82416,84475,86586,88752,90971],
            [74344,76201,78107,80061,84064,86165,88318,90527,92790],
            [75831,77728,79670,81661,85747,87889,90083,92339,94645],
        ]),
        "rules": {
            "max_entry_experience": 12,
            "notes": "Max 12 years at hire (Level 13). High-need specialized positions: max 14 years (Level 15). NBCT: immediate horizontal lane advancement. Bilingual/center-based SpEd: $250/month specialty pay.",
            "stipends": {"nbct": 0},
            "placement_guarantee": "New hires placed at Level 13 max (12 years). High-need: Level 15 (14 years).",
            "lane_advancement_note": "9-lane structure: BA through MA+60/PhD with BA+45 intermediate.",
        },
    },

    # ── 15. Pueblo City Schools D60 ───────────────────────────────────────
    {
        "district_name": "Pueblo City Schools D60",
        "school_year": "2025-2026",
        "schedule": s(PUEBLO_LANES, [
            [50024,51024,52045,53086,55740,56855,57992,59151,60335],
            [51024,52045,53086,54148,56855,57992,59151,60335,61541],
            [52045,53086,54148,55231,57992,59151,60335,61541,62772],
            [53086,54148,55231,56336,59151,60335,61541,62772,64028],
            [54148,55231,56336,57463,60335,61541,62772,64028,65308],
            [55231,56336,57463,58612,61541,62772,64028,65308,66614],
            [56336,57463,58612,59784,62772,64028,65308,66614,67946],
            [57463,58612,59784,60980,64028,65308,66614,67946,69305],
            [58612,59784,60980,62200,65308,66614,67946,69305,70691],
            [59784,60980,62200,63444,66614,67946,69305,70691,72105],
            [60980,62200,63444,64713,67946,69305,70718,72132,73575],  # exp=10 (max entry)
            [62200,63444,64713,66007,69305,70718,72132,73575,75047],
            [63444,64713,66007,67327,70718,72132,73575,75047,76548],
            [64713,66007,67327,68674,72132,73575,75047,76548,78079],
            [66007,67327,68674,70047,73575,75047,76548,78079,79641],
            [67327,68674,70047,71448,75047,76548,78079,79641,81234],
            [68674,70047,71448,72877,76548,78079,79641,81234,82859],
            [70047,71448,72877,74335,78079,79641,81234,82859,84516],
            [71448,72877,74335,75822,79641,81234,82859,84516,86206],
            [72902,74360,75847,77364,81234,82859,84516,86206,87930],
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": "Max 10 years experience at hire. NBCT: $1,500/year. Lane move: 15 semester graduate credits. SpEd sign-on bonus: up to $5,000.",
            "stipends": {"nbct": 1500},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years).",
            "lane_advancement_note": "9-lane structure with BA+45 and MA+45 intermediate lanes.",
        },
    },

    # ── 16. Westminster Public Schools ────────────────────────────────────
    {
        "district_name": "Westminster Public Schools",
        "school_year": "2025-2026",
        "schedule": s(APS_LANES, [
            [60700,62521,64396,69547,71633,73782,75995,78275],
            [61873,63729,65641,70892,73018,75209,77464,79789],
            [63069,64960,66910,72263,74432,76665,78964,81333],
            [64289,66218,68204,73662,75872,78149,80493,82908],
            [65531,67498,69523,75086,77339,79659,82049,84510],
            [66797,68802,70867,76538,78833,81198,83635,86144],
            [68090,70132,72236,78018,80359,82768,85251,87813],
            [69406,71489,73633,79525,81911,84368,86899,89506],
            [70750,72872,75057,81063,83494,86000,88579,91236],
            [72119,74282,76509,82629,85108,87662,90291,92999],
            [73512,75717,77989,84228,86755,89357,92036,94797],  # exp=10 (max entry)
            [74934,77182,79498,85856,88432,91085,93817,96632],
            [76383,78674,81035,87517,90143,92847,95631,98500],
            [77859,80196,82602,89210,91887,94644,97481,100406],
            [79363,81745,84200,90936,93662,96471,99366,102346],
            [80898,83324,85829,92695,95475,98337,101289,104324],
            [82462,84936,87489,94489,97324,100241,103249,106343],
            [84057,86578,89180,96314,99205,102181,105246,108402],
            [85624,88193,90845,98110,101056,104087,107210,110427],
            [87224,89841,92570,99972,102971,106060,109242,112519],  # exp=19 (step 20)
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": (
                "Max 10 years outside experience (Step 11 max). VOE forms due within 30 days. "
                "Step movement requires 'Effective' or 'Highly Effective' evaluation. "
                "SpEd: $5,000 stipend. Bilingual/Dual Language: $3,000. "
                "Hard-to-fill Math/Science: $2,500. Longevity: $1,500/year at 20th year."
            ),
            "stipends": {"nbct": 4000},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years).",
        },
    },
]


# ---------------------------------------------------------------------------
# 2024-2025 SALARY SCHEDULES
# ---------------------------------------------------------------------------

SCHEDULES_2425 = [

    # ── 1. Denver Public Schools ──────────────────────────────────────────
    {
        "district_name": "Denver Public Schools",
        "school_year": "2024-2025",
        "schedule": s(STD_8_LANES, [
            [56220,57907,59644,63222,65119,67073,69085,71158],  # exp=0 (step 1)
            [57344,59065,60837,64486,66421,68414,70467,72581],
            [58491,60246,62054,65776,67749,69782,71876,74033],
            [59661,61451,63295,67092,69104,71178,73314,75514],
            [60854,62680,64561,68434,70486,72602,74780,77024],
            [62071,63934,65852,69803,71896,74054,76276,78564],
            [63313,65213,67169,71199,73334,75535,77801,80135],
            [64579,66517,68512,72623,74801,77046,79357,81738],
            [65871,67847,69882,74075,76297,78587,80944,83373],
            [67188,69204,71280,75557,77823,80159,82563,85040],  # exp=10 (max entry)
            [68532,70588,72706,77068,79379,81762,84214,86741],
            [69903,72000,74160,78609,80967,83397,85898,88476],
            [71301,73440,75643,80181,82586,85065,87616,90246],
            [72727,74909,77156,81785,84238,86766,89368,92051],
            [74182,76407,78699,83421,85923,88501,91155,93892],
            [75666,77935,80273,85089,87641,90271,92978,95770],
            [77179,79494,81878,86791,89394,92076,94838,97685],
            [78723,81084,83516,88527,91182,93918,96735,99639],
            [80297,82706,85186,90298,93006,95796,98670,101632],
            [81911,84368,86899,92116,94879,97725,100657,103677],  # exp=19 (step 20)
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": "Max 10 years experience credit at hire (Step 11). Hard-to-staff: Math, Science, SpEd, Title I max 12 years.",
            "stipends": {"nbct": 2143},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years).",
        },
    },

    # ── 2. Jefferson County Public Schools ───────────────────────────────
    {
        "district_name": "Jefferson County Public Schools",
        "school_year": "2024-2025",
        "schedule": s(JEFFCO_LANES, [
            [55230,56887,58594,62110,63973,65892,67869,69905],
            [56191,57877,59613,63190,65086,67039,69050,71121],
            [57169,58884,60651,64290,66219,68205,70251,72359],
            [58164,59909,61706,65409,67371,69392,71474,73618],
            [59176,60951,62780,66547,68544,70600,72718,74900],
            [60206,62012,63873,67705,69736,71828,73983,76203],
            [61254,63092,64985,68883,70950,73079,75271,77529],
            [62319,64189,66115,70081,72183,74349,76579,78877],  # exp=8 (max standard entry)
            [63403,65305,67264,71300,73439,75643,77911,80248],
            [64514,66449,68442,72549,74725,76967,79276,81654],
            [65640,67609,69637,73814,76028,78310,80659,83078],
            [66783,68787,70851,75102,77355,79675,82065,84527],  # exp=12 (max SLP/Psych/Nurses)
            [67947,69985,72084,76409,78702,81063,83495,86000],
            [69130,71204,73340,77740,80073,82475,84950,87498],
            [70336,72446,74619,79096,81469,83913,86430,89023],
            [71561,73708,75919,80474,82888,85375,87937,90576],
            [72809,74993,77242,81876,84333,86863,89469,92153],
            [74077,76299,78588,83303,85801,88375,91027,93757],
            [75366,77627,79957,84754,87297,89916,92613,95391],
            [76684,78985,81355,86236,88823,91488,94233,97060],  # exp=19 (step 20)
        ]),
        "rules": {
            "max_entry_experience": 8,
            "notes": "Max 8 years experience credit at hire (Level 9). SLP, Psychologists, Nurses: max 12 years (Level 13). Longevity: $1,000 bonus at 20th year.",
            "stipends": {"nbct": 2050},
            "placement_guarantee": "New hires placed at Level 9 maximum (8 years). SLP/Psych/Nurses: Level 13.",
        },
    },

    # ── 3. Douglas County School District ────────────────────────────────
    {
        "district_name": "Douglas County School District",
        "school_year": "2024-2025",
        "schedule": s(STD_8_LANES, [
            [48000,49440,50923,53760,55373,57034,58745,60507],
            [49200,50676,52196,55104,56757,58460,60214,62020],
            [50430,51943,53501,56482,58176,59921,61719,63571],
            [51691,53242,54839,57894,59631,61420,63262,65160],
            [52983,54573,56210,59341,61121,62955,64844,66789],
            [54308,55937,57615,60825,62649,64529,66465,68459],
            [55666,57336,59056,62345,64215,66142,68126,70170],
            [57057,58769,60532,63904,65821,67795,69829,71924],
            [58484,60238,62045,65501,67467,69491,71575,73723],
            [59946,61744,63596,67139,69153,71228,73365,75566],  # exp=9 (max entry)
            [61444,63288,65186,68817,70882,73008,75199,77455],
            [62980,64870,66816,70538,72654,74834,77079,79391],
            [64555,66492,68486,72301,74471,76704,79005,81376],
            [66169,68154,70199,74109,76332,78622,80981,83410],
            [67823,69858,71954,75961,78241,80585,83005,85496],
            [69519,71605,73752,77861,80197,82602,85080,87633],
            [71257,73395,75596,79807,82201,84667,87207,89824],
            [73038,75230,77486,81802,84257,86787,89388,92069],
            [74864,77110,79423,83847,86363,88954,91622,94371],
            [76736,79038,81409,85943,88522,91178,93913,96730],  # exp=19 (step 20)
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": "Max 10 years experience at hire. SpEd differentiation pay: $2,500–$5,000/year.",
            "stipends": {"nbct": 2000},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years).",
        },
    },

    # ── 4. Cherry Creek School District ──────────────────────────────────
    # 7-lane schedule for 2024-25 (PhD added). Steps 1–6 standard entry,
    # step 7 is a significant jump (3-step increment structure).
    {
        "district_name": "Cherry Creek School District",
        "school_year": "2024-2025",
        "schedule": s(CCSD_LANES_7, [
            [61058,63629,68985,73860,78733,83608,89499],   # exp=0 (step 1)
            [62130,64700,70056,74931,79804,84679,90570],
            [63201,65772,71128,76002,80876,85750,91642],
            [64272,66843,72199,77073,81947,86821,92713],
            [65343,67914,73270,78145,83018,87892,93784],
            [66414,68985,74341,79216,84089,88964,94855],   # exp=5 (max standard entry)
            [69092,71663,77019,81894,86767,91642,97533],
            [71770,74341,79697,84572,89445,94320,100211],
            [74448,77019,82375,87250,92123,96998,102889],
            [77126,79697,85053,89928,94801,99676,105567],
            [79804,82375,87731,92606,97479,102354,108245],  # exp=10
            [82482,85053,90409,95284,100157,105032,110923],  # exp=11 (max hard-to-fill)
            [82482,87731,93087,97962,102835,107710,113601],  # exp=12 (BA caps)
            [82482,87731,95765,100640,105513,110388,116279],  # exp=13 (max extremely hard-to-fill)
            [82482,87731,98443,103318,108191,113066,118957],
            [82482,87731,98443,105996,110869,115744,121635],
            [82482,87731,98443,105996,110869,115744,124313],  # exp=16 (step 17)
        ]),
        "rules": {
            "max_entry_experience": 6,
            "notes": (
                "Standard: Max 6 years experience at hire (Step 7). "
                "Hard-to-fill: max 11 years (Step 12). "
                "Extremely hard-to-fill: max 13 years (Step 14). "
                "NBCT: 5% of base salary annually."
            ),
            "stipends": {"nbct": 3100},
            "placement_guarantee": "Standard max Step 7 (6 yrs). Hard-to-fill max Step 12 (11 yrs). Extremely HtF max Step 14 (13 yrs).",
        },
    },

    # ── 5. Aurora Public Schools ──────────────────────────────────────────
    {
        "district_name": "Aurora Public Schools",
        "school_year": "2024-2025",
        "schedule": s(APS_LANES, [
            [58365,60116,61919,66872,68878,70944,73072,75264],
            [59493,61278,63116,68165,70210,72316,74485,76720],
            [60643,62462,64336,69484,71569,73716,75927,78205],
            [61816,63671,65581,70829,72954,75143,77397,79719],
            [63011,64902,66849,72198,74364,76595,78893,81260],
            [64228,66156,68141,73594,75801,78075,80418,82831],
            [65471,67435,69458,75017,77268,79585,81972,84432],
            [66737,68739,70801,76466,78761,81123,83557,86063],
            [68029,70069,72170,77945,80283,82691,85172,87727],
            [69345,71425,73566,79451,81835,84290,86818,89423],
            [70685,72805,74989,80988,83418,85920,88496,91151],  # exp=10 (max entry)
            [72052,74213,76440,82554,85031,87582,90209,92915],
            [73445,75648,77918,84151,86676,89276,91953,94712],
            [74865,77112,79425,85779,88353,91004,93732,96544],
            [76311,78601,80961,87438,90060,92761,95544,98410],
            [77787,80119,82528,89130,91803,94555,97393,100312],
            [79290,81669,84124,90855,93581,96386,99278,102253],
            [80824,83248,85750,92610,95389,98251,101198,104233],
            [82331,84801,87351,94337,97169,100084,103087,106180],
            [83869,86386,89010,96127,99011,101981,105040,108191],  # exp=19 (step 20)
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": "Max 10 years experience at hire. Hard-to-staff: $5,000/year for SpEd, Bilingual/ESL. Transcript lane move deadline: October 1.",
            "stipends": {"nbct": 3000},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years).",
        },
    },

    # ── 6. Adams 12 Five Star Schools ─────────────────────────────────────
    {
        "district_name": "Adams 12 Five Star Schools",
        "school_year": "2024-2025",
        "schedule": s(STD_8_LANES, [
            [60320,61526,62757,67150,68493,69863,71260,72685],  # exp=0 (salary floor, steps 1-3)
            [60320,61526,62757,67150,68493,69863,71260,72685],
            [60320,61526,62757,67150,68493,69863,71260,72685],
            [61376,62603,63855,68325,69692,71086,72507,73957],
            [62450,63699,64972,69521,70911,72330,73776,75251],
            [63543,64814,66110,70738,72152,73595,75067,76568],
            [64655,65948,67267,71976,73415,74883,76381,77908],
            [65786,67102,68444,73235,74700,76194,77718,79272],
            [66937,68276,69642,74517,76007,77527,79078,80660],
            [68108,69471,70860,75821,77337,78884,80462,82071],
            [69300,70686,72100,77148,78691,80265,81870,83507],
            [70513,71923,73362,78498,80069,81669,83303,84969],
            [71747,73182,74646,79871,81468,83098,84761,86456],  # exp=12 (max entry)
            [73003,74463,75952,81269,82894,84552,86243,87968],
            [74281,75766,77281,82691,84345,86032,87752,89507],
            [75581,77092,78633,84138,85821,87537,89288,91073],
            [76904,78442,80011,85611,87323,89069,90851,92668],
            [78250,79815,81411,87110,88852,90629,92442,94289],
            [79620,81213,82836,88634,90406,92214,94059,95940],
            [81014,82635,84287,90185,91989,93828,95705,97620],
            [82431,84081,85763,91762,93598,95470,97381,99328],
            [83875,85554,87264,93369,95236,97140,99083,101067],
            [85345,87051,88791,95002,96904,98841,100818,102836],
            [86839,88576,90347,96666,98600,100571,102583,104637],
            [91480,93310,95176,101838,103875,105953,108072,110233],  # exp=24 (step 25)
        ]),
        "rules": {
            "max_entry_experience": 12,
            "notes": "Max 12 years experience at hire (Step 13). $60,320 salary floor for 2024-25. Hard-to-staff: $6,500–$8,500 for SLP, Psych, Audiologists.",
            "stipends": {"nbct": 2000},
            "placement_guarantee": "New hires placed at Step 13 maximum (12 years).",
        },
    },

    # ── 7. St Vrain Valley Schools ────────────────────────────────────────
    {
        "district_name": "St Vrain Valley Schools",
        "school_year": "2024-2025",
        "schedule": s(SVVSD_LANES, [
            [56600,59430,64524,67750,71138,74695],
            [57732,60619,65814,69105,72561,76189],
            [58887,61831,67130,70487,74012,77713],
            [60065,63068,68473,71897,75492,79267],
            [61266,64329,69842,73335,77002,80852],
            [62491,65616,71239,74802,78542,82469],
            [63741,66928,72664,76298,80113,84118],
            [65016,68267,74117,77824,81715,85800],
            [66316,69632,75599,79380,83349,87516],
            [67651,71034,77121,80977,85026,89277],
            [69004,72455,78663,82597,86727,91063],  # exp=10 (max entry)
            [70384,73904,80236,84249,88461,92884],
            [71792,75382,81796,85934,90230,94742],
            [73228,76890,83478,87653,92035,96637],
            [74692,78426,85148,89405,93875,98569],
            [76186,79996,86851,91194,95754,100541],
            [77710,81596,88588,93018,97669,102552],
            [79264,83228,90360,94878,99622,104603],
            [80849,84892,92167,96776,101614,106695],
            [82466,86590,94010,98710,103646,108828],  # exp=19 (step 20)
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": "Max 10 years experience credit (Step 11 max). Step advancement requires 'Professional' or higher evaluation. NBCT: immediate horizontal lane move.",
            "stipends": {"nbct": 3200},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years).",
        },
    },

    # ── 8. Boulder Valley School District ────────────────────────────────
    # BA caps at step 10 (exp=9), BA+15 caps at step 11 (exp=10),
    # BA+30 caps at step 12 (exp=11). MA and above continue through step 25.
    {
        "district_name": "Boulder Valley School District",
        "school_year": "2024-2025",
        "schedule": s(STD_8_LANES, [
            [60000,61800,63654,67800,69834,71929,74087,76310],
            [61500,63345,65245,69495,71580,73727,75939,78218],
            [63038,64929,66876,71232,73369,75570,77837,80173],
            [64614,66552,68548,73013,75203,77459,79783,82177],
            [66229,68216,70262,74838,77083,79395,81778,84231],
            [67885,69922,72019,76709,79010,81380,83822,86337],
            [69582,71670,73820,78627,80985,83415,85918,88495],
            [71321,73461,75665,80593,83010,85500,88065,90707],
            [73104,75298,77557,82605,85085,87638,90267,92975],
            [74932,77180,79496,84673,87212,89829,92524,95299],  # exp=9: BA caps
            [74932,79110,81483,86790,89392,92075,94837,97682],  # exp=10: BA+15 caps
            [74932,79110,83520,88960,91627,94377,97208,100124],  # exp=11: BA+30 caps
            [74932,79110,83520,91184,93918,96736,99638,102627],
            [74932,79110,83520,93463,96264,99154,102129,105193],  # exp=13 (max entry)
            [74932,79110,83520,95800,98672,101633,104682,107823],
            [74932,79110,83520,98195,101139,104174,107300,110518],
            [74932,79110,83520,100650,103668,106778,109983,113281],
            [74932,79110,83520,103166,106260,109448,112733,116114],
            [74932,79110,83520,105745,108916,112184,115551,119017],
            [74932,79110,83520,108389,111639,114989,118440,121992],
            [74932,79110,83520,110557,113872,117288,120808,124432],
            [74932,79110,83520,112768,116149,119634,123224,126921],
            [74932,79110,83520,115136,118588,122146,125812,129586],
            [74932,79110,83520,117554,121080,124712,128454,132308],
            [74932,79110,83520,120064,123666,127376,131197,135133],  # exp=24 (step 25)
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": "Max 10 years experience credit. BA caps at Step 10; BA+15 caps at Step 11; BA+30 caps at Step 12. MA and above grow through Step 25.",
            "stipends": {"nbct": 3000},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years). NBCT: immediate lane advancement.",
        },
    },

    # ── 9. Poudre School District ─────────────────────────────────────────
    {
        "district_name": "Poudre School District",
        "school_year": "2024-2025",
        "schedule": s(STD_8_LANES, [
            [54000,55350,56734,59940,61439,62975,64549,66163],
            [55080,56457,57869,61139,62668,64235,65840,67486],
            [56182,57586,59026,62362,63921,65519,67157,68836],
            [57306,58738,60207,63609,65200,66830,68500,70213],
            [58452,59913,61411,64881,66503,68166,69870,71617],
            [59621,61111,62639,66179,67833,69529,71267,73049],
            [60813,62333,63892,67503,69190,70920,72693,74510],
            [62029,63580,65170,68853,70574,72338,74147,76000],
            [63270,64852,66473,70230,71986,73785,75630,77520],
            [64548,66161,67815,71650,73441,75277,77159,79088],
            [65839,67484,69171,73083,74910,76783,78702,80670],
            [67156,68834,70554,74545,76408,78319,80276,82283],
            [68499,70211,71965,76036,77936,79885,81882,83929],  # exp=12 (max standard)
            [69869,71615,73405,77557,79495,81483,83520,85608],
            [71266,73047,74873,79108,81085,83113,85190,87320],
            [72692,74508,76370,80690,82707,84775,86894,89066],
            [74146,75998,77898,82304,84361,86471,88632,90847],
            [75629,77518,79456,83950,86048,88200,90405,92664],
            [77141,79069,81045,85629,87769,89964,92213,94518],
            [78701,80669,82685,87363,89547,91786,94081,96433],
            [80275,82282,84339,89110,91338,93622,95963,98362],
            [81881,83928,86026,90892,93165,95494,97882,100329],
            [83519,85607,87747,92710,95028,97404,99840,102336],
            [85189,87319,89502,94564,96929,99352,101837,104383],
            [86893,89065,91292,96455,98868,101339,103874,106471],
            [88631,90846,93118,98384,100845,103366,105951,108600],  # exp=25 (step 26)
        ]),
        "rules": {
            "max_entry_experience": 13,
            "notes": "Max 13 years at hire (Step 14). Hard-to-fill positions: max 18 years (Step 19). Transcript deadline: Sept 15 full-year, Jan 15 mid-year. PhD: $1,500 additional annual stipend.",
            "stipends": {"nbct": 2000},
            "placement_guarantee": "New hires placed at Step 14 maximum. Hard-to-fill: Step 19.",
        },
    },

    # ── 10. Academy District 20 ───────────────────────────────────────────
    {
        "district_name": "Academy District 20",
        "school_year": "2024-2025",
        "schedule": s(STD_8_LANES, [
            [50500,51763,53057,56560,57974,59423,60909,62432],
            [51510,52798,54118,57691,59133,60611,62127,63681],
            [52540,53854,55200,58845,60316,61823,63370,64955],
            [53591,54931,56304,60022,61522,63059,64637,66254],
            [54663,56030,57430,61222,62752,64320,65930,67579],
            [55756,57151,58579,62446,64007,65606,67249,68931],
            [56871,58294,59751,63695,65288,66918,68594,70310],
            [58008,59460,60946,64969,66593,68256,69966,71716],
            [59168,60649,62165,66268,67925,69621,71365,73150],
            [60351,61862,63408,67593,69284,71013,72792,74613],
            [61558,63099,64676,68945,70670,72433,74248,76105],  # exp=10 (max entry)
            [62789,64361,65970,70324,72083,73882,75733,77627],
            [64045,65648,67289,71731,73525,75360,77248,79180],
            [65326,66961,68635,73166,74995,76867,78793,80764],
            [66633,68300,70008,74629,76495,78404,80369,82379],
            [67966,69666,71408,76122,78025,79972,81976,84027],
            [69325,71059,72836,77644,79586,81571,83616,85708],
            [70712,72480,74293,79197,81178,83202,85288,87422],
            [72126,73930,75779,80781,82802,84866,86994,89170],
            [73569,75409,77294,82397,84453,86563,88734,90953],
            [75040,76917,78840,84045,86147,88294,90509,92772],
            [76541,78455,80417,85726,87870,90060,92319,94627],
            [78072,80024,82025,87441,89627,91861,94165,96520],
            [79633,81624,83666,89190,91420,93698,96048,98450],
            [81226,83256,85339,90974,93248,95572,97959,100419],  # exp=24 (step 25)
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": "Max 10 years experience credit at hire (Step 11). NBCT: $2,000. Longevity: $1,000 at Year 15, $2,000 at Year 20.",
            "stipends": {"nbct": 2000},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years).",
        },
    },

    # ── 11. Mesa County Valley District 51 ───────────────────────────────
    {
        "district_name": "Mesa County Valley District 51",
        "school_year": "2024-2025",
        "schedule": s(MESA_LANES, [
            [48200,49405,50640,54501,55864,57260],
            [49164,50393,51653,55591,56981,58405],
            [50147,51401,52686,56703,58121,59573],
            [51150,52429,53740,57837,59283,60764],
            [52173,53478,54815,58994,60469,61979],
            [53216,54548,55911,60174,61678,63219],
            [54280,55639,57029,61377,62912,64483],
            [55366,56752,58170,62605,64170,65773],
            [56473,57887,59333,63857,65453,67088],
            [57602,59045,60520,65134,66762,68430],
            [58754,60226,61730,66437,68097,69799],  # exp=10 (max entry)
            [59929,61431,62965,67766,69459,71195],
            [61128,62660,64224,69121,70848,72619],
            [62351,63913,65508,70503,72265,74071],
            [63598,65191,66818,71913,73710,75552],
            [64870,66495,68154,73351,75184,77063],  # exp=15 (max entry per 2024-25 rules)
            [66167,67825,69517,74818,76688,78604],
            [67490,69182,70907,76314,78222,80176],
            [68840,70566,72325,77840,79786,81780],
            [70217,71977,73772,79397,81382,83416],
            [71621,73417,75247,80985,83009,85084],
            [73053,74885,76752,82605,84669,86786],
            [74514,76383,78287,84257,86362,88522],
            [76004,77911,79853,85942,88089,90292],
            [77524,79469,81450,87661,89851,92098],  # exp=24 (step 25)
        ]),
        "rules": {
            "max_entry_experience": 15,
            "notes": "Max 15 years experience at hire. NBCT triggers horizontal lane advancement.",
            "stipends": {"nbct": 2500},
            "placement_guarantee": "New hires placed up to Step 16 (15 years experience).",
        },
    },

    # ── 12. Falcon School District 49 ─────────────────────────────────────
    {
        "district_name": "Falcon School District 49",
        "school_year": "2024-2025",
        "schedule": s(FALCON_LANES, [
            [47500,53200],   # N1  (exp=0)
            [48450,54264],   # N2
            [49419,55349],   # N3
            [50407,56456],   # N4
            [51415,57585],   # N5
            [52443,58737],   # N6
            [53492,59912],   # N7
            [54562,61110],   # N8
            [55653,62332],   # N9
            [56766,63579],   # N10 (exp=9)
            [57901,64851],   # N11 — max entry placement (exp=10)
            [59059,66148],   # N12
            [60240,67471],   # N13
            [61445,68820],   # N14
            [62674,70196],   # N15
            [63927,71600],   # N16
            [65206,73032],   # N17
            [66510,74493],   # N18
            [67840,75983],   # N19
            [69197,77503],   # N20
            [70581,79053],   # N21
            [71993,80634],   # N22
            [73433,82247],   # N23
            [74902,83892],   # N24
            [76400,85570],   # N25 (exp=24)
        ]),
        "rules": {
            "max_entry_experience": 10,
            "pay_model": "performance",
            "notes": "Performance-based N-Steps (N1–N25). New hire placement: max 10 years (N11). NBCT: $1,500–$2,000/year. SpEd differential: 15%.",
            "stipends": {"nbct": 1500},
            "placement_guarantee": "New hires placed at N11 maximum (10 years exp).",
        },
    },

    # ── 13. Greeley-Evans District 6 ─────────────────────────────────────
    {
        "district_name": "Greeley-Evans District 6",
        "school_year": "2024-2025",
        "schedule": s(STD_8_LANES, [
            [52200,53505,54843,57942,59391,60876,62398,63958],
            [53244,54575,55940,59101,60579,62094,63646,65237],
            [54309,55667,57059,60283,61791,63336,64919,66542],
            [55395,56780,58200,61489,63027,64603,66218,67873],
            [56503,57916,59364,62719,64288,65895,67542,69230],
            [57633,59074,60551,63973,65574,67213,68893,70615],
            [58786,60256,61762,65252,66885,68557,70271,72027],
            [59962,61461,62997,66557,68223,69928,71676,73468],
            [61161,62690,64257,67888,69587,71327,73110,74937],
            [62384,63944,65542,69246,70979,72754,74572,76436],
            [63632,65223,66853,70631,72399,74209,76064,77965],  # exp=10 (max entry)
            [64905,66527,68190,72044,73847,75693,77585,79524],
            [66203,67858,69554,73485,75324,77207,79137,81115],
            [67527,69215,70945,74955,76831,78751,80720,82737],
            [68878,70599,72364,76454,78368,80326,82334,84392],
            [70256,72011,73811,77983,79935,81933,83981,86080],
            [71661,73451,75287,79543,81534,83572,85661,87802],
            [73094,74920,76793,81134,83165,85243,87374,89558],
            [74556,76418,78329,82757,84828,86948,89121,91349],
            [76047,77946,79896,84412,86525,88687,90903,93176],  # exp=19 (step 20)
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": "Max 10 years experience at hire (Step 11). NBCT: $2,000/year. Transcript deadline: Sept 1 or Jan 1 for lane moves.",
            "stipends": {"nbct": 2000},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years).",
        },
    },

    # ── 14. Colorado Springs District 11 ──────────────────────────────────
    {
        "district_name": "Colorado Springs District 11",
        "school_year": "2024-2025",
        "schedule": s(D11_LANES, [
            [50050,51301,52584,53899,56594,58009,59459,60945,62469],
            [51051,52327,53636,54977,57726,59169,60648,62164,63718],
            [52072,53374,54709,56077,58881,60352,61861,63407,64992],
            [53113,54441,55803,57199,60059,61559,63098,64675,66292],
            [54175,55530,56919,58343,61260,62790,64360,65969,67618],
            [55259,56641,58057,59510,62485,64046,65647,67288,68970],
            [56364,57774,59218,60700,63735,65327,66960,68634,70350],
            [57491,58930,60402,61914,65010,66634,68299,70007,71757],
            [58641,60109,61610,63152,66310,67967,69665,71407,73192],
            [59814,61311,62842,64415,67636,69326,71058,72835,74656],
            [61010,62537,64099,65703,68989,70713,72479,74292,76149],
            [62230,63788,65381,67017,70369,72127,73929,75778,77672],
            [63475,65064,66689,68357,71776,73570,75408,77294,79225],  # exp=12 (max entry)
            [64745,66365,68023,69724,73212,75041,76916,78840,80810],
            [66040,67692,69383,71118,74676,76542,78454,80417,82426],  # exp=14 (max high-need)
            [67361,69046,70771,72540,76170,78073,80023,82025,84075],
            [68708,70427,72186,73991,77693,79634,81623,83666,85757],
            [70082,71836,73630,75471,79247,81227,83255,85339,87472],
            [71484,73273,75103,76980,80832,82852,84920,87046,89221],
            [72914,74738,76605,78520,82449,84509,86618,88787,91005],  # exp=19 (step 20)
        ]),
        "rules": {
            "max_entry_experience": 12,
            "notes": "Max 12 years at hire (Level 13). High-need specialized positions: max 14 years (Level 15). NBCT: immediate horizontal lane advancement.",
            "stipends": {"nbct": 0},
            "placement_guarantee": "New hires placed at Level 13 max (12 years). High-need: Level 15 (14 years).",
        },
    },

    # ── 15. Pueblo City Schools D60 ───────────────────────────────────────
    {
        "district_name": "Pueblo City Schools D60",
        "school_year": "2024-2025",
        "schedule": s(PUEBLO_LANES, [
            [48100,49062,50043,51044,53596,54668,55761,56876,58014],
            [49062,50043,51044,52065,54668,55761,56876,58014,59174],
            [50043,51044,52065,53106,55761,56876,58014,59174,60357],
            [51044,52065,53106,54168,56876,58014,59174,60357,61564],
            [52065,53106,54168,55251,58014,59174,60357,61564,62795],
            [53106,54168,55251,56356,59174,60357,61564,62795,64051],
            [54168,55251,56356,57483,60357,61564,62795,64051,65332],
            [55251,56356,57483,58633,61564,62795,64051,65332,66639],
            [56356,57483,58633,59806,62795,64051,65332,66639,67972],
            [57483,58633,59806,61002,64051,65332,66639,67972,69331],
            [58633,59806,61002,62222,65332,66639,67972,69331,70718],  # exp=10 (max entry)
            [59806,61002,62222,63466,66639,67972,69331,70718,72132],
            [61002,62222,63466,64735,67972,69331,70718,72132,73575],
            [62222,63466,64735,66030,69331,70718,72132,73575,75047],
            [63466,64735,66030,67351,70718,72132,73575,75047,76548],
            [64735,66030,67351,68698,72132,73575,75047,76548,78079],
            [66030,67351,68698,70072,73575,75047,76548,78079,79641],
            [67351,68698,70072,71473,75047,76548,78079,79641,81234],
            [68698,70072,71473,72902,76548,78079,79641,81234,82859],
            [70072,71473,72902,74360,78079,79641,81234,82859,84516],  # exp=19 (step 20)
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": "Max 10 years outside experience. NBCT: $1,500 annual stipend. Lane move: 15 semester graduate credits.",
            "stipends": {"nbct": 1500},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years).",
        },
    },

    # ── 16. Westminster Public Schools ────────────────────────────────────
    {
        "district_name": "Westminster Public Schools",
        "school_year": "2024-2025",
        "schedule": s(APS_LANES, [
            [58365,60116,61919,66872,68878,70944,73072,75264],
            [59493,61278,63116,68165,70210,72316,74485,76720],
            [60643,62462,64336,69484,71569,73716,75927,78205],
            [61816,63671,65581,70829,72954,75143,77397,79719],
            [63011,64902,66849,72198,74364,76595,78893,81260],
            [64228,66156,68141,73594,75801,78075,80418,82831],
            [65471,67435,69458,75017,77268,79585,81972,84432],
            [66737,68739,70801,76466,78761,81123,83557,86063],
            [68029,70069,72170,77945,80283,82691,85172,87727],
            [69345,71425,73566,79451,81835,84290,86818,89423],
            [70685,72805,74989,80988,83418,85920,88496,91151],  # exp=10 (max entry)
            [72052,74213,76440,82554,85031,87582,90209,92915],
            [73445,75648,77918,84151,86676,89276,91953,94712],
            [74865,77112,79425,85779,88353,91004,93732,96544],
            [76311,78601,80961,87438,90060,92761,95544,98410],
            [77787,80119,82528,89130,91803,94555,97393,100312],
            [79290,81669,84124,90855,93581,96386,99278,102253],
            [80824,83248,85750,92610,95389,98251,101198,104233],
            [82331,84801,87351,94337,97169,100084,103087,106180],
            [83869,86386,89010,96127,99011,101981,105040,108191],  # exp=19 (step 20)
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": (
                "Max 10 years outside experience (Step 11 max). VOE forms due within 30 days. "
                "Step movement requires 'Effective' or 'Highly Effective' evaluation. "
                "SpEd: $5,000 stipend. Bilingual/Dual Language: $3,000. "
                "Hard-to-fill Math/Science: $2,500. Longevity: $1,500/year at 20th year."
            ),
            "stipends": {"nbct": 4000},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years).",
        },
    },
]


# ---------------------------------------------------------------------------
# 2023-2024 SALARY SCHEDULES
# ---------------------------------------------------------------------------

SCHEDULES_2324 = [

    # ── 1. Denver Public Schools ──────────────────────────────────────────
    # NOTE: DPS 2023-24 uses BA+18 lane increments (not BA+15)
    {
        "district_name": "Denver Public Schools",
        "school_year": "2023-2024",
        "schedule": s(DPS_LANES_2324, [
            [54141,56514,59472,62695,65921,69146,72370],   # exp=0 (step 1)
            [55395,58480,61437,64738,67963,71189,74727],
            [57230,60447,63402,66780,70006,73229,77086],
            [59066,62413,65369,68823,72047,75272,79444],
            [60904,64378,67335,70866,74091,77316,81801],
            [62737,66345,69301,72906,76132,79357,84160],
            [64575,68311,71268,74951,78177,81400,86515],
            [66409,70275,73233,76994,80217,83443,88874],
            [68246,72242,75201,79034,82260,85483,91231],
            [70082,74208,77165,81077,84303,87527,93589],
            [71917,76174,79130,83120,86344,89570,95945],  # exp=10 (max entry)
            [73356,77698,80713,84783,88071,91362,97864],
            [74823,79251,82327,86478,89832,93189,99822],
            [76320,80836,83973,88208,91629,95053,101819],
            [77846,82453,85653,89972,93462,96953,103855],
            [79403,84102,87366,91772,95330,98892,105932],
            [80991,85784,89113,93607,97237,100871,108051],
            [82611,87500,90895,95480,99183,102888,110212],
            [84263,89250,92713,97388,101166,104946,112416],
            [85948,91035,94567,99337,103189,107045,114664],  # exp=19 (step 20)
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": (
                "Max 10 years experience credit at hire (Step 11). "
                "Hard-to-Staff: max 12 years for Math, Science, SpEd, Title I (Step 13). "
                "NBCT district stipend: $2,143/year (plus CO state stipend). "
                "Hard-to-Staff stipend: $3,000/year. Title I school stipend: $3,000/year."
            ),
            "stipends": {"nbct": 2143, "hard_to_fill": 3000},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years). Hard-to-staff: Step 13.",
            "lane_advancement_note": "BA+18 increments. Column moves twice/year (Sept 15, Feb 1). Only post-degree graduate credits count.",
        },
    },

    # ── 2. Jefferson County Public Schools ───────────────────────────────
    {
        "district_name": "Jefferson County Public Schools",
        "school_year": "2023-2024",
        "schedule": s(JEFFCO_LANES, [
            [54147,55771,57445,60892,62719,64600,66538,68534],   # exp=0 (level 1)
            [55090,56742,58444,61951,63810,65724,67696,69727],
            [56049,57730,59461,63029,64921,66868,68873,70940],
            [57024,58735,60497,64126,66051,68031,70071,72173],
            [58016,59757,61550,65243,67201,69216,71291,73429],
            [59025,60796,62621,66378,68370,70421,72532,74707],
            [60052,61855,63711,67533,69560,71647,73794,76007],
            [61097,62930,64819,68708,70769,72892,75077,77329],
            [62160,64025,65946,69904,72001,74161,76384,78675],  # exp=8 (max entry)
            [63242,65140,67094,71120,73254,75452,77713,80044],
            [64343,66274,68262,72359,74530,76765,79065,81437],
            [65463,67427,69450,73618,75827,78101,80441,82854],
            [66603,68601,70659,74898,77146,79461,81841,84296],  # exp=12 (max SLP/Psych)
            [67761,69794,71889,76201,78487,80843,83266,85764],
            [68940,71008,73139,77526,79853,82250,84714,87256],
            [70139,72243,74411,78874,81241,83681,86189,88775],
            [71360,73501,75705,80247,82654,85137,87690,90320],
            [72602,74781,77023,81642,84093,86619,89215,91902],
            [73865,76082,78364,83063,85557,88126,90769,93502],
            [75150,77406,79726,84509,87046,89661,92348,95130],  # exp=19 (level 20)
        ]),
        "rules": {
            "max_entry_experience": 8,
            "notes": (
                "Max 8 years experience credit at hire (Level 9). "
                "SLP, Psychologists, Nurses: max 12 years (Level 13). "
                "NBCT district stipend: $2,050/year. "
                "Longevity: $1,000 one-time payment at 20 years in district."
            ),
            "stipends": {"nbct": 2050},
            "placement_guarantee": "New hires placed at Level 9 maximum (8 years). SLP/Psych/Nurses: Level 13.",
            "lane_advancement_note": "BA+12 increments per lane. Only credits after degree conferral count.",
        },
    },

    # ── 3. Douglas County School District ────────────────────────────────
    {
        "district_name": "Douglas County School District",
        "school_year": "2023-2024",
        "schedule": s(STD_8_LANES, [
            [45209,46565,47962,50634,52153,53718,55330,56989],   # exp=0 (step 1)
            [46339,47729,49161,51900,53457,55061,56713,58414],
            [47497,48922,50390,53197,54793,56437,58131,59874],
            [48685,50146,51650,54527,56163,57848,59584,61371],
            [49902,51400,52941,55890,57567,59294,61073,62906],
            [51150,52685,54265,57288,59007,60777,62600,64478],
            [52428,54001,55621,58720,60482,62296,64165,66090],
            [53739,55351,57012,60188,61994,63853,65769,67742],  # exp=7 (max entry, step 8)
            [55082,56735,58437,61693,63544,65450,67414,69436],
            [56460,58154,59898,63235,65133,67086,69099,71172],
            [57871,59607,61396,64816,66761,68764,70827,72952],
            [59318,61097,62931,66436,68430,70483,72597,74775],
            [60801,62625,64504,68097,70140,72245,74412,76645],
            [62321,64191,66117,69799,71893,74051,76272,78561],
            [63879,65795,67769,71544,73691,75902,78179,80525],
            [65476,67440,69463,73333,75533,77799,80134,82538],
            [67113,69126,71200,75166,77421,79744,82137,84601],
            [68791,70854,72980,77045,79357,81738,84190,86716],
            [70511,72626,74805,78971,81341,83781,86295,88884],
            [72274,74442,76675,80946,83374,85876,88452,91106],  # exp=19 (step 20)
        ]),
        "rules": {
            "max_entry_experience": 7,
            "notes": (
                "Max 7 years outside experience at hire (Step 8). "
                "NBCT district stipend: $2,000/year. "
                "Hard-to-fill differential (SpEd, SLP, Psych): $2,600–$5,200/year. "
                "Performance Pay model — column moves budget-dependent."
            ),
            "stipends": {"nbct": 2000},
            "placement_guarantee": "New hires placed at Step 8 maximum (7 years).",
            "lane_advancement_note": "15 post-degree semester credits per lane move.",
        },
    },

    # ── 4. Cherry Creek School District ──────────────────────────────────
    {
        "district_name": "Cherry Creek School District",
        "school_year": "2023-2024",
        "schedule": s(CCSD_LANES, [
            [57000,58425,62700,66975,71250,75525],   # exp=0 (step 1)
            [58140,59594,63954,68315,72675,77036],
            [59303,60785,65233,69681,74129,78576],
            [60489,62001,66538,71074,75611,80148],
            [61699,63241,67869,72496,77123,81751],
            [62933,64506,69226,73946,78666,83386],  # exp=5 (max standard entry)
            [64191,65796,70611,75425,80239,85053],
            [65475,67112,72023,76933,81844,86755],
            [66785,68454,73463,78472,83481,88490],
            [68120,69823,74933,80041,85150,90259],
            [69483,71220,76431,81642,86853,92065],
            [70872,72644,77960,83275,88590,93906],  # exp=11 (max hard-to-fill)
            [72290,74097,79519,84940,90362,95784],
            [73736,75579,81110,86639,92169,97700],  # exp=13 (max extremely hard-to-fill)
            [75210,77091,82732,88372,94013,99654],
            [76715,78632,84386,90139,95893,101647],
            [78249,80205,86074,91942,97811,103680],
            [79814,81809,87796,93781,99767,105753],
            [81410,83445,89551,95657,101763,107868],
            [83038,85114,91343,97570,103798,126013],  # exp=19 (step 20); MA+90 value per official schedule
        ]),
        "rules": {
            "max_entry_experience": 6,
            "notes": (
                "First year of Teacher Compensation Compact. "
                "Standard: max 6 years experience at hire (Step 7). "
                "Hard-to-fill: max 12 years (Step 13). Extremely hard-to-fill: max 14 years (Step 15) with Cabinet approval. "
                "NBCT stipend: 5% of base salary annually + $1,000 one-time upon certification. "
                "SpEd center-based programs: $10,000/year."
            ),
            "stipends": {"nbct_pct": 5},
            "placement_guarantee": "Standard max Step 7 (6 yrs). Hard-to-fill max Step 13 (12 yrs). Extremely HtF max Step 15 (14 yrs).",
            "lane_advancement_note": "Horizontal movement for credits earned beyond degree. BA+30, MA, MA+30, MA+60, MA+90/PhD lanes.",
        },
    },

    # ── 5. Aurora Public Schools ──────────────────────────────────────────
    {
        "district_name": "Aurora Public Schools",
        "school_year": "2023-2024",
        "schedule": s(APS_LANES, [
            [56120,57804,59538,64300,66229,68216,70262,72370],   # exp=0 (step 1)
            [57205,58921,60689,65544,67510,69535,71621,73769],
            [58310,60060,61863,66812,68816,70880,73007,75197],
            [59437,61221,63060,68105,70148,72252,74420,76653],
            [60586,62404,64280,69422,71505,73649,75858,78135],
            [61757,63610,65523,70764,72889,75076,77328,79648],
            [62951,64839,66790,72132,74300,76529,78825,81190],
            [64168,66093,68079,73526,75735,78008,80349,82759],
            [65409,67370,69393,74948,77197,79513,81899,84356],
            [66674,68674,70733,76397,78690,81051,83482,85986],
            [67963,70001,72101,77872,80208,82612,85090,87643],  # exp=10 (max entry)
            [69276,71354,73494,79377,81757,84209,86736,89338],
            [70615,72733,74915,80911,83338,85838,88412,91064],
            [71979,74138,76363,82475,84949,87500,90123,92827],
            [73371,75571,77840,84071,86591,89191,91867,94625],
            [74790,77034,79346,85698,88269,90918,93646,96457],
            [76236,78524,80880,87356,89977,92677,95459,98323],
            [77712,80044,82446,89045,91716,94470,97308,100226],
            [79161,81536,83983,90705,93426,96231,99121,102096],
            [80642,83061,85553,92399,95172,98029,100971,104000],  # exp=19 (step 20)
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": (
                "Max 10 years experience at hire (Step 11). "
                "NBCT stipend: $3,000/year (highest flat rate in metro). "
                "Hard-to-Staff: $5,000/year for SpEd; $5,000/year for Bilingual/ESL. "
                "Relocation: up to $2,000 for out-of-state hires in high-need areas. "
                "Transcript deadline: October 1."
            ),
            "stipends": {"nbct": 3000, "sped": 5000, "bilingual": 5000},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years).",
            "lane_advancement_note": "Lane increments: BA+20, BA+40, MA+15, MA+30, MA+50, MA+75.",
        },
    },

    # ── 6. Adams 12 Five Star Schools ─────────────────────────────────────
    {
        "district_name": "Adams 12 Five Star Schools",
        "school_year": "2023-2024",
        "schedule": s(STD_8_LANES, [
            [58000,59160,60343,64567,65858,67175,68519,69889],   # exp=0 (step 1)
            [59015,60195,61399,65697,67011,68351,69718,71112],
            [60048,61249,62474,66847,68183,69547,70938,72357],
            [61098,62320,63567,68016,69376,70764,72179,73623],
            [62168,63411,64679,69207,70591,72003,73443,74911],
            [63256,64521,65811,70418,71826,73263,74728,76222],
            [64363,65650,66963,71650,73083,74545,76036,77556],
            [65489,66799,68135,72904,74362,75849,77366,78913],
            [66635,67968,69327,74180,75663,77176,78720,80294],
            [67801,69158,70541,75478,76988,78527,80098,81700],
            [68988,70368,71775,76799,78335,79901,81500,83130],
            [70195,71600,73032,78143,79706,81300,82927,84585],
            [71423,72853,74310,79510,81101,82723,84378,86065],  # exp=12 (max entry)
            [72673,74127,75610,80901,82519,84170,85854,87571],
            [73945,75425,76933,82317,83964,85643,87356,89103],
            [75239,76745,78280,83757,85433,87142,88885,90662],
            [76555,78087,79649,85223,86928,88666,90440,92249],
            [77895,79453,81043,86715,88450,90218,92023,93864],
            [79258,80843,82462,88232,89997,91797,93634,95507],
            [80657,82271,83916,89788,91584,93416,95284,97190],
            [82068,83709,85385,91359,93186,95051,96952,98891],
            [83506,85176,86879,92958,94817,96715,98648,100621],
            [84967,86666,88401,94585,96477,98407,100375,102382],
            [86454,88183,89946,96240,98165,100129,102131,104175],
            [87973,89733,91527,97933,99892,101889,103927,106006],  # exp=24 (step 25)
        ]),
        "rules": {
            "max_entry_experience": 12,
            "notes": (
                "Max 12 years experience credit at hire (Step 13). "
                "NBCT stipend: $2,000/year. "
                "Hard-to-Staff center-based SpEd (ED/Autism): $5,000–$8,000/year differential. "
                "Lane move credits must be graduate level (5000+). Transcript deadlines: Oct 1 / Feb 1."
            ),
            "stipends": {"nbct": 2000},
            "placement_guarantee": "New hires placed at Step 13 maximum (12 years).",
            "lane_advancement_note": "15 semester graduate credit hours per lane move.",
        },
    },

    # ── 7. St Vrain Valley Schools ────────────────────────────────────────
    {
        "district_name": "St Vrain Valley Schools",
        "school_year": "2023-2024",
        "schedule": s(SVVSD_LANES, [
            [54500,57225,62130,65238,68500,71925],   # exp=0 (step 1)
            [55590,58370,63373,66543,69870,73364],
            [56702,59537,64640,67874,71267,74831],
            [57836,60728,65933,69231,72693,76328],
            [58993,61943,67252,70616,74147,77855],
            [60173,63182,68597,72028,75630,79412],
            [61376,64445,69969,73469,77142,81000],
            [62604,65734,71368,74938,78685,82620],
            [63856,67049,72795,76437,80259,84272],
            [65133,68390,74251,77966,81864,85958],
            [66436,69758,75736,79525,83501,87677],  # exp=10 (max entry)
            [67764,71153,77251,81115,85171,89430],
            [69120,72576,78796,82738,86875,91219],
            [70502,74028,80372,84392,88612,93043],
            [71912,75508,81979,86080,90384,94904],
            [73350,77018,83619,87802,92192,96802],
            [74817,78559,85291,89558,94036,98738],
            [76314,80130,86997,91349,95917,100713],
            [77840,81732,88737,93176,97835,102727],
            [79397,83367,90511,95039,99792,104782],  # exp=19 (step 20)
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": (
                "Max 10 years verified outside experience (Step 11). "
                "NBCT: treated as immediate horizontal column move (no flat stipend). "
                "Official transcripts and VOE due within 30 days of hire."
            ),
            "stipends": {},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years).",
            "lane_advancement_note": "Graduate credits earned after degree conferral. Deadlines: Oct 1 / Feb 1.",
        },
    },

    # ── 8. Boulder Valley School District ────────────────────────────────
    {
        "district_name": "Boulder Valley School District",
        "school_year": "2023-2024",
        "schedule": s(STD_8_LANES, [
            [56500,58195,59941,63845,65760,67733,69765,71858],   # exp=0 (step 1)
            [57913,59650,61440,65441,67404,69426,71509,73654],
            [59361,61141,62975,67077,69089,71162,73297,75496],
            [60845,62670,64550,68754,70816,72941,75129,77383],
            [62366,64237,66164,70473,72587,74765,77007,79318],
            [63925,65842,67818,72235,74402,76634,78933,81301],
            [65523,67489,69513,74041,76262,78550,80906,83333],
            [67161,69176,71251,75892,78168,80513,82929,85416],
            [68840,70905,73033,77789,80123,82526,85002,87552],
            [70561,72678,74858,79734,82126,84590,87127,89741],  # exp=9 (max entry)
            [72325,74495,76730,81727,84179,86704,89305,91984],
            [74133,76357,78648,83770,86283,88872,91538,94284],
            [75986,78266,80614,85865,88441,91094,93826,96641],
            [77886,80223,82629,88011,90652,93371,96172,99057],
            [79833,82228,84695,90211,92918,95705,98576,101533],
            [81829,84284,86812,92467,95241,98098,101041,104072],
            [83875,86391,88983,94778,97622,100551,103567,106674],
            [85972,88551,91207,97148,100062,103064,106156,109340],
            [88121,90764,93487,99577,102564,105641,108810,112074],
            [90324,93034,95825,102066,105128,108282,111530,114876],
            [92582,95359,98220,104618,107756,110989,114319,117748],
            [94897,97743,100676,107233,110450,113764,117176,120691],
            [97269,100187,103193,109914,113211,116608,120106,123709],
            [99701,102692,105772,112662,116042,119523,123109,126801],
            [102193,105259,108417,115478,118943,122511,126186,129971],  # exp=24 (step 25)
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": (
                "Max 10 years experience credit at hire. "
                "NBCT: automatic horizontal column move (for teachers at max column, equivalent stipend provided). "
                "Professional Growth Units (district-internal) also count toward lane advancement. "
                "Athletics/Clubs stipends based on $1,120 base unit."
            ),
            "stipends": {},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years).",
            "lane_advancement_note": "Standard 15-credit lane increments plus BVSD Professional Growth Units.",
        },
    },

    # ── 9. Poudre School District ─────────────────────────────────────────
    {
        "district_name": "Poudre School District",
        "school_year": "2023-2024",
        "schedule": s(STD_8_LANES, [
            [50000,51250,52531,55500,56888,58310,59767,61262],   # exp=0 (step 1)
            [51000,52275,53582,56610,58025,59476,60963,62487],
            [52020,53321,54653,57742,59186,60665,62182,63737],
            [53060,54387,55746,58897,60369,61879,63425,65011],
            [54122,55475,56861,60075,61577,63116,64694,66312],
            [55204,56584,57998,61277,62808,64379,65988,67638],
            [56308,57716,59158,62502,64065,65666,67308,68991],
            [57434,58870,60342,63752,65346,66979,68654,70370],
            [58583,60048,61548,65027,66653,68319,70027,71778],
            [59755,61249,62779,66328,67986,69685,71427,73213],
            [60950,62473,64035,67654,69346,71079,72856,74678],  # exp=10 (max entry)
            [62169,63723,65316,69007,70733,72501,74313,76171],
            [63412,64997,66622,70387,72147,73951,75799,77695],
            [64680,66297,67954,71795,73590,75430,77315,79248],
            [65974,67623,69313,73231,75062,76938,78862,80833],
            [67293,68976,70700,74696,76563,78477,80439,82450],
            [68639,70355,72114,76189,78094,80047,82048,84099],
            [70012,71762,73556,77713,79656,81647,83689,85781],
            [71412,73197,75027,79267,81249,83280,85362,87497],
            [72841,74661,76528,80853,82874,84946,87070,89247],
            [74297,76155,78058,82470,84532,86645,88811,91031],
            [75783,77678,79620,84119,86222,88378,90587,92852],
            [77299,79231,81212,85802,87947,90145,92399,94709],
            [78845,80816,82836,87518,89706,91948,94247,96603],
            [80422,82432,84493,89268,91500,93787,96132,98535],
            [82030,84081,86183,91053,93330,95663,98054,100506],  # exp=25 (step 26)
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": "Max 10 years experience credit at hire. NBCT stipend: $2,000/year. PhD/Ed.D. stipend: $1,500/year. Work year: 188 days.",
            "stipends": {"nbct": 2000, "phd": 1500},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years).",
            "lane_advancement_note": "Standard 15-credit lane increments. 26-step schedule.",
        },
    },

    # ── 10. Academy District 20 ───────────────────────────────────────────
    {
        "district_name": "Academy District 20",
        "school_year": "2023-2024",
        "schedule": s(STD_8_LANES, [
            [48000,49200,50430,53760,55104,56482,57894,59341],   # exp=0 (step 1)
            [48960,50184,51439,54835,56206,57611,59052,60528],
            [49939,51188,52467,55932,57330,58764,60233,61739],
            [50938,52211,53517,57051,58477,59939,61437,62973],
            [51957,53256,54587,58192,59646,61138,62666,64233],
            [52996,54321,55679,59355,60839,62360,63919,65517],
            [54056,55407,56792,60543,62056,63608,65198,66828],
            [55137,56515,57928,61753,63297,64880,66502,68164],
            [56240,57646,59087,62989,64563,66177,67832,69528],
            [57364,58798,60268,64248,65854,67501,69188,70918],
            [58512,59974,61474,65533,67171,68851,70572,72337],  # exp=10 (max entry)
            [59682,61174,62703,66844,68515,70228,71984,73783],
            [60876,62397,63957,68181,69885,71632,73423,75259],
            [62093,63645,65236,69544,71283,73065,74892,76764],
            [63335,64918,66541,70935,72708,74526,76390,78300],
            [64602,66216,67872,72354,74162,76017,77917,79865],
            [65894,67541,69229,73801,75646,77537,79476,81463],
            [67212,68892,70614,75277,77158,79088,81065,83092],
            [68556,70269,72026,76783,78702,80670,82686,84754],
            [69927,71675,73467,78318,80276,82283,84340,86449],  # exp=19 (step 20)
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": "Max 10 years experience credit at hire. NBCT stipend: $2,000/year.",
            "stipends": {"nbct": 2000},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years).",
            "lane_advancement_note": "Standard 15-credit lane increments.",
        },
    },

    # ── 11. Mesa County Valley District 51 ───────────────────────────────
    # NOTE: 2023-24 Mesa has 8 lanes including BA+45 intermediate; no PhD column
    {
        "district_name": "Mesa County Valley District 51",
        "school_year": "2023-2024",
        "schedule": s(MESA_LANES_2324, [
            [45000,46125,47278,48460,50882,52154,53458,54795],   # exp=0 (step 1)
            [45900,47048,48224,49429,51900,53197,54527,55891],
            [46818,47988,49188,50418,52938,54261,55618,57008],
            [47754,48948,50172,51426,53996,55346,56730,58149],
            [48709,49927,51175,52455,55076,56453,57865,59311],
            [49684,50926,52199,53504,56178,57582,59022,60498],
            [50677,51944,53243,54574,57301,58734,60202,61708],
            [51691,52983,54308,55665,58447,59908,61407,62942],
            [52725,54043,55394,56779,59616,61107,62635,64201],
            [53779,55124,56502,57914,60809,62329,63887,65485],  # exp=9 (max entry)
            [54855,56226,57632,59073,62025,63575,65165,66794],
            [55952,57351,58784,60254,63265,64847,66468,68130],
            [57071,58498,59960,61459,64531,66144,67798,69493],
            [58212,59668,61159,62688,65821,67467,69154,70883],
            [59377,60861,62382,63942,67138,68816,70537,72300],
            [60564,62078,63630,65221,68480,70192,71947,73746],
            [61775,63320,64902,66525,69850,71596,73386,75221],
            [63011,64586,66201,67856,71247,73028,74854,76726],
            [64271,65878,67525,69213,72672,74489,76351,78260],
            [65557,67196,68875,70597,74125,75978,77878,79825],  # exp=19 (step 20)
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": "Max 10 years experience at hire. NBCT: immediate horizontal lane jump (equiv. ~30 credits). No PhD column in 2023-24.",
            "stipends": {},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years).",
            "lane_advancement_note": "8-lane structure: BA through MA+45 with BA+45 intermediate. No PhD column.",
        },
    },

    # ── 12. Falcon School District 49 ────────────────────────────────────
    # NOTE: 2023-24 Falcon has 8 standard lanes; 10-step performance schedule
    {
        "district_name": "Falcon School District 49",
        "school_year": "2023-2024",
        "schedule": s(STD_8_LANES, [
            [44500,45613,46753,49840,51086,52363,53672,55014],   # exp=0 (step 1)
            [45390,46525,47688,50837,52108,53410,54745,56114],
            [46298,47455,48642,51854,53150,54479,55840,57237],
            [47224,48404,49615,52891,54213,55568,56957,58381],
            [48168,49372,50607,53948,55297,56679,58096,59549],
            [49132,50360,51619,55027,56403,57813,59258,60740],
            [50114,51367,52652,56128,57531,58969,60443,61955],
            [51117,52394,53705,57251,58682,60149,61652,63194],
            [52139,53442,54779,58396,59855,61352,62885,64458],
            [53182,54511,55874,59564,61053,62579,64143,65747],  # exp=9 (step 10)
        ]),
        "rules": {
            "max_entry_experience": 9,
            "notes": "10-step performance-based schedule. NBCT stipend: ~$1,500/year. Progression not automatic.",
            "stipends": {"nbct": 1500},
            "placement_guarantee": "New hires placed based on experience; max Step 10.",
            "lane_advancement_note": "Standard BA through MA+60 lanes.",
        },
    },

    # ── 13. Greeley-Evans School District 6 ──────────────────────────────
    {
        "district_name": "Greeley-Evans District 6",
        "school_year": "2023-2024",
        "schedule": s(STD_8_LANES, [
            [48500,49713,50955,53835,55181,56561,57975,59424],   # exp=0 (step 1)
            [49470,50707,51974,54912,56285,57692,59134,60613],
            [50459,51721,53014,56010,57410,58846,60317,61825],
            [51469,52755,54074,57130,58558,60023,61523,63061],
            [52498,53810,55156,58273,59730,61223,62754,64323],
            [53548,54887,56259,59438,60924,62448,64009,65609],
            [54619,55984,57384,60627,62143,63697,65289,66921],
            [55711,57104,58531,61839,63386,64971,66595,68260],
            [56825,58246,59702,63076,64653,66270,67927,69625],
            [57962,59411,60896,64338,65946,67596,69285,71017],
            [59121,60599,62114,65624,67265,68947,70671,72438],  # exp=10 (max entry)
            [60303,61811,63356,66937,68611,70326,72084,73887],
            [61509,63047,64623,68276,69983,71733,73526,75364],
            [62740,64308,65916,69641,71383,73168,74997,76871],
            [63994,65594,67234,71034,72810,74631,76497,78409],
            [65274,66906,68579,72455,74266,76124,78027,79977],
            [66580,68244,69950,73904,75752,77646,79587,81577],
            [67911,69609,71349,75382,77267,79199,81179,83208],
            [69269,71001,72776,76890,78812,80783,82803,84872],
            [70660,72427,74237,78433,80394,82404,84464,86575],  # exp=19 (step 20)
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": "Max 10 years experience at hire (Step 11). NBCT stipend: $2,000/year. Transcripts and VOE due within 60 days.",
            "stipends": {"nbct": 2000},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years).",
            "lane_advancement_note": "Standard 15-credit lane increments.",
        },
    },

    # ── 14. Colorado Springs District 11 ──────────────────────────────────
    {
        "district_name": "Colorado Springs District 11",
        "school_year": "2023-2024",
        "schedule": s(D11_LANES, [
            [47000,48175,49379,50614,53145,54473,55835,57231,58662],   # exp=0 (level 1)
            [47940,49139,50367,51626,54207,55563,56952,58376,59835],
            [48899,50121,51374,52659,55292,56674,58091,59543,61032],
            [49877,51124,52402,53712,56397,57807,59253,60734,62252],
            [50874,52146,53450,54786,57525,58963,60438,61949,63497],
            [51892,53189,54519,55882,58676,60143,61647,63188,64767],
            [52930,54253,55609,57000,59850,61346,62880,64452,66063],
            [53988,55338,56721,58139,61047,62572,64137,65741,67384],
            [55068,56445,57856,59302,62267,63824,65420,67055,68732],
            [56169,57574,59013,60488,63513,65100,66728,68396,70106],
            [57293,58725,60193,61698,64783,66402,68063,69764,71508],
            [58438,59900,61397,62932,66079,67730,69424,71160,72938],
            [59607,61098,62625,64191,67400,69085,70812,72583,74397],  # exp=12 (max entry)
            [60799,62320,63877,65475,68748,70467,72229,74035,75885],
            [62015,63566,65155,66784,70123,71876,73673,75515,77403],
            [63255,64837,66458,68120,71526,73313,75147,77025,78951],
            [64520,66134,67787,69482,72956,74780,76650,78566,80530],
            [65811,67457,69143,70872,74415,76275,78183,80137,82141],
            [67127,68806,70526,72289,75903,77801,79746,81740,83784],
            [68485,70198,71953,73751,77439,79375,81359,83393,85478],  # exp=19 (level 20)
        ]),
        "rules": {
            "max_entry_experience": 12,
            "notes": (
                "Max 12 years experience at hire (Level 13). "
                "NBCT: immediate full horizontal lane jump (no flat stipend). "
                "Bilingual/center-based SpEd: $250/month specialty pay ($3,000/year)."
            ),
            "stipends": {"nbct": 0, "bilingual": 3000},
            "placement_guarantee": "New hires placed at Level 13 maximum (12 years).",
            "lane_advancement_note": "9-lane structure: BA through MA+60/PhD with BA+45 intermediate.",
        },
    },

    # ── 15. Pueblo City Schools D60 ───────────────────────────────────────
    {
        "district_name": "Pueblo City Schools D60",
        "school_year": "2023-2024",
        "schedule": s(PUEBLO_LANES, [
            [45200,46104,47026,47967,50365,51373,52400,53448,54517],   # exp=0 (step 1)
            [46104,47026,47967,48926,51373,52400,53448,54517,55607],
            [47026,47967,48926,49905,52400,53448,54517,55607,56719],
            [47967,48926,49905,50903,53448,54517,55607,56719,57853],
            [48926,49905,50903,51921,54517,55607,56719,57853,59011],
            [49905,50903,51921,52959,55607,56719,57853,59011,60191],
            [50903,51921,52959,54018,56719,57853,59011,60191,61395],
            [51921,52959,54018,55099,57853,59011,60191,61395,62623],
            [52959,54018,55099,56201,59011,60191,61395,62623,63875],
            [54018,55099,56201,57325,60191,61395,62623,63875,65153],
            [55099,56201,57325,58471,61395,62623,63875,65153,66456],  # exp=10 (max entry)
            [56201,57325,58471,59641,62623,63875,65153,66456,67785],
            [57325,58471,59641,60833,63875,65153,66456,67785,69141],
            [58471,59641,60833,62050,65153,66456,67785,69141,70523],
            [59641,60833,62050,63291,66456,67785,69141,70523,71934],
            [60833,62050,63291,64557,67785,69141,70523,71934,73372],
            [62050,63291,64557,65848,69141,70523,71934,73372,74839],
            [63291,64557,65848,67165,70523,71934,73372,74839,76336],
            [64557,65848,67165,68509,71934,73372,74839,76336,77863],
            [65851,67168,68511,69882,73373,74841,76337,77864,79421],  # exp=19 (step 20)
        ]),
        "rules": {
            "max_entry_experience": 10,
            "notes": (
                "Max 10 years experience at hire (Step 11). "
                "NBCT stipend: $1,500/year. "
                "SpEd sign-on bonus: up to $5,000. "
                "PhD stipend built into final column."
            ),
            "stipends": {"nbct": 1500},
            "placement_guarantee": "New hires placed at Step 11 maximum (10 years).",
            "lane_advancement_note": "9-lane structure: BA through PhD with BA+45 and MA+45 intermediate lanes.",
        },
    },
]


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------

ALL_SCHEDULES = SCHEDULES_2526 + SCHEDULES_2425 + SCHEDULES_2324

# Optionally filter to one year
if YEAR_FILTER:
    ALL_SCHEDULES = [e for e in ALL_SCHEDULES if e["school_year"] == YEAR_FILTER]
    print(f"Filtered to year: {YEAR_FILTER} ({len(ALL_SCHEDULES)} entries)")

districts = sorted({e["district_name"] for e in ALL_SCHEDULES})

print(f"\n=== OneBoard Colorado Salary Import ===")
print(f"Target: {BASE_URL}")
print(f"Schedules to import: {len(ALL_SCHEDULES)} ({len(districts)} districts)")
print()
print("Importing schedules (replace_salary_schedule handles per-year upsert)...")
ok = 0
errors = 0
for entry in ALL_SCHEDULES:
    try:
        upload(entry)
        ok += 1
    except Exception as exc:
        print(f"  ✗ {entry['district_name']} {entry['school_year']}: {exc}")
        errors += 1

print()
print(f"Done. {ok} imported, {errors} errors.")
if errors:
    sys.exit(1)

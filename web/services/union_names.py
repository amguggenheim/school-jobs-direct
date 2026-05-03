"""Mapping from district name → official local teachers' association name.

Used by the Comp Lab memo renderer when ``view='union'`` so the
"Prepared for" header reads with the correct local affiliate (e.g.
"Cherry Creek Education Association" rather than the district name).

Names verified against each local's public-facing site / CEA affiliate
list. Multiple registry spellings (e.g. "Cherry Creek School District"
vs. "Cherry Creek Schools") are listed as separate keys mapping to the
same association rather than relying on normalization, because the
mapping is small enough that explicitness is cheaper than another alias
table.
"""
from __future__ import annotations


UNION_NAMES: dict[str, str] = {
    # Front Range / Denver metro
    "Cherry Creek School District":     "Cherry Creek Education Association",
    "Cherry Creek Schools":             "Cherry Creek Education Association",
    "Denver Public Schools":            "Denver Classroom Teachers Association",
    "Jefferson County Public Schools":  "Jefferson County Education Association",
    "Boulder Valley SD":                "Boulder Valley Education Association",
    "Boulder Valley School District":   "Boulder Valley Education Association",
    "Poudre School District":           "Poudre Education Association",
    "Adams 12 Five Star Schools":       "Adams 12 Education Association",
    "St. Vrain Valley SD":              "St. Vrain Valley Education Association",
    "St. Vrain Valley Schools":         "St. Vrain Valley Education Association",
    "Mapleton Public Schools":          "Mapleton Education Association",
    "Aurora Public Schools":            "Aurora Education Association",
    "Greeley-Evans School District 6":  "Greeley Education Association",
    "Littleton Public Schools":         "Littleton Education Association",
    "Thompson School District":         "Thompson Education Association",
    "Colorado Springs District 11":     "Colorado Springs Education Association",
    "Eagle County Schools":             "Eagle County Education Association",
    "Westminster Public Schools":       "Westminster Education Association",
    "Sheridan SD 2":                    "Sheridan Education Association",
    "Falcon SD 49":                     "Falcon Education Association",
    "Brighton 27J":                     "Brighton 27J Education Association",
    "Englewood Schools":                "Englewood Education Association",
}


def union_for(district: str) -> str:
    """Return the local union name for a district, or a sensible fallback.

    Falls back to ``"<district> teachers"`` when the district is not in the
    explicit map. The fallback is intentionally generic (rather than guessing
    a specific association) so the memo never claims an affiliation that may
    not exist (some non-union districts have no formal CBA partner).
    """
    if not district:
        return "teachers"
    if district in UNION_NAMES:
        return UNION_NAMES[district]
    return f"{district} teachers"

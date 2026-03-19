"""Salary lane/district name aliases extracted from web/app.py.

Pure functions — no database or app dependencies.
"""
from __future__ import annotations

import re

# Known alternate/legal names that Gemini may extract → canonical district names.
# Add entries here whenever a PDF uses a name that doesn't substring-match the DB name.
_SALARY_NAME_ALIASES: dict[str, str] = {
    # DPS official legal name on CBAs
    "school district no. 1 in the city and county of denver, state of colorado": "Denver Public Schools",
    "school district no. 1, city and county of denver": "Denver Public Schools",
    "denver public schools district no. 1": "Denver Public Schools",
    # St Vrain — Gemini returns all-caps; filename sometimes missing dash separator
    "st vrain valley schools": "St Vrain Valley Schools",
    "st. vrain valley schools": "St Vrain Valley Schools",
    "saint vrain valley schools": "St Vrain Valley Schools",
    # Douglas County
    "douglas county school district": "Douglas County SD",
    "douglas county schools": "Douglas County SD",
    "douglas county school district re-1": "Douglas County SD",
    "douglas county re-1": "Douglas County SD",
    # Eagle County
    "eagle county school district": "Eagle County Schools RE-50J",
    "eagle county schools": "Eagle County Schools RE-50J",
    "eagle county sd": "Eagle County Schools RE-50J",
    "eagle county school district re-50j": "Eagle County Schools RE-50J",
    "eagle county re-50j": "Eagle County Schools RE-50J",
    "eagle county schools re-52j": "Eagle County Schools RE-50J",
    "eagle county re-52j": "Eagle County Schools RE-50J",
    # Montrose County
    "montrose county school district re-1j": "Montrose County SD RE-1J",
    "montrose county schools re-1j": "Montrose County SD RE-1J",
    "montrose county school district": "Montrose County SD RE-1J",
    "montrose county schools": "Montrose County SD RE-1J",
    # St Vrain variants
    "st vrain school district": "St Vrain Valley Schools",
    "st. vrain valley school district": "St Vrain Valley Schools",
    "st vrain valley sd": "St Vrain Valley Schools",
    # Greeley-Evans
    "greeley school district 6": "Greeley-Evans District 6",
    "greeley-evans sd 6": "Greeley-Evans District 6",
    "greeley-evans school district 6": "Greeley-Evans District 6",
    "weld county school district 6": "Greeley-Evans District 6",
    # Adams 12
    "adams 12 five star schools": "Adams 12 Five Star",
    "adams 12": "Adams 12 Five Star",
    "adams twelve five star schools": "Adams 12 Five Star",
    # Pueblo City
    "pueblo school district n. 60": "Pueblo City Schools D60",
    "pueblo school district no. 60": "Pueblo City Schools D60",
    "pueblo city school district 60": "Pueblo City Schools D60",
    "pueblo city schools": "Pueblo City Schools D60",
    # Pueblo County
    "pueblo county school district 70": "Pueblo County SD 70",
    "pueblo county district 70": "Pueblo County SD 70",
    "pueblo county schools": "Pueblo County SD 70",
    # Boulder Valley
    "boulder valley school district": "Boulder Valley SD",
    "boulder valley schools": "Boulder Valley SD",
    # Cherry Creek
    "cherry creek school district": "Cherry Creek Schools",
    "cherry creek school district no. 5": "Cherry Creek Schools",
    "cherry creek school district 5": "Cherry Creek Schools",
    # Mesa County
    "mesa county valley district 51": "Mesa County Valley SD 51",
    "mesa county valley school district 51": "Mesa County Valley SD 51",
    "mesa county schools": "Mesa County Valley SD 51",
    # Thompson
    "thompson school district r2-j": "Thompson School District",
    "thompson school district r-2j": "Thompson School District",
    # Poudre
    "poudre school district r-1": "Poudre School District",
    "poudre r-1": "Poudre School District",
    # Mapleton
    "mapleton public schools": "Mapleton Public Schools",
    "mapleton school district 1": "Mapleton Public Schools",
    # Colorado Springs D11
    "colorado springs school district 11": "Colorado Springs District 11",
    "colorado springs d11": "Colorado Springs District 11",
    # Academy D20
    "academy school district 20": "Academy SD 20",
    "academy district 20": "Academy SD 20",
    # Falcon D49
    "falcon school district 49": "El Paso County School District 49",
    "falcon d49": "El Paso County School District 49",
    "el paso county sd 49": "El Paso County School District 49",
    # Harrison D2
    "harrison school district 2": "Harrison SD 2",
    "harrison district 2": "Harrison SD 2",
    "harrison school district two": "Harrison SD 2",
    # Widefield D3
    "widefield school district 3": "Widefield SD 3",
    "widefield district 3": "Widefield SD 3",
    # Lewis-Palmer D38
    "lewis-palmer school district 38": "Lewis-Palmer SD 38",
    "lewis palmer school district 38": "Lewis-Palmer SD 38",
    "lewis-palmer d38": "Lewis-Palmer SD 38",
    "lewis palmer district 38": "Lewis-Palmer SD 38",
    # Woodland Park RE-2
    "woodland park school district re-2": "Woodland Park RE-2",
    "woodland park re2": "Woodland Park RE-2",
    "woodland park sd": "Woodland Park RE-2",
    # Fountain-Fort Carson D8
    "fountain-fort carson school district 8": "Fountain-Fort Carson SD 8",
    "fountain fort carson school district 8": "Fountain-Fort Carson SD 8",
    "fountain-fort carson d8": "Fountain-Fort Carson SD 8",
    "ffc8": "Fountain-Fort Carson SD 8",
    # Sheridan D2
    "sheridan school district": "Sheridan SD 2",
    "sheridan school district 2": "Sheridan SD 2",
    "sheridan d2": "Sheridan SD 2",
    # Weld RE-4
    "weld county school district re-4": "Weld County SD RE-4",
    "weld re-4": "Weld County SD RE-4",
    "weld re4": "Weld County SD RE-4",
    "windsor school district": "Weld County SD RE-4",
}

# Lane name aliases: maps common PDF variants → canonical lane names.
# Keys are lowercase/stripped. Spacing/no-plus variants (e.g. "ba30", "ba + 30")
# are normalised to their canonical form (e.g. "BA+30"). Truly unrecognised
# strings pass through unchanged so the human cleaner can decide.
_LANE_ALIASES: dict[str, str] = {
    # BA variants
    "b": "BA", "ba/bs": "BA", "bs": "BA", "bach": "BA",
    "bachelor": "BA", "bachelors": "BA", "bachelor's": "BA",
    "bachelor of arts": "BA", "bachelor of science": "BA",
    "ba+0": "BA", "bs+0": "BA",
    # BA+N variants (spacing / no-plus forms)
    "ba12": "BA+12", "bs+12": "BA+12", "ba + 12": "BA+12",
    "ba15": "BA+15", "bs+15": "BA+15", "ba + 15": "BA+15",
    "ba18": "BA+18", "bs+18": "BA+18", "ba + 18": "BA+18",
    "ba24": "BA+24", "bs+24": "BA+24", "ba + 24": "BA+24",
    "ba27": "BA+27", "bs+27": "BA+27", "ba + 27": "BA+27",
    "ba30": "BA+30", "bs+30": "BA+30", "ba + 30": "BA+30",
    "ba36": "BA+36", "bs+36": "BA+36", "ba + 36": "BA+36",
    "ba45": "BA+45", "bs+45": "BA+45", "ba + 45": "BA+45",
    "ba60": "BA+60", "bs+60": "BA+60", "ba + 60": "BA+60",
    "ba90": "BA+90", "bs+90": "BA+90", "ba + 90": "BA+90",
    # MA variants
    "m": "MA", "ma/ms": "MA", "ms": "MA",
    "med": "MA", "m.ed": "MA", "m.ed.": "MA",
    "mast": "MA", "masters": "MA", "master's": "MA",
    "master of arts": "MA", "master of science": "MA",
    "master of education": "MA",
    "ma+0": "MA", "ms+0": "MA",
    # MA+N variants (spacing / no-plus forms)
    "ma15": "MA+15", "ms+15": "MA+15", "ma + 15": "MA+15",
    "ma18": "MA+18", "ms+18": "MA+18", "ma + 18": "MA+18",
    "ma24": "MA+24", "ms+24": "MA+24", "ma + 24": "MA+24",
    "ma30": "MA+30", "ms+30": "MA+30", "ma + 30": "MA+30",
    "ma45": "MA+45", "ms+45": "MA+45", "ma + 45": "MA+45",
    "ma60": "MA+60", "ms+60": "MA+60", "ma + 60": "MA+60",
    "ma90": "MA+90", "ms+90": "MA+90", "ma + 90": "MA+90",
    # Doctoral variants
    "doc": "DOC", "doctorate": "DOC", "doctor": "DOC", "doctoral": "DOC",
    "ph.d.": "PhD", "ph.d": "PhD",
    "ed.d.": "EdD", "ed.d": "EdD",
    "ed.s.": "EdS", "ed.s": "EdS", "eds": "EdS",
    "specialist": "EdS", "education specialist": "EdS",
}


def _normalize_lane_name(lane: str) -> str:
    """Map a raw PDF lane name to the closest canonical calculator lane.

    Handles text aliases ('Bachelors' → 'BA'), spacing variants ('BA + 30' →
    'BA+30'), and no-plus compact forms ('BA140' → 'BA+140', 'MA80' → 'MA+80').
    """
    key = lane.strip().lower()
    if key in _LANE_ALIASES:
        return _LANE_ALIASES[key]
    # Compact no-plus form: "BA140", "MA80", etc. → "BA+140", "MA+80"
    m = re.match(r'^(BA|BS|MA|MS|PhD|EdD|EdS|DOC)(\d+)$', lane.strip(), re.IGNORECASE)
    if m:
        base = m.group(1).upper()
        base = {"BS": "BA", "MS": "MA"}.get(base, base)
        return f"{base}+{m.group(2)}"
    return lane.strip()

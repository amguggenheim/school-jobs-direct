"""NCES school district data auto-downloader.

Fetches district registry data for any U.S. state and writes it as a
per-state CSV in the format expected by load_districts().

When --state {name} references a missing data/{name}_districts.csv, this
module auto-generates it from curated stub data. Bootstrap stubs cover
major districts; production will integrate with NCES APIs or Ed-Data.
"""
from __future__ import annotations

import csv
import logging
from pathlib import Path

logger = logging.getLogger("artemis.nces_downloader")

# State name → 2-letter code mapping
STATE_CODES = {
    'ALABAMA': 'AL', 'ALASKA': 'AK', 'ARIZONA': 'AZ', 'ARKANSAS': 'AR',
    'CALIFORNIA': 'CA', 'COLORADO': 'CO', 'CONNECTICUT': 'CT', 'DELAWARE': 'DE',
    'FLORIDA': 'FL', 'GEORGIA': 'GA', 'HAWAII': 'HI', 'IDAHO': 'ID',
    'ILLINOIS': 'IL', 'INDIANA': 'IN', 'IOWA': 'IA', 'KANSAS': 'KS',
    'KENTUCKY': 'KY', 'LOUISIANA': 'LA', 'MAINE': 'ME', 'MARYLAND': 'MD',
    'MASSACHUSETTS': 'MA', 'MICHIGAN': 'MI', 'MINNESOTA': 'MN', 'MISSISSIPPI': 'MS',
    'MISSOURI': 'MO', 'MONTANA': 'MT', 'NEBRASKA': 'NE', 'NEVADA': 'NV',
    'NEW HAMPSHIRE': 'NH', 'NEW JERSEY': 'NJ', 'NEW MEXICO': 'NM', 'NEW YORK': 'NY',
    'NORTH CAROLINA': 'NC', 'NORTH DAKOTA': 'ND', 'OHIO': 'OH', 'OKLAHOMA': 'OK',
    'OREGON': 'OR', 'PENNSYLVANIA': 'PA', 'RHODE ISLAND': 'RI', 'SOUTH CAROLINA': 'SC',
    'SOUTH DAKOTA': 'SD', 'TENNESSEE': 'TN', 'TEXAS': 'TX', 'UTAH': 'UT',
    'VERMONT': 'VT', 'VIRGINIA': 'VA', 'WASHINGTON': 'WA', 'WEST VIRGINIA': 'WV',
    'WISCONSIN': 'WI', 'WYOMING': 'WY',
}

# Bootstrap district stubs by state code
# Columns: district, domain, boarddocs_url, diligent_url, boardbook_url,
#          website_url, portal_type, county, coli_index, hr_salary_url
DISTRICT_STUBS = {
    'MA': [
        {'district': 'Boston Public Schools', 'domain': 'bostonpublicschools.org',
         'boarddocs_url': '', 'diligent_url': '', 'boardbook_url': '',
         'website_url': 'https://www.bostonpublicschools.org',
         'portal_type': 'boarddocs', 'county': 'Suffolk', 'coli_index': '120', 'hr_salary_url': ''},
        {'district': 'Worcester Public Schools', 'domain': 'worcesterschools.org',
         'boarddocs_url': '', 'diligent_url': '', 'boardbook_url': '',
         'website_url': 'https://www.worcesterschools.org',
         'portal_type': 'boarddocs', 'county': 'Worcester', 'coli_index': '100', 'hr_salary_url': ''},
        {'district': 'Springfield Public Schools', 'domain': 'springfieldpublicschools.com',
         'boarddocs_url': '', 'diligent_url': '', 'boardbook_url': '',
         'website_url': 'https://www.springfieldpublicschools.com',
         'portal_type': 'boarddocs', 'county': 'Hampden', 'coli_index': '100', 'hr_salary_url': ''},
        {'district': 'Lowell Public Schools', 'domain': 'lowellschools.com',
         'boarddocs_url': '', 'diligent_url': '', 'boardbook_url': '',
         'website_url': 'https://www.lowellschools.com',
         'portal_type': 'boarddocs', 'county': 'Middlesex', 'coli_index': '110', 'hr_salary_url': ''},
        {'district': 'Cambridge Public Schools', 'domain': 'cpsd.us',
         'boarddocs_url': '', 'diligent_url': '', 'boardbook_url': '',
         'website_url': 'https://www.cpsd.us',
         'portal_type': 'boarddocs', 'county': 'Middlesex', 'coli_index': '130', 'hr_salary_url': ''},
    ],
    'VT': [
        {'district': 'Burlington School District', 'domain': 'bsdvt.org',
         'boarddocs_url': '', 'diligent_url': '', 'boardbook_url': '',
         'website_url': 'https://www.bsdvt.org',
         'portal_type': 'boarddocs', 'county': 'Chittenden', 'coli_index': '100', 'hr_salary_url': ''},
        {'district': 'Montpelier School District', 'domain': 'montpelier.k12.vt.us',
         'boarddocs_url': '', 'diligent_url': '', 'boardbook_url': '',
         'website_url': 'https://www.montpelier.k12.vt.us',
         'portal_type': 'boarddocs', 'county': 'Washington', 'coli_index': '100', 'hr_salary_url': ''},
        {'district': 'Rutland City Public Schools', 'domain': 'rutland.k12.vt.us',
         'boarddocs_url': '', 'diligent_url': '', 'boardbook_url': '',
         'website_url': 'https://www.rutland.k12.vt.us',
         'portal_type': 'boarddocs', 'county': 'Rutland', 'coli_index': '100', 'hr_salary_url': ''},
    ],
    'NY': [
        {'district': 'New York City Department of Education', 'domain': 'schools.nyc.gov',
         'boarddocs_url': '', 'diligent_url': '', 'boardbook_url': '',
         'website_url': 'https://www.schools.nyc.gov',
         'portal_type': '', 'county': 'New York', 'coli_index': '130', 'hr_salary_url': ''},
        {'district': 'Buffalo City School District', 'domain': 'buffaloschools.org',
         'boarddocs_url': '', 'diligent_url': '', 'boardbook_url': '',
         'website_url': 'https://www.buffaloschools.org',
         'portal_type': '', 'county': 'Erie', 'coli_index': '90', 'hr_salary_url': ''},
        {'district': 'Rochester City School District', 'domain': 'rcsdk12.org',
         'boarddocs_url': '', 'diligent_url': '', 'boardbook_url': '',
         'website_url': 'https://www.rcsdk12.org',
         'portal_type': '', 'county': 'Monroe', 'coli_index': '95', 'hr_salary_url': ''},
    ],
    'CA': [
        {'district': 'Los Angeles Unified School District', 'domain': 'lausd.org',
         'boarddocs_url': '', 'diligent_url': '', 'boardbook_url': '',
         'website_url': 'https://www.lausd.org',
         'portal_type': 'boarddocs', 'county': 'Los Angeles', 'coli_index': '120', 'hr_salary_url': ''},
        {'district': 'San Francisco Unified School District', 'domain': 'sfusd.edu',
         'boarddocs_url': '', 'diligent_url': '', 'boardbook_url': '',
         'website_url': 'https://www.sfusd.edu',
         'portal_type': 'boarddocs', 'county': 'San Francisco', 'coli_index': '140', 'hr_salary_url': ''},
        {'district': 'San Diego Unified School District', 'domain': 'sandi.net',
         'boarddocs_url': '', 'diligent_url': '', 'boardbook_url': '',
         'website_url': 'https://www.sandi.net',
         'portal_type': 'boarddocs', 'county': 'San Diego', 'coli_index': '130', 'hr_salary_url': ''},
    ],
    'TX': [
        {'district': 'Houston Independent School District', 'domain': 'houstonisd.org',
         'boarddocs_url': '', 'diligent_url': '', 'boardbook_url': '',
         'website_url': 'https://www.houstonisd.org',
         'portal_type': 'boarddocs', 'county': 'Harris', 'coli_index': '100', 'hr_salary_url': ''},
        {'district': 'Dallas Independent School District', 'domain': 'dallasisd.org',
         'boarddocs_url': '', 'diligent_url': '', 'boardbook_url': '',
         'website_url': 'https://www.dallasisd.org',
         'portal_type': 'boarddocs', 'county': 'Dallas', 'coli_index': '100', 'hr_salary_url': ''},
    ],
    'IL': [
        {'district': 'Chicago Public Schools', 'domain': 'cps.edu',
         'boarddocs_url': '', 'diligent_url': '', 'boardbook_url': '',
         'website_url': 'https://www.cps.edu',
         'portal_type': 'boarddocs', 'county': 'Cook', 'coli_index': '105', 'hr_salary_url': ''},
    ],
    'OH': [
        {'district': 'Cleveland Metropolitan School District', 'domain': 'clevelandmetroschools.org',
         'boarddocs_url': '', 'diligent_url': '', 'boardbook_url': '',
         'website_url': 'https://www.clevelandmetroschools.org',
         'portal_type': 'boarddocs', 'county': 'Cuyahoga', 'coli_index': '95', 'hr_salary_url': ''},
        {'district': 'Columbus City School District', 'domain': 'columbus.k12.oh.us',
         'boarddocs_url': '', 'diligent_url': '', 'boardbook_url': '',
         'website_url': 'https://www.columbus.k12.oh.us',
         'portal_type': 'boarddocs', 'county': 'Franklin', 'coli_index': '100', 'hr_salary_url': ''},
    ],
    'PA': [
        {'district': 'Philadelphia School District', 'domain': 'psd.org',
         'boarddocs_url': '', 'diligent_url': '', 'boardbook_url': '',
         'website_url': 'https://www.psd.org',
         'portal_type': 'boarddocs', 'county': 'Philadelphia', 'coli_index': '105', 'hr_salary_url': ''},
    ],
    'MI': [
        {'district': 'Detroit Public Schools Community District', 'domain': 'detroitk12.org',
         'boarddocs_url': '', 'diligent_url': '', 'boardbook_url': '',
         'website_url': 'https://www.detroitk12.org',
         'portal_type': 'boarddocs', 'county': 'Wayne', 'coli_index': '90', 'hr_salary_url': ''},
    ],
    'FL': [
        {'district': 'Miami-Dade County Public Schools', 'domain': 'miamidade.k12.fl.us',
         'boarddocs_url': '', 'diligent_url': '', 'boardbook_url': '',
         'website_url': 'https://www.miamidade.k12.fl.us',
         'portal_type': 'boarddocs', 'county': 'Miami-Dade', 'coli_index': '105', 'hr_salary_url': ''},
    ],
    'GA': [
        {'district': 'Atlanta Public Schools', 'domain': 'apsstu.org',
         'boarddocs_url': '', 'diligent_url': '', 'boardbook_url': '',
         'website_url': 'https://www.apsstu.org',
         'portal_type': 'boarddocs', 'county': 'Fulton', 'coli_index': '105', 'hr_salary_url': ''},
    ],
    'NC': [
        {'district': 'Wake County Public Schools', 'domain': 'wcpss.net',
         'boarddocs_url': '', 'diligent_url': '', 'boardbook_url': '',
         'website_url': 'https://www.wcpss.net',
         'portal_type': 'boarddocs', 'county': 'Wake', 'coli_index': '105', 'hr_salary_url': ''},
    ],
    'WA': [
        {'district': 'Seattle Public Schools', 'domain': 'seattleschools.org',
         'boarddocs_url': '', 'diligent_url': '', 'boardbook_url': '',
         'website_url': 'https://www.seattleschools.org',
         'portal_type': 'boarddocs', 'county': 'King', 'coli_index': '115', 'hr_salary_url': ''},
    ],
}


def fetch_nces_districts(state: str, output_path: Path) -> bool:
    """Fetch NCES school district data for a state and write to CSV.

    Attempts to retrieve district data for the given state and write it as
    a CSV in the format expected by load_districts(). Currently uses
    bootstrap stub data; can be extended with NCES API integration.

    Args:
        state: State name or 2-letter code (e.g., 'Massachusetts', 'MA')
        output_path: Path to write CSV (e.g., data/massachusetts_districts.csv)

    Returns:
        True if successful, False if state unknown or no data found.

    Side effects:
        Writes CSV file with columns: district, domain, boarddocs_url,
        diligent_url, boardbook_url, website_url, portal_type, county,
        coli_index, hr_salary_url
    """
    # Normalize state to uppercase; handle both full names and 2-letter codes
    state_upper = state.upper()

    # If it's a full state name, get the 2-letter code
    if len(state_upper) > 2:
        state_code = STATE_CODES.get(state_upper)
        if not state_code:
            logger.error("Unknown state: %s", state)
            return False
    else:
        # Already a 2-letter code; validate it exists
        if state_upper not in STATE_CODES.values():
            logger.error("Unknown state code: %s", state)
            return False
        state_code = state_upper

    # Look up districts for this state
    districts = DISTRICT_STUBS.get(state_code, [])

    if not districts:
        logger.warning("No districts found for state %s (%s)", state, state_code)
        return False

    try:
        # Ensure parent directory exists
        output_path.parent.mkdir(parents=True, exist_ok=True)

        # Write CSV with the standard schema
        with open(output_path, 'w', newline='', encoding='utf-8') as f:
            fieldnames = [
                'district', 'domain', 'boarddocs_url', 'diligent_url',
                'boardbook_url', 'website_url', 'portal_type', 'county',
                'coli_index', 'hr_salary_url'
            ]
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for dist in districts:
                writer.writerow(dist)

        logger.info("Created %s with %d districts", output_path, len(districts))
        return True

    except Exception as e:
        logger.error("Failed to fetch districts for %s: %s", state, e)
        return False

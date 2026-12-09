"""Remote-scope classifier: realistic location phrases from the sources we fetch."""
import json

import pytest

from src import config
from src.filter import classify_job, classify_location, home_from_profile

HOME = home_from_profile(config.profile())

CASES = [
    # --- worldwide
    ("Anywhere in the World", "worldwide"),
    ("Remote - Worldwide", "worldwide"),
    ("REMOTE (anywhere)", "worldwide"),
    ("Fully remote, work from anywhere", "worldwide"),
    ("Global / any timezone", "worldwide"),
    # --- emea / africa / europe timezones (Tunisia qualifies)
    ("Remote (EMEA)", "emea"),
    ("Europe, EMEA, Germany, European timezones", "europe_tz"),
    ("USA, EMEA", "emea"),
    ("Remote - Europe, Middle East & Africa", "emea"),
    ("Remote, Africa", "africa"),
    ("Remote (Tunisia, Morocco, Egypt)", "eligible"),
    ("Remote, CET ±3h", "europe_tz"),
    ("Remote within European time zones", "europe_tz"),
    ("Remote, UTC-1 to UTC+3", "europe_tz"),
    ("Anywhere, must overlap with CET business hours", "europe_tz"),
    # --- US only (incl. the HN patterns: REMOTE + (US) / US only / states on the same line)
    ("USA Only", "us_only"),
    ("Remote (US)", "us_only"),
    ("Acme | Senior Backend Engineer | REMOTE (US) | $180k", "us_only"),
    ("Acme | Fullstack Engineer | Remote, US only | Full-time", "us_only"),
    ("Acme | Data Engineer | REMOTE | CA, NY, TX, WA only | $160k", "us_only"),
    ("Acme | ML Engineer | Remote (California, Oregon, Washington) | Full-time", "us_only"),
    ("Acme | Platform Engineer | Remote or NYC Hybrid | $200k", "us_only"),
    ("REMOTE (US Citizenship Required)", "us_only"),
    ("Remote (US/Canada)", "us_only"),
    ("Remote - must be authorized to work in the United States", "us_only"),
    ("Remote (anywhere, EST hours)", "us_only"),
    ("Americas, LATAM, Canada, USA timezones", "us_only"),
    ("Remote, UTC-8 to UTC-4", "us_only"),
    ("Austin, TX | Remote", "us_only"),
    # --- country / region restricted (Tunisia excluded)
    ("Remote, France only", "country_restricted"),
    ("Remote (UK or EU)", "country_restricted"),
    ("REMOTE (EEA)", "country_restricted"),
    ("Europe", "country_restricted"),
    ("EU residents only", "country_restricted"),
    ("Remote - Germany", "country_restricted"),
    ("LATAM", "country_restricted"),
    ("Remote (Americas & Europe)", "country_restricted"),
    ("Canada", "country_restricted"),
    ("Remote (US or UK)", "country_restricted"),
    ("Remote, South Africa", "country_restricted"),
    ("Czechia", "country_restricted"),
    ("Oceania Only", "country_restricted"),
    # --- onsite / hybrid
    ("Hybrid (Chicago, IL)", "onsite"),
    ("ONSITE (Jersey City, NJ)", "onsite"),
    ("Amsterdam OR London | ONSITE | Full-time", "onsite"),
    ("Paris, hybrid 3 days/week in office", "onsite"),
    ("On-site in Berlin", "onsite"),
    # --- unknown
    ("Remote", "unknown"),
    ("", "unknown"),
    # --- all-caps HN words must not look like US state codes
    ("REMOTE OR ONSITE IN EUROPE", "country_restricted"),
    ("Join us | Backend Engineer | REMOTE (EMEA)", "emea"),
]


@pytest.mark.parametrize("text,expected", CASES)
def test_classify_location(text, expected):
    assert classify_location(text, HOME).scope == expected, classify_location(text, HOME).reason


def test_at_least_20_cases():
    assert len(CASES) >= 20


def test_hn_uses_full_first_line():
    job = {"source": "hn", "title": "Senior Backend Engineer", "location_text": "REMOTE",
           "extra": json.dumps({"first_line": "Acme | Senior Backend Engineer | REMOTE | US only | $180k"}),
           "description": ""}
    assert classify_job(job, HOME).scope == "us_only"


def test_title_location_tag():
    job = {"source": "jobicy", "title": "Senior Engineering Manager, Grafana Frontend | Ireland | Remote",
           "location_text": "Europe", "extra": "{}", "description": ""}
    assert classify_job(job, HOME).scope == "country_restricted"


def test_description_restriction_downgrades_worldwide():
    job = {"source": "wwr", "title": "Backend Engineer", "location_text": "Anywhere in the World",
           "extra": json.dumps({"region": "Anywhere in the World"}),
           "description": "Great team. You must be based in the United States to apply."}
    assert classify_job(job, HOME).scope == "us_only"


def test_description_can_resolve_unknown():
    job = {"source": "remoteok", "title": "Python Developer", "location_text": "Remote", "extra": "{}",
           "description": "We are a distributed team. Work from anywhere you like."}
    assert classify_job(job, HOME).scope == "worldwide"


def test_himalayas_structured_restrictions():
    base = {"source": "himalayas", "title": "Platform Engineer", "location_text": "", "description": ""}
    def h(countries, tzs):
        return classify_job({**base, "extra": json.dumps({"location_restrictions": countries,
                                                          "timezone_restrictions": tzs})}, HOME).scope
    assert h([], []) == "worldwide"
    assert h([], [-1, 0, 1, 2, 3]) == "europe_tz"
    assert h(["Germany", "France"], []) == "country_restricted"
    assert h(["Tunisia", "Egypt", "Germany"], [0, 1, 2]) == "eligible"
    assert h([], [-8, -7, -6, -5]) == "us_only"


def test_arbeitnow_remote_without_region_is_country_restricted():
    job = {"source": "arbeitnow", "title": "Backend Developer", "location_text": "Remote", "extra": "{}",
           "description": "Wir suchen..."}
    assert classify_job(job, HOME).scope == "country_restricted"


def test_wwr_country_list_restricts():
    job = {"source": "wwr", "title": "Backend Engineer", "location_text": "Anywhere in the World",
           "extra": json.dumps({"region": "Anywhere in the World", "country": "\U0001F1EE\U0001F1F3 India"}),
           "description": ""}
    assert classify_job(job, HOME).scope == "country_restricted"

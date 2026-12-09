from datetime import datetime, timezone

from src.sources.base import (build_role_terms, domain_from_url, extract_emails, html_to_text, build_exclude_rx, is_relevant_job,
                              norm_company, norm_period, norm_title, normalize_employment_type, parse_dt)
from src.sources.hn import parse_first_line
from src.sources.himalayas import location_text

from src import config
PROFILE = config.profile()
TERMS = build_role_terms(PROFILE)
EXCL = build_exclude_rx(PROFILE)


# ---------------- email extraction (published only)

def test_extract_plain_and_mailto():
    html = '<p>Apply: <a href="mailto:Jobs@Acme.io">here</a> or write to hr@acme.io.</p>'
    assert extract_emails(html) == ["hr@acme.io", "jobs@acme.io"]


def test_extract_bracket_obfuscated():
    assert extract_emails("reach me: jane [at] startup [dot] dev") == ["jane@startup.dev"]
    assert extract_emails("careers (at) foo (dot) com") == ["careers@foo.com"]


def test_extract_does_not_invent_from_prose():
    # 'at' / 'dot' in normal prose must not produce an address
    assert extract_emails("We meet at acme dot com headquarters") == []
    assert extract_emails("Contact Jane Doe at Acme, acme.com") == []


def test_extract_skips_images_and_placeholders():
    assert extract_emails("logo@2x.png you@example.com name@domain.com") == []


def test_extract_from_hn_paragraphs_not_glued():
    html = "Lyra | AI Engineer | REMOTE<p>Email tanmayi@lyraspace.co<p>website: lyraspace.co"
    assert extract_emails(html, html_to_text(html)) == ["tanmayi@lyraspace.co"]


# ---------------- domains

def test_domain_from_url_skips_ats_and_boards():
    assert domain_from_url("https://jobs.lever.co/acme/123") is None
    assert domain_from_url("https://boards.greenhouse.io/acme") is None
    assert domain_from_url("https://remoteok.com/remote-jobs/x") is None
    assert domain_from_url("https://www.acme.io/careers") == "acme.io"
    assert domain_from_url("https://careers.acme.com/jobs/1") == "acme.com"
    assert domain_from_url("mailto:x@acme.com") is None


# ---------------- normalization / dedupe keys

def test_norm_company_and_title():
    assert norm_company("Acme, Inc.") == norm_company("ACME Inc") == "acme"
    assert norm_company("Foo Labs GmbH") == "foo"
    assert norm_company("Distru (YC W19)") == "distru"
    assert norm_title("Senior Backend Engineer (m/w/d) - Remote") == norm_title("senior backend engineer")


def test_employment_type():
    assert normalize_employment_type("Full-Time") == "full_time"
    assert normalize_employment_type(["Contractor"]) == "contract"
    assert normalize_employment_type(["Unbefristeter arbeitsvertrag", "berufserfahren"]) == "full_time"
    assert normalize_employment_type("Freelance / B2B") == "contract"
    assert normalize_employment_type("") == "unknown"


def test_periods_and_dates():
    assert norm_period("yearly") == norm_period("annual") == "year"
    assert parse_dt(1795786372) == datetime.fromtimestamp(1795786372, tz=timezone.utc)
    assert parse_dt("Sat, 28 Nov 2026 06:01:53 +0000").day == 28
    assert parse_dt("2026-11-27T11:15:47-05:00").hour == 16


# ---------------- relevance

def test_software_relevance():
    assert is_relevant_job("Senior Full-Stack Developer", TERMS, EXCL)
    assert is_relevant_job("ML Engineer, Audio", TERMS, EXCL)
    assert is_relevant_job("Golang Backend Engineer", TERMS, EXCL)
    assert not is_relevant_job("Account Executive, EMEA", TERMS, EXCL)
    assert not is_relevant_job("Sales Engineer", TERMS, EXCL)
    assert not is_relevant_job("Content Marketing Manager", TERMS, EXCL)
    assert not is_relevant_job("HTML email designer", ["ml"])  # 'ml' must not match inside 'html'


# ---------------- HN first-line parsing

def test_hn_standard_line():
    p = parse_first_line("Opsfleet | AI Engineer (Agentic / GenAI) | REMOTE (EEA) | Full-time")
    assert p["company"] == "Opsfleet"
    assert p["title"].startswith("AI Engineer")
    assert "REMOTE (EEA)" in p["location_text"]


def test_hn_salary_and_url_in_company():
    p = parse_first_line("KSC Trading (https://ksctrading.com) | Senior Backend Software Engineer | Remote or NYC Hybrid | $200k")
    assert p["company"] == "KSC Trading"
    assert p["salary"] == "$200k"


def test_hn_location_first():
    p = parse_first_line("Cologne, Germany | UMH | Product Engineer | Full-time | 70k - 100k EUR")
    assert p["company"] == "UMH"
    assert p["title"] == "Product Engineer"


def test_hn_unstructured_line_rejected():
    assert parse_first_line("We are hiring engineers in Berlin, email me") is None


# ---------------- himalayas location text

def test_himalayas_location_text():
    assert location_text([], []) == "Anywhere (any timezone)"
    many = ["Tunisia"] + [f"C{i}" for i in range(40)]
    assert location_text(many, [0, 1, 2]) == "41 countries incl. Tunisia (UTC+0 to UTC+2)"
    assert location_text(["Germany", "France"], [1, 2]).startswith("Germany, France")

"""The same pipeline, three different people: a remote developer in Tunis (default fixture), an accountant who wants
on-site/hybrid work in Lyon, and a student in Toronto looking for internships."""
import json

from src import config
from src.drafts import about_text, internship_line, template_for
from src.filter import classify_location, compile_skills, evaluate, home_from_profile
from src.software_check import field_check, is_tech_field
from src.sources import source_enabled
from src.sources.himalayas import default_queries

SETTINGS = config.settings()


def _job(**kw):
    base = {"source": "remoteok", "title": "Accountant", "company": "Acme", "location_text": "Lyon, France",
            "description": "We use IFRS and SAP. Full-time position in our Lyon office.", "tags": "[]", "extra": "{}",
            "employment_type": "full_time", "salary_min": None, "salary_max": None, "salary_currency": None,
            "salary_period": None, "salary": None}
    return {**base, **kw}


def _ev(profile, **kw):
    return evaluate(_job(**kw), profile, SETTINGS, compile_skills(profile))


# ------------------------------------------------------------------ accountant, on-site/hybrid in Lyon

def test_accountant_onsite_in_own_city_is_kept(use_profile):
    p = use_profile("accountant_lyon")
    ev = _ev(p, location_text="On-site, Lyon, France")
    assert ev.status == "kept" and ev.scope == "local", (ev.scope, ev.drop_reason)
    assert {"IFRS", "SAP"} <= set(ev.matched_skills)


def test_accountant_hybrid_elsewhere_and_remote_are_dropped(use_profile):
    p = use_profile("accountant_lyon")
    assert _ev(p, location_text="Hybrid, Paris, France").status == "dropped"
    ev = _ev(p, location_text="Remote (worldwide)")
    assert ev.status == "dropped" and "on-site" in ev.drop_reason


def test_accountant_relevance_comes_from_profile(use_profile):
    p = use_profile("accountant_lyon")
    assert _ev(p, title="Senior Software Engineer", location_text="Lyon").drop_reason == "not a target role"
    assert _ev(p, title="Sales Accountant Manager", location_text="Lyon").drop_reason == "not a target role"
    assert _ev(p, title="Comptable", location_text="Lyon").status == "kept"


def test_accountant_pay_floor_from_profile(use_profile):
    p = use_profile("accountant_lyon")                      # floor 30,000 EUR/year = 2,500/month
    low = _ev(p, location_text="Lyon", salary_min=20000, salary_max=24000, salary_currency="EUR", salary_period="year")
    assert low.status == "dropped" and low.drop_reason.startswith("pay below")
    ok = _ev(p, location_text="Lyon", salary_min=36000, salary_max=40000, salary_currency="EUR", salary_period="year")
    assert ok.status == "kept"


def test_non_tech_field_turns_off_tech_sources_and_checks(use_profile):
    p = use_profile("accountant_lyon")
    assert not is_tech_field(p)
    assert not source_enabled({"enabled": True, "tech_only": True}, {})
    assert source_enabled({"enabled": True}, {})
    assert field_check({"name": "Acme Staffing Agency", "description": ""}, p).startswith("excluded industry")
    assert field_check({"name": "Fiduciaire Rhône", "description": "accounting firm"}, p) is None


def test_himalayas_queries_from_roles(use_profile):
    p = use_profile("accountant_lyon")
    assert default_queries(p)[:2] == ["accountant", "comptable"]


# ------------------------------------------------------------------ student in Toronto, internships only

def test_intern_keeps_only_internships(use_profile):
    p = use_profile("intern")
    kw = dict(location_text="Remote (US & Canada)", description="Python, SQL and pandas.")
    ev = _ev(p, title="Data Analyst Intern", **kw)
    assert ev.status == "kept" and "internship" in ev.flags, ev.drop_reason
    assert _ev(p, title="Data Analyst", **kw).drop_reason == "not an internship (you look for internships)"


def test_intern_location_rules_follow_home(use_profile):
    home = home_from_profile(use_profile("intern"))
    assert classify_location("Remote (US only)", home).scope != "us_only"      # Americas user: US hours are fine
    assert classify_location("Remote, Canada", home).scope == "eligible"
    assert classify_location("Hybrid, Toronto", home).scope == "local"
    assert classify_location("Remote (EMEA)", home).scope == "country_restricted"


def test_intern_email_lines(use_profile):
    p = use_profile("intern")
    line = internship_line(p)
    assert line.startswith("I'm studying a BSc in Computer Science at University of Example")
    assert "can start in May 2027 for 4 months" in line and "count toward my degree" in line
    assert about_text(p, None, True) == "a data internship with your team"
    assert about_text(p, "Data Analyst", True) == "the Data Analyst internship"
    assert template_for("job_initial", {"internship": True}) == "internship_job_initial"
    assert template_for("followup1", {"internship": True}) == "followup1"


# ------------------------------------------------------------------ default fixture (remote developer)

def test_developer_jobs_mode_drops_internships():
    p = config.profile()
    ev = _ev(p, title="Backend Developer Intern", location_text="Remote (worldwide)", description="Python")
    assert ev.drop_reason == "internship (you look for jobs)"


def test_internship_templates_only_use_known_variables():
    from src.drafts import load_template
    for name in ("internship_job_initial", "internship_cold_initial"):
        subject, body = load_template(name)
        assert subject and "{internship_line}" in body


def test_blank_template_profile_is_not_onboarded():
    import yaml
    blank = yaml.safe_load((config.CONFIG_DIR / "profile.yaml").read_text(encoding="utf-8"))
    assert blank["onboarded"] is False and blank["name"] == "" and blank["skills"] == {}
    assert json.dumps(blank).count("@") == 0               # no email address in the shipped profile

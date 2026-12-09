import json

from src import config
from src.filter import (compile_skills, contractor_ok, detect_seniority, evaluate, match_skills, monthly_eur,
                        needs_other_language, parse_salary_text, required_years, FX_TO_EUR_DEFAULT)

PROFILE = config.profile()
SETTINGS = config.settings()
SKILLS = compile_skills(PROFILE)


def m(text):
    return set(match_skills(text, SKILLS))


def test_only_confirmed_skills_and_no_kotlin():
    assert "Kotlin" not in m("Kotlin and Swift for Android")
    assert {"Python", "PostgreSQL", "Docker"} <= m("Python services on PostgreSQL, shipped with Docker")


def test_go_is_matched_only_in_tech_context():
    assert "Go" in m("Our backend is written in Go and TypeScript")
    assert "Go" in m("Golang microservices")
    assert "Go" in m("Python, Go, Rust")
    assert "Go" not in m("Ready to go the extra mile? Let's go!")
    assert "Go" not in m("Go to market strategy")


def test_c_is_matched_only_as_a_language():
    assert "C" in m("Experience with C/C++ is a plus")
    assert "C" in m("Languages: Python, C, SQL")
    assert "C" not in m("Series C startup with C-level exposure")
    assert "C" not in m("We use C# and C++")


def test_ambiguous_web_words():
    assert "React" in m("Frontend in React and Next.js")
    assert "React" not in m("You react quickly to incidents")
    assert "REST APIs" in m("Design RESTful APIs")
    assert "REST APIs" not in m("the rest of the team")
    assert "Express" not in m("Express interest by email")
    assert "Node.js" in m("Node.js backend")


def test_salary_text_parsing_and_floor():
    assert parse_salary_text("$150k - $180k") == (150000, 180000, "USD", "year")
    assert parse_salary_text("$23-34/hr") == (23, 34, "USD", "hour")
    assert parse_salary_text("70k - 100k EUR") == (70000, 100000, "EUR", "year")
    assert parse_salary_text("Equity") == (None, None, None, None)
    lo, hi = monthly_eur({"salary_min": 15, "salary_max": None, "salary_currency": "USD", "salary_period": "hour"},
                         FX_TO_EUR_DEFAULT)
    assert round(lo) == round(15 * 160 * 0.92)


def test_seniority_and_years():
    assert detect_seniority("Staff Backend Engineer", {}, []) == "lead+"
    assert detect_seniority("Tech Lead, Payments", {}, []) == "lead+"
    assert detect_seniority("Engineering Manager", {}, []) == "lead+"
    assert detect_seniority("Senior Full-Stack Developer", {}, []) == "senior"
    assert detect_seniority("Junior Python Developer", {}, []) == "junior"
    assert detect_seniority("Software Engineer (early stage startup)", {}, []) == "mid"
    assert required_years("You have 5+ years of professional experience") == 5
    assert required_years("3-5 years experience with React") == 3


def test_contractor_detection():
    assert contractor_ok({"employment_type": "contract", "description": ""})
    assert contractor_ok({"employment_type": "full_time", "description": "We hire via Deel as contractors."})
    assert not contractor_ok({"employment_type": "full_time", "description": "We build smart contracts for B2B SaaS."})


def test_other_language_required():
    assert needs_other_language("Fluent German (C1) required", "") == "german"
    assert needs_other_language("Sehr gute Deutschkenntnisse in Wort und Schrift", "") is not None
    assert needs_other_language("English and French are a plus", "") is None


def _job(**kw):
    base = {"source": "wwr", "title": "Full Stack Developer", "company": "Acme",
            "location_text": "Anywhere in the World", "extra": json.dumps({"region": "Anywhere in the World"}),
            "tags": "[]", "employment_type": "full_time", "salary": "", "salary_min": None, "salary_max": None,
            "salary_currency": None, "salary_period": None,
            "description": "We use React, TypeScript, Node.js and PostgreSQL. Contractors welcome."}
    base.update(kw)
    return base


def test_good_job_is_kept_with_reasons():
    ev = evaluate(_job(), PROFILE, SETTINGS, SKILLS)
    assert ev.status == "kept" and ev.scope == "worldwide"
    assert ev.score >= 70
    assert any(r.startswith("skills") for r in ev.reasons)


def test_senior_scores_lower_but_is_kept():
    junior = evaluate(_job(title="Junior Full Stack Developer"), PROFILE, SETTINGS, SKILLS)
    senior = evaluate(_job(title="Senior Full Stack Developer"), PROFILE, SETTINGS, SKILLS)
    assert senior.status == "kept" and senior.score < junior.score


def test_internship_and_non_software_dropped():
    assert detect_seniority("Développeur Backend Java [Stage PFE]", {}, []) == "intern"
    assert evaluate(_job(title="Backend Developer Intern"), PROFILE, SETTINGS, SKILLS).drop_reason.startswith("internship")
    assert evaluate(_job(title="Adjunct Instructor - Multiple Disciplines"), PROFILE, SETTINGS, SKILLS).drop_reason == "not a target role"


def test_adjacent_roles_are_software_and_scored_normally():
    from src.sources.base import build_exclude_rx, build_role_terms, is_relevant_job
    terms = build_role_terms(PROFILE)
    excl = build_exclude_rx(PROFILE)
    for t in ["QA Automation Engineer", "Test Automation Engineer (Python)", "Data Analyst", "BI Developer",
              "Power BI Analyst", "Technical Support Engineer", "Customer Support Engineer", "Solutions Engineer",
              "Integration Engineer", "IT Administrator", "Linux System Administrator", "Sysadmin", "IT Support Specialist"]:
        assert is_relevant_job(t, terms, excl, match_uppercase_it=True), t
        ev = evaluate(_job(title=t), PROFILE, SETTINGS, SKILLS)
        assert ev.status == "kept", (t, ev.drop_reason)
        assert any(r.startswith("role +8") for r in ev.reasons), (t, ev.reasons)
    assert not is_relevant_job("Make it happen: Account Executive", terms, excl, match_uppercase_it=True)
    assert not is_relevant_job("Customer Support Agent", terms, excl, match_uppercase_it=True)


def test_review_setting_off_drops_and_skips_file():
    restricted = dict(location_text="Remote, France only", extra=json.dumps({"region": "Remote, France only"}),
                      description="React and Node.js. Permanent position.")
    st = {**SETTINGS, "filter": {**SETTINGS["filter"], "review_country_restricted": False}}
    ev = evaluate(_job(**restricted), PROFILE, st, SKILLS)
    assert ev.status == "dropped" and "review disabled" in ev.drop_reason


def test_drops():
    assert evaluate(_job(title="Staff Engineer"), PROFILE, SETTINGS, SKILLS).status == "dropped"
    assert evaluate(_job(location_text="USA Only", extra=json.dumps({"region": "USA Only"})),
                    PROFILE, SETTINGS, SKILLS).status == "dropped"
    low_pay = _job(salary_min=500, salary_max=800, salary_currency="USD", salary_period="month")
    assert evaluate(low_pay, PROFILE, SETTINGS, SKILLS).drop_reason.startswith("pay below")


def test_country_restricted_kept_only_for_contractors():
    restricted = dict(location_text="Remote, France only", extra=json.dumps({"region": "Remote, France only"}))
    ev = evaluate(_job(**restricted), PROFILE, SETTINGS, SKILLS)
    assert ev.status == "kept" and "country_restricted_contractor" in ev.flags
    ev2 = evaluate(_job(**restricted, description="React and Node.js. Permanent position."), PROFILE, SETTINGS, SKILLS)
    assert ev2.status == "review"


def test_audio_bonus_and_french_flag():
    base = evaluate(_job(), PROFILE, SETTINGS, SKILLS)
    audio = evaluate(_job(company="SynthLabs", title="Full Stack Developer, Audio plugins",
                          description=_job()["description"] + " Our music app ships VST plugins. French is a plus."),
                     PROFILE, SETTINGS, SKILLS)
    assert "bonus" in audio.flags and "language:french" in audio.flags
    assert audio.score >= base.score

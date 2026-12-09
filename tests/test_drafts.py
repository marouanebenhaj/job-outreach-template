"""Phase 6: rule-based drafts."""
import json

import pytest

from src import companies as co, config, contacts as ct, db, drafts as dr
from src.filter import compile_skills

FOOTER = "If this isn't relevant, just reply and I won't follow up."


@pytest.fixture(scope="module")
def compiled():
    return compile_skills(config.profile())


# ------------------------------------------------------------------ templates

def test_real_templates_use_only_known_variables_and_end_with_opt_out():
    vals = {k: "x" for k in dr.ALLOWED_VARS}
    vals["opt_out"] = FOOTER
    for stage in dr.STAGES:
        subject, body = dr.render(stage, vals)
        assert subject and body.rstrip().endswith(FOOTER), stage
        assert dr.words(body) < 150


def test_unknown_variable_is_rejected(tmp_path):
    (tmp_path / "job_initial.txt").write_text("Subject: Hi {salary}\n\nBody {company}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="salary"):
        dr.load_template("job_initial", tmp_path)
    (tmp_path / "cold_initial.txt").write_text("No subject line\n\nBody\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Subject"):
        dr.load_template("cold_initial", tmp_path)


def test_empty_paragraphs_are_dropped(tmp_path):
    (tmp_path / "job_initial.txt").write_text("Subject: A {role}\n\nHi {company},\n\n{job_detail}\n\n"
                                              "{contractor_line} My CV is attached.\n\n{opt_out}\n", encoding="utf-8")
    subject, body = dr.render("job_initial", {"role": "Dev", "company": "Acme", "job_detail": "", "contractor_line": "",
                                              "opt_out": FOOTER}, tmp_path)
    assert subject == "A Dev"
    assert body == f"Hi Acme,\n\nMy CV is attached.\n\n{FOOTER}\n"


# ------------------------------------------------------------------ details, names, skills

@pytest.mark.parametrize("text,expected", [
    ("LaunchDarkly helps engineering teams ship software faster and more safely through feature management, "
     "experimentation, and AI delivery tooling.", "feature management"),
    ("Customer.io powers automated communication that people actually want to receive.", "automated communication"),
    ("Acme is an open-source developer platform that turns scripts into workflows, internal tools, and full-stack "
     "apps.", "the open-source developer platform"),
    ("Acme develops productivity tools and launcher software for macOS users.",
     "productivity tools and launcher software"),
    ("Acme is an AI therapy chat app that helps people feel heard.", "the AI therapy chat app"),
    ("We're building developer workflows for the age of AI agents.", "developer workflows"),
])
def test_work_area_is_the_short_core(text, expected):
    assert dr.work_area(text, ["Acme", "LaunchDarkly", "Customer.io"]) == expected


@pytest.mark.parametrize("text", [
    "Acme is an enterprise software development company in Ahmedabad, India.",     # describes itself
    "Acme is a big data consultancy specializing in scalable data platforms.",
    "Acme is a product studio building mobile apps and AI agents.",
    "Acme is a founder-led AI social media marketing and advertising company.",
    "Acme is a leading enterprise SaaS product for field trials.",                  # only generic words left
    "Acme is an online platform that joins IT professionals and companies.",
    "We provide verified Angular, React, Vue.js developers to modern businesses.",  # a tech list, not a product
    "Acme helps private practices bring modernized care to patients everywhere.",   # 'helps <people> <verb>'
    "Our mission is to help everybody take data-driven decisions.",                 # mission: no product area
    "AI agents write code. We're building them.",                                  # needs previous sentence
    "Acme is solving this with a concierge approach and a network of providers.",  # 'this'
    "Acme pays $120k-$150k plus equity to great engineers.",                        # pay: never used
    "You'll build our new billing platform with a great team.",                     # about the job, not the product
    "We empower our partners by providing a clear and cutting-edge process for creating software.",  # puffery mid-phrase
])
def test_work_area_rejects(text):
    assert dr.work_area(text, ["Acme"]) is None


def test_detail_line_patterns_and_length():
    assert dr.detail_line("feature management", "SQL") == \
        "Your work on feature management caught my attention, especially since you use SQL, which I work with daily."
    assert dr.detail_line("feature management", None) == "Your work on feature management caught my attention."
    long_area = "the project and task management application"
    assert dr.detail_line(long_area, "React Native") == f"Your work on {long_area} caught my attention."  # > ~20 words
    assert dr.detail_line(None, "Python") is None


def test_detail_skill_is_from_the_post_and_not_repeated(compiled):
    text = "We use Python, PostgreSQL, TypeScript and Git."
    cands = ["Python", "PostgreSQL", "TypeScript", "JavaScript", "Git"]
    assert dr.detail_skill(cands, ["Python", "TypeScript"], "", text, compiled) == "PostgreSQL"
    assert dr.detail_skill(cands, ["Python", "PostgreSQL"], "", text, compiled) == "TypeScript"
    assert dr.detail_skill(["Python", "Git"], ["Python"], "", text, compiled) is None      # Git never named
    assert dr.detail_skill(["JavaScript"], ["TypeScript"], "", "JavaScript", compiled) is None  # JS = TS
    generic = ["SQL", "Git", "Linux", "REST APIs", "Docker"]
    assert dr.detail_skill(generic, ["Python"], "", "SQL, Git, Linux, REST APIs, Docker", compiled) is None
    assert dr.detail_skill(["SQL", "PostgreSQL"], ["Python"], "", "SQL and PostgreSQL", compiled) == "PostgreSQL"


def test_names_and_roles():
    assert dr.display_company("Fluence International, Inc.") == "Fluence International"
    assert dr.display_company("Applied AI Company (AAICO)") == "Applied AI Company"
    assert dr.display_company("Soshace, LLC.") == "Soshace"
    assert dr.clean_role("Lending Manager (Front End) - Remote") == "Lending Manager (Front End)"
    assert dr.clean_role("Software Engineers") == "Software Engineer"
    assert dr.clean_role("Backend Engineer (Remote, EMEA)") == "Backend Engineer"


def test_pick_skills(compiled):
    text = "We use React and TypeScript and JavaScript daily, plus Git. React everywhere."
    assert dr.pick_skills(["Git", "JavaScript", "TypeScript", "React"], "Frontend Engineer (TypeScript)", text,
                          compiled) == ["TypeScript", "React"]
    assert dr.pick_skills(["Git", "Python"], "", "Python and Git", compiled) == ["Python", "Git"]
    assert dr.pick_skills(["Kotlin"], "", "Kotlin", compiled) == []                # not a confirmed skill


def test_links_main_sample_only_and_portfolio_first():
    profile = config.profile()
    for text in ("Yacht bookings dashboard in Go", "Studio website", ""):
        s = dr.pick_samples(profile, text, ["Go"], False)
        assert s == ["Recent work: https://shop.example.com (e-commerce store with an admin panel)"]
    links = {**profile["links"], "portfolio_url": "https://me.dev"}
    s = dr.pick_samples({**profile, "links": links}, "", [], False)
    assert s[0] == "Portfolio: https://me.dev" and s[1].startswith("Recent work: https://shop.example.com")
    block = dr.links_block(profile, dr.pick_samples(profile))
    assert block.endswith(profile["links"]["linkedin"])


# ------------------------------------------------------------------ end to end

@pytest.fixture
def conn(tmp_path, monkeypatch):
    c = db.connect(tmp_path / "t.db")
    config.settings(), config.profile()
    monkeypatch.setattr(config, "EXPORTS_DIR", tmp_path / "exports")
    ct.init_schema(c)
    dr.init_schema(c)
    return c


def _setup(conn, title="Backend Engineer", skills=("Python", "PostgreSQL"), flags=(), description=None):
    jc = co.upsert_company(conn, {"name": "Acme, Inc.", "domain": "acme.io", "team_size": 30}, "job")
    description = description or ("Acme builds back-office software for small shops. "
                                  "Stack: Python, PostgreSQL, React.")
    conn.execute("""INSERT INTO jobs (source, url, title, company, company_norm, title_norm, description, fetched_at,
                    last_seen_at, status, company_id, matched_skills, flags) VALUES ('x','u1',?,'Acme','acme','be',?,
                    't','t','kept',?,?,?)""",
                 (title, description, jc, json.dumps(list(skills)), json.dumps(list(flags))))
    jid = conn.execute("SELECT id FROM jobs").fetchone()[0]
    conn.execute("UPDATE companies SET outreach_type='job', best_job_id=?, score=80 WHERE id=?", (jid, jc))
    cc = co.upsert_company(conn, {"name": "Beta", "domain": "beta.dev", "team_size": 10, "tech": ["go", "react"],
                                  "description": "Beta builds open-source developer tools that turn scripts into apps."},
                           "remoteintech")
    conn.execute("UPDATE companies SET outreach_type='cold', score=70 WHERE id=?", (cc,))
    ct.add_contact(conn, jc, "jobs@acme.io", "website", "https://acme.io/careers")
    ct.add_contact(conn, cc, "hello@beta.dev", "website", "https://beta.dev/careers")
    conn.execute("UPDATE contacts SET status='verified', priority=1")
    conn.commit()


def test_draft_all_end_to_end(conn):
    _setup(conn)
    out = dr.draft_all(conn)
    assert out["created"] == 2 and out["queued"] == 2 and out["needs_review"] == 0
    rows = {r["to_email"]: dict(r) for r in conn.execute("SELECT * FROM drafts")}
    job, cold = rows["jobs@acme.io"], rows["hello@beta.dev"]
    assert job["stage"] == "job_initial" and cold["stage"] == "cold_initial"
    assert job["subject"] == "Application: Backend Engineer"
    assert "Hi Acme team," in job["body"] and "Python and PostgreSQL" in job["body"]
    assert "Your work on back-office software caught my attention." in job["body"]   # both skills already named
    assert "recently graduated software engineer" in job["body"]                 # not a senior role
    assert "employee or work as a contractor" in job["body"]
    for r in rows.values():
        assert r["body"].rstrip().endswith(FOOTER) and r["word_count"] < 150
        assert json.loads(r["attachments"]) == ["assets/cv.pdf"]
        assert not dr.PAY_RX.search(r["body"])
        assert (config.ROOT / r["file_path"]).is_file() or (config.EXPORTS_DIR.parent / r["file_path"]).exists() \
            or r["file_path"].endswith("_job_initial.txt") or r["file_path"].endswith("_cold_initial.txt")
    files = list((config.EXPORTS_DIR / "drafts").rglob("*.txt"))
    assert sorted(f.name for f in files) == ["acme_job_initial.txt", "beta_cold_initial.txt"]
    assert files[0].read_text(encoding="utf-8").startswith("To: ")

    assert dr.draft_all(conn)["created"] == 0                                    # one draft per contact
    conn.execute("UPDATE contacts SET status='rejected' WHERE email='hello@beta.dev'")
    out = dr.draft_all(conn)
    assert out["superseded"] == 1 and out["created"] == 0
    out = dr.draft_all(conn, redo=True)
    assert out["superseded"] == 1 and out["created"] == 1                        # acme rewritten


def test_country_restricted_job_says_contractor(conn):
    _setup(conn, flags=["country_restricted_contractor"])
    dr.draft_all(conn)
    body = conn.execute("SELECT body FROM drafts WHERE to_email='jobs@acme.io'").fetchone()[0]
    assert "I'd work with you as a contractor" in body and "employee" not in body


def test_no_confirmed_skill_means_needs_review(conn):
    _setup(conn, title="iOS Engineer", skills=())
    out = dr.draft_all(conn)
    assert out["needs_review"] == 1 and "no confirmed skill" in out["review"][0]["reason"]


def test_long_detail_is_dropped_to_stay_under_limit(conn, monkeypatch):
    st = config.settings()
    monkeypatch.setattr(dr.config, "settings", lambda: {**st, "email": {**st["email"], "max_words": 100}})
    _setup(conn)
    dr.draft_all(conn)
    r = conn.execute("SELECT body, word_count, status FROM drafts WHERE to_email='jobs@acme.io'").fetchone()
    assert r["word_count"] < 100 and "Your work on" not in r["body"] and r["status"] == "queued"


def test_samples_do_not_touch_the_table(conn, tmp_path):
    _setup(conn)
    out = dr.write_samples(conn, 5, tmp_path / "s")
    names = sorted(p.name for p in out.glob("*.txt"))
    assert "job_initial_1_acme.txt" in names and "cold_initial_1_beta.txt" in names
    assert any(n.startswith("followup1_") for n in names) and any(n.startswith("followup2_") for n in names)
    assert "Re: Application: Backend Engineer" in (out / "followup1_1_acme.txt").read_text(encoding="utf-8")
    assert conn.execute("SELECT COUNT(*) FROM drafts").fetchone()[0] == 0


def test_senior_role_drops_recently_graduated(conn):
    _setup(conn, title="Senior Backend Engineer")
    dr.draft_all(conn)
    body = conn.execute("SELECT body FROM drafts WHERE to_email='jobs@acme.io'").fetchone()[0]
    assert "I'm a software engineer based in" in body and "recently graduated" not in body
    cold = conn.execute("SELECT body FROM drafts WHERE to_email='hello@beta.dev'").fetchone()[0]
    assert "recently graduated software engineer" in cold


def test_followups_have_no_cv_and_the_new_wording(conn):
    _setup(conn)
    k = dict(conn.execute("SELECT * FROM contacts WHERE email='jobs@acme.io'").fetchone())
    ctx = dr.context_for(conn, k)
    first = dr.build_email(ctx)
    fu1 = dr.build_email(ctx, "followup1", original_subject=first["subject"], sent_date="1 December")
    fu2 = dr.build_email(ctx, "followup2", original_subject=first["subject"], sent_date="1 December")
    assert first["attachments"] == ["assets/cv.pdf"]
    assert fu1["attachments"] == [] and fu2["attachments"] == []
    assert ("Just following up on my email below about the Backend Engineer role at Acme. I'm still very interested "
            "and available to start soon. Happy to share more about my work if useful.") in fu1["body"]
    assert "CV" not in fu1["body"] and "CV" not in fu2["body"]
    assert fu1["subject"] == "Re: " + first["subject"]


# ------------------------------------------------------------------ AI line (never calls the network here)

from src import ai_line as al  # noqa: E402

POST = "Acme builds a scheduling API used by 300 clinics. Stack: Python, PostgreSQL, React."


@pytest.mark.parametrize("line,ok", [
    ("Your scheduling API for clinics is the kind of Python backend work I enjoy most.", True),
    ("Your scheduling API for 300 clinics fits my Python work.", True),                     # 300 is in the post
    ("Your scheduling API for 500 clinics fits my Python work.", False),                    # invented number
    ("Your scheduling API fits my Kubernetes experience.", False),                          # tech not in post/skills
    ("I spent 3 years building APIs like yours.", False),                                   # invented experience
    ("Your API is great. I love Python.", False),                                           # two sentences
    ("Your scheduling API fits my Python work and I would expect a salary of 2k.", False),  # pay
    ("Your scheduling API " + "really " * 30 + "fits my Python work.", False),               # > 30 words
])
def test_ai_line_validation(line, ok):
    assert (al.validate(line, POST, ["Python", "React"]) is not None) is ok


def test_ai_line_off_by_default_and_falls_back(monkeypatch):
    assert al.ai_line("Acme", "Dev", POST, ["Python"]) == (None, "disabled")
    st = config.settings()
    monkeypatch.setattr(al.config, "settings", lambda: {**st, "drafts": {"ai_line_enabled": True,
                                                                          "ai_line_provider": "groq"}})
    line, status = al.ai_line("Acme", "Dev", POST, ["Python"])
    assert line is None and "not allowed" in status                      # Groq blocked (user 2026-11-30)
    monkeypatch.setattr(al.config, "settings", lambda: {**st, "drafts": {"ai_line_enabled": True,
                                                                          "ai_line_provider": "gemini"}})
    monkeypatch.setattr(al.config, "env", lambda name, default=None: None)
    assert al.ai_line("Acme", "Dev", POST, ["Python"]) == (None, "GEMINI_API_KEY not set")

    class Resp:
        status_code = 429

    class HTTPErr(Exception):
        response = Resp()

    def quota(*_a, **_k):
        raise HTTPErr("429 Too Many Requests")

    monkeypatch.setitem(al.PROVIDERS, "gemini", quota)
    assert al.ai_line("Acme", "Dev", POST, ["Python"]) == (None, "quota / rate limit (429)")
    monkeypatch.setitem(al.PROVIDERS, "gemini", lambda *_a: "Your scheduling API for clinics suits my Python work.")
    assert al.ai_line("Acme", "Dev", POST, ["Python"]) == ("Your scheduling API for clinics suits my Python work.", "ok")
    monkeypatch.setitem(al.PROVIDERS, "gemini", lambda *_a: "With 5 years of Rust, I'd fit right in.")
    line, status = al.ai_line("Acme", "Dev", POST, ["Python"])
    assert line is None and status.startswith("rejected by validation")


def test_ai_line_used_in_draft_when_valid_else_rule_line(conn, monkeypatch):
    _setup(conn)
    monkeypatch.setattr(dr, "ai_line", lambda *a, **k: ("Your back-office tool for small shops suits my Python work.", "ok"))
    k = dict(conn.execute("SELECT * FROM contacts WHERE email='jobs@acme.io'").fetchone())
    assert "Your back-office tool for small shops suits my Python work." in dr.build_email(dr.context_for(conn, k))["body"]
    monkeypatch.setattr(dr, "ai_line", lambda *a, **k: (None, "quota / rate limit (429)"))
    assert "Your work on back-office software caught my attention." in dr.build_email(dr.context_for(conn, k))["body"]


def test_ai_line_never_requested_for_cold_emails(conn, monkeypatch):
    _setup(conn)
    calls = []
    monkeypatch.setattr(dr, "ai_line", lambda *a, **k: calls.append(a) or ("Should never appear here.", "ok"))
    k = dict(conn.execute("SELECT * FROM contacts WHERE email='hello@beta.dev'").fetchone())
    body = dr.build_email(dr.context_for(conn, k))["body"]
    assert calls == [] and "Should never appear" not in body

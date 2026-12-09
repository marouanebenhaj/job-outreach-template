import json
from datetime import datetime, timedelta, timezone

import pytest

from src import config, contacts as ct, db, enrich as en
from src import companies as co
from src.http_client import RobotsDisallowed, Response
from src.sources.base import domain_matches_company, link_domains


@pytest.mark.parametrize("email,kind", [
    ("jobs@acme.io", "hiring"), ("careers@acme.io", "hiring"), ("talent-team@acme.io", "person"),
    ("recruiting@acme.io", "hiring"), ("hello@acme.io", "generic"), ("contact@acme.io", "generic"),
    ("jane.smith@acme.io", "person"), ("support@acme.io", "blocked"), ("noreply@acme.io", "blocked"),
    ("privacy@acme.io", "blocked"), ("sales@acme.io", "blocked"),
    ("accommodation@acme.io", "blocked"), ("candidate_accommodations@acme.io", "blocked"),
    ("reasonableaccommodations@acme.io", "blocked"), ("candidateprotection@acme.io", "blocked"),
    ("privacypolicy@acme.io", "blocked"), ("bd@acme.io", "blocked"), ("demo@acme.io", "blocked"),
    ("partner@acme.io", "blocked"), ("helloasia@acme.io", "blocked"), ("teamtaiwan@acme.io", "blocked"),
    ("u002f995b2433a7014c708e4dcc34f1893550@acme.io", "blocked"), ("founders@acme.io", "generic"),
])


def test_classify_address(email, kind):
    assert ct.classify_address(email)[0] == kind


def test_generic_only_for_small_companies():
    assert ct.usable("hello@acme.io", 20, 200)
    assert ct.usable("contact@acme.io", None, 200)
    assert not ct.usable("contact@acme.io", 5000, 200)
    assert ct.usable("jobs@acme.io", 5000, 200)


def test_decode_cloudflare_email():
    # 'a@b.co' XOR-encoded with key 0x42 (the page publishes it; Cloudflare only obfuscates it)
    key = 0x42
    enc = bytes([key]) + bytes(b ^ key for b in b"jobs@acme.io")
    html = f'<a href="/cdn-cgi/l/email-protection#{enc.hex()}">[email protected]</a>'
    assert ct.emails_from_html(html) == ["jobs@acme.io"]


@pytest.mark.parametrize("domain,company,ok", [
    ("sydlife.ai", "Syd Life AI", True), ("supabase.com", "Supabase", True), ("canonical.com", "Canonical", True),
    ("acme.co.uk", "Acme Ltd", True), ("github.com", "Acme", False), ("notion.so", "Askable", False),
    ("ab.io", "AB", False),
])
def test_domain_matches_company(domain, company, ok):
    assert domain_matches_company(domain, company) is ok


def test_link_domains_skip_ats_and_boards():
    out = link_domains(["https://boards.greenhouse.io/acme/jobs/1", "https://jobs.lever.co/acme",
                        "https://www.acme.io/about", "https://linkedin.com/company/acme"],
                       "Read more at https://blog.acme.io/post.")
    assert "acme.io" in out or "www.acme.io" in out
    assert not any("greenhouse" in d or "lever" in d or "linkedin" in d for d in out)


def test_discover_job_domain_only_matching_links():
    job = {"company": "Syd Life AI", "extra": json.dumps({"link_domains": ["notion.so", "app.sydlife.ai"]}),
           "apply_url": "https://jobs.ashbyhq.com/sydlife/1", "post_emails": "[]"}
    assert co.discover_job_domain(job) == ("sydlife.ai", "post_link")
    job = {"company": "Widget", "extra": "{}", "apply_url": "https://boards.greenhouse.io/widget/1",
           "post_emails": json.dumps(["jobs@widget.dev"])}
    assert co.discover_job_domain(job) == ("widget.dev", "post_email")
    assert co.discover_job_domain({"company": "Nope", "extra": json.dumps({"link_domains": ["react.dev"]}),
                                   "apply_url": None, "post_emails": "[]"}) == (None, None)


class FakeHTTP:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def get(self, url, params=None, ttl_hours=None):
        self.calls.append(url)
        v = self.pages.get(url)
        if isinstance(v, Exception):
            raise v
        if v is None:
            return Response(url=url, status=404, text="")
        final, html = v if isinstance(v, tuple) else (url, v)
        return Response(url=final, status=200, text=html)


PATHS = ["/careers", "/jobs", "/contact"]


def test_crawl_stops_at_first_page_with_own_domain_address():
    http = FakeHTTP({
        "https://acme.io/careers": "<p>Questions? partner@other.com or support@acme.io</p>",
        "https://acme.io/jobs": ("https://boards.greenhouse.io/acme", "jobs@greenhouse.io"),  # redirect to ATS
        "https://acme.io/contact": '<a href="mailto:hello@acme.io">hi</a> careers@acme.io',
    })
    hits, pages = ct.crawl_company_site(http, "acme.io", 20, 200, PATHS)
    assert sorted(e for e, _ in hits) == ["careers@acme.io", "hello@acme.io"]
    assert pages == 3


def test_crawl_respects_robots_and_stops_when_unreachable():
    http = FakeHTTP({"https://acme.io/careers": RobotsDisallowed("x"), "https://acme.io/jobs": ConnectionError("dns")})
    hits, pages = ct.crawl_company_site(http, "acme.io", 20, 200, PATHS)
    assert hits == [] and "https://acme.io/contact" not in http.calls


@pytest.fixture
def conn(tmp_path, monkeypatch):
    c = db.connect(tmp_path / "t.db")
    config.settings(), config.profile(), config.sources()   # load (cached) before redirecting CONFIG_DIR
    monkeypatch.setattr(ct.config, "CONFIG_DIR", tmp_path)
    ct.init_schema(c)
    return c


def _company(conn, **kw):
    rec = {"name": "Acme", "domain": "acme.io", "team_size": 20, **kw}
    cid = co.upsert_company(conn, rec, kw.pop("origin", "remoteintech"))
    conn.execute("UPDATE companies SET outreach_type = ?, score = 70 WHERE id = ?", (kw.get("otype", "cold"), cid))
    conn.commit()
    return cid


def test_website_beats_remoteintech_and_remoteintech_is_fallback(conn):
    a = _company(conn, apply_emails=["contact@acme.io"], profile_url="https://remoteintech.company/acme/")
    b = co.upsert_company(conn, {"name": "Beta", "domain": "beta.dev", "team_size": 8,
                                 "apply_emails": ["hello@beta.dev"]}, "remoteintech")
    conn.execute("UPDATE companies SET outreach_type='cold', score=60 WHERE id=?", (b,))
    http = FakeHTTP({"https://acme.io/careers": "Apply: jobs@acme.io"})
    out = ct.find_contacts(conn, http=http, max_websites=10)
    rows = {r["email"]: dict(r) for r in conn.execute("SELECT * FROM contacts")}
    assert rows["jobs@acme.io"]["source"] == "website" and rows["jobs@acme.io"]["confidence"] == "high"
    assert "contact@acme.io" not in rows                         # own site won
    assert rows["hello@beta.dev"]["source"] == "remoteintech"     # site had nothing -> list address
    assert rows["hello@beta.dev"]["confidence"] == "medium"
    assert out["website"] == 1 and out["remoteintech"] == 1


def test_job_post_email_first_and_agency_emails_skipped(conn, tmp_path):
    from src.sources import save_jobs
    from src.sources.base import Job

    now = datetime.now(timezone.utc)
    save_jobs(conn, [Job(source="wwr", url="https://w/1", title="Python Developer", company="Acme",
                         company_domain="acme.io", post_emails=["hiring@acme.io", "bob@talentagency.com"],
                         posted_at=now - timedelta(days=1))], now, 6000)
    jid = conn.execute("SELECT id FROM jobs").fetchone()[0]
    cid = _company(conn, otype="job")
    conn.execute("UPDATE jobs SET status='kept', score=80, company_id=? WHERE id=?", (cid, jid))
    http = FakeHTTP({})
    ct.find_contacts(conn, http=http, max_websites=10)
    rows = [dict(r) for r in conn.execute("SELECT * FROM contacts")]
    assert [(r["email"], r["source"], r["job_id"]) for r in rows] == [("hiring@acme.io", "job_post", jid)]
    assert http.calls == []                                       # no crawl needed


def test_manual_contacts_import_dedupe_and_dnc(conn, tmp_path):
    (tmp_path / "manual_contacts.csv").write_text(
        "name,title,company,domain,email,source,notes\n"
        "Jane,CTO,Gamma,gamma.io,Jane@Gamma.io,other-agent,\n"
        "Jane,CTO,Gamma,gamma.io,jane@gamma.io,other-agent,dup\n"
        "X,,Delta,delta.io,x@delta.io,,\n"
        "Bad,,Bad,,not-an-email,,\n", encoding="utf-8")
    conn.execute("INSERT INTO do_not_contact (email, domain, reason, added_at) VALUES ('x@delta.io','delta.io','opt-out','t')")
    st = ct.import_manual_contacts(conn)
    assert st == {"rows": 4, "added": 1, "duplicate_or_dnc": 2, "invalid": 1}
    r = conn.execute("SELECT * FROM contacts").fetchone()
    assert r["email"] == "jane@gamma.io" and r["source"] == "manual:other-agent" and r["title"] == "CTO"


def test_contact_targets_export(conn, tmp_path, monkeypatch):
    monkeypatch.setattr(ct.config, "EXPORTS_DIR", tmp_path)
    _company(conn)
    assert ct.export_contact_targets(conn) == 1
    assert "acme.io" in (tmp_path / "contact_targets.csv").read_text(encoding="utf-8")


def test_profile_age_penalty_and_homepage_check(conn):
    old = (datetime.now(timezone.utc) - timedelta(days=int(365.25 * 4))).date().isoformat()
    older = (datetime.now(timezone.utc) - timedelta(days=int(365.25 * 6))).date().isoformat()
    base = {"name": "X", "origins": '["remoteintech"]', "tech": '["python"]', "description": "", "regions": "worldwide",
            "remote_policy": "fully-remote", "team_size": 20, "best_job_score": None, "is_hiring": 0}
    s_new, _ = co.score_company(base, config.profile(), {}, co.compile_skills(config.profile()))
    s4, r4 = co.score_company({**base, "profile_updated_at": old}, config.profile(), {}, co.compile_skills(config.profile()))
    s6, _ = co.score_company({**base, "profile_updated_at": older}, config.profile(), {}, co.compile_skills(config.profile()))
    assert s_new - s4 == 10 and s_new - s6 == 20 and any("not updated" in r for r in r4)

    assert en.check_homepage(FakeHTTP({"https://acme.io/": "<html>hi</html>"}), "acme.io")[0] is True
    assert en.check_homepage(FakeHTTP({}), "acme.io") == (False, "homepage returned HTTP 404")
    assert en.check_homepage(FakeHTTP({"https://acme.io/": ConnectionError()}), "acme.io")[0] is False
    assert en.check_homepage(FakeHTTP({"https://acme.io/": RobotsDisallowed("x")}), "acme.io")[0] is None


def test_site_rules_person_only_small_company_team_page():
    assert ct.usable_on_site("jane@acme.io", 12, 200, "https://acme.io/team", "acme.io")
    assert not ct.usable_on_site("jane@acme.io", 12, 200, "https://acme.io/", "acme.io")       # homepage
    assert not ct.usable_on_site("jane@acme.io", 5000, 200, "https://acme.io/team", "acme.io")  # big company
    assert not ct.usable_on_site("jane@acme.io", None, 200, "https://acme.io/team", "acme.io")  # size unknown
    assert not ct.usable_on_site("x@sentry.acme.io", 12, 200, "https://acme.io/jobs", "acme.io")  # subdomain
    assert ct.usable_on_site("jobs@acme.io", 5000, 200, "https://acme.io/", "acme.io")


@pytest.mark.parametrize("email,kind", [
    ("abuse-reports@acme.io", "blocked"), ("sales-emea@acme.io", "blocked"), ("business@acme.io", "blocked"),
    ("jane.diaz@acme.io", "blocked"), ("john.doe@acme.io", "blocked"), ("employment@acme.io", "hiring"),
    ("techjobs@acme.io", "hiring"), ("questions@acme.io", "generic"),
])
def test_classify_more(email, kind):
    assert ct.classify_address(email)[0] == kind


def test_form_placeholders_and_json_escapes_ignored():
    html = ('<input type="email" placeholder="ann.lee@acme.io"><script>{"x":"\u003esupport@acme.io",'
            '"y":"\u003ejobs@acme.io\u003c"}</script>')
    assert ct.emails_from_html(html) == ["jobs@acme.io", "support@acme.io"]

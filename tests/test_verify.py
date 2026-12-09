"""Phase 5 + the 2026-11-30 Phase 4 rule changes: software check, company size, general-address rule, verify."""
import json
import re

import pytest

from src import companies as co, config, contacts as ct, db, verify as vf
from src.company_size import parse_size
from src.software_check import non_software_industry, software_check, tech_terms


# ------------------------------------------------------------------ software check

def test_moving_and_transport_companies_removed_even_with_a_stack():
    stack = "- Laravel Framework (PHP)\n- Vue.js (Javascript)\n- MYSQL, Redis"
    for name, blurb in (("Three Movers", "A trusted name in local, long-distance and international moving services."),
                        ("A-1 Auto Transport", "A leading global logistics and auto shipping company."),
                        ("Capital Placement", "Helps students gain international internship experience."),
                        ("Sunny Cleaning", "Professional cleaning services for offices."),
                        ("SafeCover", "An independent insurance agency serving families.")):
        assert software_check({"name": name, "description": blurb, "tech": ["php"], "tech_text": stack}), name


def test_software_for_an_industry_is_kept():
    stack = "Python, Django, PostgreSQL, React"
    assert software_check({"name": "Fleetio", "description": "Software platform to manage transportation fleets.",
                           "tech": [], "tech_text": stack}) is None
    assert software_check({"name": "CareCru", "description": "A platform for dental practices.", "tech": [],
                           "tech_text": stack}) is None
    assert non_software_industry("Locus Robotics", "Robots for warehouse logistics facilities.") is None


def test_two_tech_terms_only_needed_without_another_software_signal():
    assert tech_terms(["javascript", "cloud", "devops"], "") == ["javascript"]           # categories don't count
    assert "no software signal" in software_check({"name": "X", "description": "We build things.",
                                                   "tech": ["javascript", "ml"], "tech_text": ""})
    assert software_check({"name": "X", "description": "We build things.", "tech": ["javascript"],
                           "tech_text": "React, Node.js"}) is None                     # 2+ technologies
    assert tech_terms([], "We use Java and JavaScript") == ["javascript", "java"]
    thin = {"name": "X", "description": "We build things.", "tech": ["javascript"], "tech_text": ""}
    assert software_check(thin, origins=["remoteintech", "yc"]) is None                # YC vouches
    assert software_check(thin, has_kept_job=True) is None                             # kept software job


@pytest.mark.parametrize("name,blurb,tech", [
    ("Netlify", "", ["javascript", "cloud", "devops"]),                                   # 'cloud' tag
    ("Igalia", "Igalia is a Free Software consultancy.", ["javascript"]),
    ("Percona", "An open source software company specializing in MySQL support.", []),
    ("Khan Academy", "A non-profit creating a set of online tools that help educate students.", ["javascript"]),
    ("messagebird", "Our platform and our APIs help businesses talk to customers.", ["javascript"]),
    ("Veeva Systems", "A leader in cloud-based software for life sciences.", ["javascript"]),
])
def test_software_words_restore_companies_with_a_thin_stack(name, blurb, tech):
    assert software_check({"name": name, "description": blurb, "tech": tech, "tech_text": ""}) is None


def test_industry_words_remove_regardless_of_software_signals():
    rec = {"name": "Lugg", "description": "An app for on-demand movers.", "tech": ["react", "node"], "tech_text": ""}
    assert "movers" in software_check(rec, origins=["yc"], has_kept_job=True)


# ------------------------------------------------------------------ company size

@pytest.mark.parametrize("text,expected", [
    ("Today, we're a team of 400+ people across 60+ countries", (400, False)),
    ("Berlin-based and 100% remote: We are 17 people (6 Devs)", (17, True)),
    ("We are a team of 150 and the backing of top investors", (150, True)),
    ("Our team of more than 1,700 is headquartered in NYC", (1700, False)),
    ("Bootstrapped, $2.2M+ ARR, team of 5, remote since day one", (5, True)),
    ("a 12-person startup", (12, True)),
    ("1,200+ employees worldwide", (1200, False)),
    ("our team of 40 engineers", (40, False)),                        # engineers are only part of a company
    ("experience administering SaaS in a company of 50-500 people", None),   # the candidate's background
    ("trusted by 10,000 people every day", None),
    ("founded in 2019", None),
])
def test_parse_size(text, expected):
    assert parse_size(text) == expected


@pytest.mark.parametrize("text,expected", [
    ("20-50", (50, True)), ("~10", (10, True)), ("Fewer than 10 people.", (10, True)), ("15+", (15, False)),
    ("Approximately 30-50 employees.", (50, True)), ("&gt;30 as of Q4-2023", (30, False)), ("51-200", (200, True)),
])
def test_parse_size_hint(text, expected):
    assert co.parse_size_hint(text) == expected


def test_size_class():
    assert ct.size_class(None, 200) == "unknown"
    assert ct.size_class(50, 200) == "small"
    assert ct.size_class(50, 200, size_is_min=True) == "unknown"       # "50+" doesn't prove small
    assert ct.size_class(400, 200, size_is_min=True) == "large"        # "400+" proves large
    assert ct.size_class(201, 200) == "large"


# ------------------------------------------------------------------ general-address rule

def test_generic_rule():
    assert ct.generic_rule("small", None) == (True, None)
    assert not ct.generic_rule("large", "careers_page", 5000)[0]       # never info@ at a big company
    assert ct.generic_rule("unknown", "careers_page")[0]
    assert ct.generic_rule("unknown", "job_post")[0]
    ok, why = ct.generic_rule("unknown", None)
    assert not ok and "not on a careers/jobs page" in why


@pytest.mark.parametrize("url,ctx", [
    ("https://acme.io/careers", "careers_page"), ("https://acme.io/careers/", "careers_page"),
    ("https://acme.io/jobs/", "careers_page"), ("https://acme.io/join-us", "careers_page"),
    ("https://acme.io/about/careers/", "careers_page"), ("https://acme.io/contact", None),
    ("https://acme.io/company/contact/", None), ("https://acme.io/", None), ("https://acme.io/jobsearch-tips", None),
])
def test_generic_context(url, ctx):
    assert ct.generic_context("website", url) == ctx


def test_site_rule_generic_unknown_size_only_on_careers_page():
    assert ct.usable_on_site("hello@acme.io", None, 200, "https://acme.io/careers", "acme.io")
    assert not ct.usable_on_site("hello@acme.io", None, 200, "https://acme.io/contact", "acme.io")
    assert ct.usable_on_site("hello@acme.io", 30, 200, "https://acme.io/contact", "acme.io")
    assert not ct.usable_on_site("info@acme.io", 3000, 200, "https://acme.io/careers", "acme.io")
    assert not ct.usable_on_site("info@acme.io", 400, 200, "https://acme.io/careers", "acme.io", size_is_min=True)


def test_priority_hiring_before_general():
    assert ct.contact_priority("hiring", "unknown") < ct.contact_priority("person", "small") \
        < ct.contact_priority("generic", "small") < ct.contact_priority("generic", "unknown")


# ------------------------------------------------------------------ verify

@pytest.fixture
def conn(tmp_path, monkeypatch):
    c = db.connect(tmp_path / "t.db")
    config.settings(), config.profile(), config.sources()
    monkeypatch.setattr(ct.config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(ct.config, "EXPORTS_DIR", tmp_path)
    ct.init_schema(c)
    return c


def _company(conn, name, domain, size=20, otype="cold", **kw):
    cid = co.upsert_company(conn, {"name": name, "domain": domain, "team_size": size, **kw}, kw.pop("origin", "remoteintech"))
    conn.execute("UPDATE companies SET outreach_type = ?, score = 70 WHERE id = ?", (otype, cid))
    return cid


def _contact(conn, cid, email, source="website", url=None):
    assert ct.add_contact(conn, cid, email, source, url)
    return conn.execute("SELECT id FROM contacts WHERE email = ?", (email,)).fetchone()[0]


MX = {"acme.io": (True, ["mx1.acme.io"], None), "beta.dev": (True, ["aspmx.l.google.com"], None),
      "gone.example": (False, [], "domain does not exist"), "nomail.io": (False, [], "no MX record (domain receives no mail)"),
      "flaky.io": (None, [], "DNS error (Timeout), retry next run"), "big.com": (True, ["mx.big.com"], None),
      "gmail.com": (True, ["gmail-smtp-in.l.google.com"], None), "opted.io": (True, ["mx.opted.io"], None),
      "unk.io": (True, ["mx.unk.io"], None), "movers.com": (True, ["mx.movers.com"], None)}


def fake_mx(calls):
    def lookup(domain):
        calls.append(domain)
        return MX[domain]
    return lookup


def _status(conn):
    return {r["email"]: (r["status"], r["reject_reason"]) for r in conn.execute("SELECT * FROM contacts")}


def test_verify_end_to_end(conn):
    a = _company(conn, "Acme", "acme.io", 20)
    _contact(conn, a, "hello@acme.io", url="https://acme.io/contact")          # general, small -> ok (priority 3)
    _contact(conn, a, "jobs@acme.io", url="https://acme.io/careers")           # hiring -> chosen (priority 1)
    _contact(conn, a, "founder@gmail.com", "job_post", "https://hn/1")         # person (free mail) -> standby
    b = _company(conn, "Gone", "gone.example", 10)
    _contact(conn, b, "jobs@gone.example")
    n = _company(conn, "NoMail", "nomail.io", 10)
    _contact(conn, n, "jobs@nomail.io")
    f = _company(conn, "Flaky", "flaky.io", 10)
    _contact(conn, f, "jobs@flaky.io")
    big = _company(conn, "Big", "big.com", 5000)
    _contact(conn, big, "info@big.com", url="https://big.com/careers")         # never info@ at > 200
    unk = _company(conn, "Unk", "unk.io", None, otype="job")
    _contact(conn, unk, "contact@unk.io", url="https://unk.io/contact")        # unknown size, contact page -> no
    o = _company(conn, "Opted", "opted.io", 10)
    _contact(conn, o, "careers@opted.io")
    conn.execute("INSERT INTO do_not_contact (email, domain, reason, added_at) VALUES ('cto@opted.io','opted.io','opt-out','t')")
    m = _company(conn, "Three Movers", "movers.com", 50)
    _contact(conn, m, "jobs@movers.com")
    conn.execute("UPDATE companies SET excluded_reason = ?, outreach_type = 'none' WHERE id = ?",
                 ("non-software industry ('movers')", m))
    conn.commit()

    calls = []
    out = vf.verify_contacts(conn, mx_lookup=fake_mx(calls))
    s = _status(conn)
    assert s["jobs@acme.io"][0] == "verified"
    assert s["hello@acme.io"][0] == "standby" and "one sequence per domain" in s["hello@acme.io"][1]
    assert s["founder@gmail.com"][0] == "standby"
    assert s["jobs@gone.example"] == ("rejected", "domain does not exist")
    assert s["jobs@nomail.io"][0] == "rejected" and "no MX" in s["jobs@nomail.io"][1]
    assert s["jobs@flaky.io"][0] == "new" and "retry" in s["jobs@flaky.io"][1]      # DNS error: not rejected
    assert s["info@big.com"][0] == "rejected" and "5000+" in s["info@big.com"][1]
    assert s["contact@unk.io"][0] == "rejected" and "size unknown" in s["contact@unk.io"][1]
    assert s["careers@opted.io"][0] == "rejected" and "do-not-contact" in s["careers@opted.io"][1]
    assert s["jobs@movers.com"][0] == "rejected" and "company removed" in s["jobs@movers.com"][1]
    assert out["status"]["verified"] == 1 and out["passed_checks"] == 3
    assert "big.com" not in calls and "unk.io" not in calls     # rule failures never cost a DNS lookup
    assert calls.count("acme.io") == 1                           # one lookup per domain per run
    assert (conn.execute("SELECT priority FROM contacts WHERE email='jobs@acme.io'").fetchone()[0]) == 1
    text = (config.EXPORTS_DIR / "verify_results.csv").read_text(encoding="utf-8")
    assert text.splitlines()[1].startswith("verified,jobs@acme.io")

    # second run: positive MX cached, failures re-checked, flaky domain retried
    calls.clear()
    vf.verify_contacts(conn, mx_lookup=fake_mx(calls))
    assert "acme.io" not in calls and "gone.example" in calls and "flaky.io" in calls


def test_contacted_company_keeps_others_on_standby_and_is_never_touched(conn):
    a = _company(conn, "Acme", "acme.io", 20)
    sent = _contact(conn, a, "jobs@acme.io")
    _contact(conn, a, "hello@acme.io", url="https://acme.io/careers")
    conn.execute("UPDATE contacts SET status = 'contacted' WHERE id = ?", (sent,))
    conn.commit()
    vf.verify_contacts(conn, mx_lookup=fake_mx([]))
    s = _status(conn)
    assert s["jobs@acme.io"] == ("contacted", None)
    assert s["hello@acme.io"][0] == "standby" and "already active" in s["hello@acme.io"][1]


def test_free_mail_domain_is_never_blocked_whole(conn):
    a = _company(conn, "Acme", "acme.io", 20)
    b = _company(conn, "Beta", "beta.dev", 20)
    _contact(conn, b, "bob@gmail.com", "job_post", "https://hn/2")
    conn.execute("INSERT INTO do_not_contact (email, domain, reason, added_at) VALUES ('x@gmail.com','gmail.com','opt-out','t')")
    conn.commit()
    vf.verify_contacts(conn, mx_lookup=fake_mx([]))
    assert _status(conn)["bob@gmail.com"][0] == "verified"
    assert a  # acme has no contact, nothing to check


def test_real_mx_lookup_shapes(monkeypatch):
    """make_mx_lookup maps dnspython outcomes to (ok, hosts, reason) without touching the network."""
    import dns.resolver

    class Rec:
        def __init__(self, pref, host):
            self.preference, self.exchange = pref, host

    def fake_resolve(self, domain, rtype):
        assert rtype == "MX"
        if domain == "nx.io":
            raise dns.resolver.NXDOMAIN()
        if domain == "noans.io":
            raise dns.resolver.NoAnswer()
        if domain == "slow.io":
            raise dns.resolver.LifetimeTimeout(timeout=5, errors=[])
        if domain == "null.io":
            return [Rec(0, ".")]
        return [Rec(20, "alt.mx.io."), Rec(10, "mx.io.")]

    monkeypatch.setattr(dns.resolver.Resolver, "resolve", fake_resolve)
    look = vf.make_mx_lookup()
    assert look("ok.io") == (True, ["mx.io", "alt.mx.io"], None)
    assert look("nx.io") == (False, [], "domain does not exist")
    assert look("noans.io")[0] is False
    assert look("null.io") == (False, [], "null MX (domain accepts no mail)")
    assert look("slow.io")[0] is None


def test_dns_error_retried_through_fallback_resolvers(monkeypatch):
    import dns.resolver

    class Rec:
        preference, exchange = 10, "mx.circleci.com."

    def fake_resolve(self, domain, rtype):
        if self.nameservers == ["1.1.1.1"]:
            return [Rec()]
        raise dns.resolver.LifetimeTimeout(timeout=5, errors=[])

    monkeypatch.setattr(dns.resolver.Resolver, "resolve", fake_resolve)
    assert vf.make_mx_lookup()("circleci.com")[0] is None                       # no fallback: retry next run
    assert vf.make_mx_lookup(5, ["1.1.1.1"])("circleci.com") == (True, ["mx.circleci.com"], None)


# ------------------------------------------------------------------ companies integration

def test_excluded_company_gets_outreach_none_unless_another_source_vouches(conn, monkeypatch, tmp_path):
    monkeypatch.setattr(co.config, "EXPORTS_DIR", tmp_path)
    m = co.upsert_company(conn, {"name": "Three Movers", "domain": "movers.com", "team_size": 50,
                                 "tech": ["php", "javascript"], "regions": "worldwide"}, "remoteintech")
    y = co.upsert_company(conn, {"name": "Movr", "domain": "movr.io", "team_size": 20, "tech": ["python"],
                                 "regions": "worldwide"}, "remoteintech")
    co.upsert_company(conn, {"name": "Movr", "domain": "movr.io"}, "yc")
    conn.execute("UPDATE companies SET excluded_reason = 'non-software industry (x)' WHERE id IN (?, ?)", (m, y))
    conn.commit()

    class NoHTTP:
        network_requests = 0

    cfg = {**config.settings(), "companies": {**config.settings()["companies"],
                                              "remoteintech": {"enabled": False}, "yc": {"enabled": False}}}
    monkeypatch.setattr(co.config, "settings", lambda: cfg)
    out = co.build_companies(conn, http=NoHTTP())
    types = {r["domain"]: r["outreach_type"] for r in conn.execute("SELECT domain, outreach_type FROM companies")}
    assert types["movers.com"] == "none"
    assert [r["name"] for r in out["removed_not_software"]] == ["Three Movers"]
    assert "Three Movers" in (tmp_path / "removed_companies.csv").read_text(encoding="utf-8")
    assert re.search(r"movr", json.dumps(types))


def _write_overrides(tmp_path, rows):
    (tmp_path / "company_overrides.csv").write_text("domain,size,exclude,notes\n" + "\n".join(rows) + "\n",
                                                    encoding="utf-8")


def test_read_company_overrides(tmp_path):
    _write_overrides(tmp_path, ["celonis.com,5000,,large", "https://www.Spam.io/,,true,not a fit",
                                "odd.io,lots,,bad size", ",,,"])
    ov = co.read_company_overrides(tmp_path / "company_overrides.csv")
    assert ov["celonis.com"] == {"domain": "celonis.com", "size": 5000, "exclude": False, "notes": "large"}
    assert ov["spam.io"]["exclude"] is True and ov["spam.io"]["size"] is None
    assert ov["odd.io"]["size"] is None                                     # not a number: ignored, logged
    assert co.override_for("jobs.celonis.com", ov)["size"] == 5000          # subdomain -> registrable domain
    assert co.read_company_overrides(tmp_path / "missing.csv") == {}


def test_override_size_blocks_info_at_large_company_and_exclude_blocks_everything(conn, tmp_path):
    cel = _company(conn, "Celonis", "acme.io", None)                        # size unknown before the override
    _contact(conn, cel, "info@acme.io", url="https://acme.io/careers")
    b = _company(conn, "Beta", "beta.dev", 20)
    _contact(conn, b, "jobs@beta.dev")
    conn.commit()
    vf.verify_contacts(conn, mx_lookup=fake_mx([]))
    assert _status(conn)["info@acme.io"][0] == "verified"                   # unknown size + careers page: allowed

    _write_overrides(tmp_path, ["acme.io,5000,,big", "beta.dev,,yes,user said no"])
    out = vf.verify_contacts(conn, mx_lookup=fake_mx([]))
    s = _status(conn)
    assert s["info@acme.io"][0] == "rejected" and "5000+" in s["info@acme.io"][1]
    assert s["jobs@beta.dev"][0] == "rejected" and "company_overrides.csv" in s["jobs@beta.dev"][1]
    assert "company excluded (overrides file)" in out["rejected_by_reason"]
    r = conn.execute("SELECT team_size, size_source, size_is_min FROM companies WHERE id = ?", (cel,)).fetchone()
    assert tuple(r) == (5000, "override", 0)

    _write_overrides(tmp_path, [])                                          # override removed -> size cleared
    co.apply_overrides(conn)
    assert conn.execute("SELECT team_size FROM companies WHERE id = ?", (cel,)).fetchone()[0] is None


def test_override_exclude_beats_manual_and_job_in_companies_build(conn, monkeypatch, tmp_path):
    monkeypatch.setattr(co.config, "EXPORTS_DIR", tmp_path)
    co.upsert_company(conn, {"name": "Handpicked", "domain": "hand.io"}, "manual")
    co.upsert_company(conn, {"name": "Thin", "domain": "thin.io", "tech": ["javascript"],
                             "description": "We help teams.", "regions": "worldwide"}, "remoteintech")
    _write_overrides(tmp_path, ["hand.io,,true,changed my mind"])

    class NoHTTP:
        network_requests = 0

    cfg = {**config.settings(), "companies": {**config.settings()["companies"],
                                              "remoteintech": {"enabled": False}, "yc": {"enabled": False}}}
    monkeypatch.setattr(co.config, "settings", lambda: cfg)
    out = co.build_companies(conn, http=NoHTTP())
    removed = {r["name"]: r["reason"] for r in out["removed_not_software"]}
    assert "company_overrides.csv" in removed["Handpicked"] and "no software signal" in removed["Thin"]
    assert out["overrides"] == {"rows": 1, "sized": 0, "excluded": 1}
    header = (tmp_path / "removed_companies.csv").read_text(encoding="utf-8").splitlines()[0]
    assert header == "company,domain,origins,reason,profile_url"


def test_sizes_filled_from_job_posts(conn):
    cid = co.upsert_company(conn, {"name": "Airalo", "domain": "airalo.com"}, "job")
    conn.execute("""INSERT INTO jobs (source, url, title, company, company_norm, title_norm, description, fetched_at,
                    last_seen_at, status, company_id) VALUES ('x','u1','Dev','Airalo','airalo','dev',
                    'Today, we''re a team of 400+ people across 60+ countries.','t','t','kept',?)""", (cid,))
    jid = conn.execute("SELECT id FROM jobs").fetchone()[0]
    conn.execute("UPDATE companies SET open_jobs = ? WHERE id = ?", (json.dumps([jid]), cid))
    assert co.fill_sizes_from_posts(conn) == 1
    r = conn.execute("SELECT team_size, size_is_min, size_source FROM companies WHERE id = ?", (cid,)).fetchone()
    assert tuple(r) == (400, 1, "job_post")
    assert ct.size_class(r["team_size"], 200, r["size_is_min"]) == "large"

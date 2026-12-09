import json
from datetime import datetime, timedelta, timezone

import pytest

from src import companies as co
from src import config, db
from src.filter import compile_skills
from src.sources import save_jobs
from src.sources.base import Job

PROFILE = config.profile()
SKILLS = compile_skills(PROFILE)

RIT = """---
title: "Abstract"
slug: abstract
website: https://www.abstractapi.com
region: worldwide
remote_policy: fully-remote
company_size: tiny
technologies:
  - cloud
  - python
---

## Company blurb

Abstract provides fast APIs for developers.

## Company size

1-10

## Company technologies

Python, Django, Postgres, Redis

## How to apply

Email contact@abstractapi.com with subject "Application (remoteintech)".
"""


def test_parse_remoteintech_profile():
    r = co.parse_remoteintech_profile(RIT)
    assert r["name"] == "Abstract" and r["domain"] == "abstractapi.com"
    assert r["regions"] == "worldwide" and r["team_size"] == 10 and r["size_hint"] == "1-10"
    assert r["apply_emails"] == ["contact@abstractapi.com"]
    assert co.keep_remoteintech(r, {"keep_regions": ["worldwide"]}, SKILLS)
    assert not co.keep_remoteintech({**r, "regions": "americas"}, {"keep_regions": ["worldwide"]}, SKILLS)


def test_parse_remoteintech_rejects_bad_front_matter():
    assert co.parse_remoteintech_profile("no front matter") is None
    assert co.parse_remoteintech_profile("---\n: : bad: [\n---\nbody") is None


def test_pylist_handles_python_repr_strings_safely():
    assert co._pylist("['Remote', 'Europe']") == ["Remote", "Europe"]
    assert co._pylist(["A"]) == ["A"]
    assert co._pylist("[__import__('os')]") == []   # literal_eval refuses code


@pytest.mark.parametrize("regions,industry,tags,expected", [
    (["Fully Remote", "United States of America"], "B2B", ["SaaS", "Developer Tools"], True),
    (["Remote", "Europe"], "Fintech", ["Payments", "API"], True),
    (["Remote", "United States of America"], "B2B", ["SaaS"], False),        # US remote only
    (["Fully Remote"], "Industrials", ["Robotics", "Hardware"], False),        # not software
    (["Fully Remote"], "B2B", ["Hardware", "Robotics"], False),
])
def test_keep_yc(regions, industry, tags, expected):
    rec = {"_status": "Active", "_regions": regions, "_industry": industry, "tech": tags}
    assert co.keep_yc(rec, {"remote_with_regions": ["Europe", "Middle East and North Africa", "Africa"]}) is expected


def test_upsert_merges_by_domain_then_name(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    co.init_schema(conn)
    a = co.upsert_company(conn, {"name": "Acme Inc", "domain": "acme.io", "tech": ["python"]}, "remoteintech")
    b = co.upsert_company(conn, {"name": "ACME", "domain": "acme.io", "team_size": 12}, "yc")
    c = co.upsert_company(conn, {"name": "Acme, Inc."}, "job")             # no domain -> merged by name
    assert a == b == c
    row = conn.execute("SELECT * FROM companies").fetchone()
    assert json.loads(row["origins"]) == ["job", "remoteintech", "yc"]
    assert row["team_size"] == 12 and json.loads(row["tech"]) == ["python"]
    # same name but a different domain = different company
    d = co.upsert_company(conn, {"name": "Acme", "domain": "acme-other.com"}, "yc")
    assert d != a


def test_build_companies_job_and_manual(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "t.db")
    now = datetime.now(timezone.utc)
    save_jobs(conn, [Job(source="wwr", url="https://w/1", title="Python Developer", company="Widget Co",
                         company_domain="widget.io", posted_at=now - timedelta(days=1))], now, 6000)
    conn.execute("UPDATE jobs SET status='kept', score=77")
    conn.commit()
    manual = tmp_path / "manual_companies.csv"
    manual.write_text("company,domain,notes\nSynthCo,https://www.synthco.audio/,music tech I like\n", encoding="utf-8")
    monkeypatch.setattr(co.config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(co.config, "EXPORTS_DIR", tmp_path)
    st = {**config.settings(), "companies": {"cold_min_score": 55, "remoteintech": {"enabled": False},
                                             "yc": {"enabled": False}}}
    monkeypatch.setattr(co.config, "settings", lambda: st)

    out = co.build_companies(conn, http=object())
    rows = {r["name"]: dict(r) for r in conn.execute("SELECT * FROM companies")}
    assert rows["Widget Co"]["outreach_type"] == "job" and rows["Widget Co"]["best_job_score"] == 77
    assert rows["SynthCo"]["outreach_type"] == "cold" and rows["SynthCo"]["domain"] == "synthco.audio"
    assert rows["SynthCo"]["notes"] == "music tech I like"
    assert conn.execute("SELECT company_id FROM jobs").fetchone()[0] == rows["Widget Co"]["id"]
    assert out["outreach_type"] == {"job": 1, "cold": 1}


def test_cold_requires_domain_and_min_score():
    c = {"name": "X", "origins": '["remoteintech"]', "tech": '["python","react","docker"]',
         "description": "Fully remote team", "regions": "worldwide", "remote_policy": "fully-remote",
         "team_size": 20, "best_job_score": None, "is_hiring": 0}
    score, reasons = co.score_company(c, PROFILE, {}, SKILLS)
    assert score >= 55 and any(r.startswith("stack") for r in reasons)

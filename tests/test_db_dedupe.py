from datetime import datetime, timedelta, timezone

from src import db
from src.sources import prune_old, save_jobs
from src.sources.base import Job

NOW = datetime(2026, 11, 28, tzinfo=timezone.utc)


def _job(**kw):
    base = dict(source="wwr", url="https://wwr/1", title="Backend Engineer", company="Acme Inc",
                posted_at=NOW - timedelta(days=2))
    base.update(kw)
    return Job(**base)


def test_dedupe_by_url_and_company_title(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    ins, dup = save_jobs(conn, [_job()], NOW, 6000)
    assert (ins, dup) == (1, 0)
    # same URL again
    assert save_jobs(conn, [_job()], NOW, 6000) == (0, 1)
    # same company+title from another source, different URL -> duplicate, fills missing domain
    assert save_jobs(conn, [_job(source="himalayas", url="https://h/9", company="ACME", company_domain="acme.io",
                                 title="Backend Engineer (m/w/d)")], NOW, 6000) == (0, 1)
    row = conn.execute("SELECT * FROM jobs").fetchone()
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    assert row["company_domain"] == "acme.io"
    assert "himalayas" in row["seen_in_sources"] and "wwr" in row["seen_in_sources"]


def test_description_truncated(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    save_jobs(conn, [_job(description="x" * 100)], NOW, 10)
    assert conn.execute("SELECT length(description) FROM jobs").fetchone()[0] == 10


def test_prune_keeps_referenced_jobs(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    save_jobs(conn, [_job(url="https://a", title="Old One", posted_at=NOW - timedelta(days=40)),
                     _job(url="https://b", title="Old Two", posted_at=NOW - timedelta(days=40)),
                     _job(url="https://c", title="New", posted_at=NOW - timedelta(days=1))], NOW, 6000)
    conn.execute("CREATE TABLE contacts (id INTEGER PRIMARY KEY, job_id INTEGER)")
    old_two = conn.execute("SELECT id FROM jobs WHERE url='https://b'").fetchone()[0]
    conn.execute("INSERT INTO contacts (job_id) VALUES (?)", (old_two,))
    assert prune_old(conn, NOW - timedelta(days=30)) == 1
    urls = sorted(r[0] for r in conn.execute("SELECT url FROM jobs"))
    assert urls == ["https://b", "https://c"]


def test_fetch_time_rejects_are_stored_dropped_without_description(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    save_jobs(conn, [_job(title="Account Executive", description="long text")], NOW, 6000,
              drop_reason="not a target role")
    row = conn.execute("SELECT status, drop_reason, description, filtered_at FROM jobs").fetchone()
    assert row["status"] == "dropped" and row["drop_reason"] == "not a target role"
    assert row["description"] is None and row["filtered_at"]

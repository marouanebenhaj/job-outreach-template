"""Phase 7: sending (never touches the network: SMTP is a fake)."""
import smtplib
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from email.policy import default as default_policy

import pytest

from src import config, drafts as dr, sender as sd
from tests.test_drafts import _setup, conn  # noqa: F401  (fixture)

MONDAY_EU_MORNING = datetime(2026, 11, 30, 7, 30, tzinfo=timezone.utc)    # 08:30 Tunis, Monday
FRIDAY = datetime(2026, 12, 4, 7, 30, tzinfo=timezone.utc)
ME = "me@example.com"


class FakeSMTP:
    def __init__(self, fail=None):
        self.sent, self.fail = [], list(fail or [])

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def send(self, msg):
        if self.fail:
            err = self.fail.pop(0)
            if err:
                raise err
        self.sent.append(msg)


def _env(monkeypatch, **values):
    base = {"GMAIL_ADDRESS": ME, "GMAIL_APP_PASSWORD": "x", "DRY_RUN": "false", "GITHUB_ACTIONS": "true",
            "PAUSED": "false"}
    base.update(values)
    monkeypatch.setattr(config, "env", lambda name, default=None: base.get(name, default))


def _clock(start, step_s=1.0):
    t = {"now": start}

    def now():
        t["now"] += timedelta(seconds=step_s)
        return t["now"]
    return now


def _ready(conn):
    _setup(conn)
    dr.draft_all(conn)
    sd.init_schema(conn)


def run(conn, smtp=None, start=MONDAY_EU_MORNING, **kw):
    kw.setdefault("ignore_window", True)
    return sd.send_queued(conn, now_fn=_clock(start), sleep_fn=lambda s: None, smtp_factory=smtp or FakeSMTP(), **kw)


# ------------------------------------------------------------------ modes

def test_mode_decision(monkeypatch):
    _env(monkeypatch, PAUSED="true")
    assert sd.decide_mode(False, None)[0] == "paused"
    _env(monkeypatch)
    assert sd.decide_mode(True, None)[0] == "dry_run"
    assert sd.decide_mode(False, ME)[0] == "test"
    assert sd.decide_mode(False, None)[0] == "live"
    _env(monkeypatch, DRY_RUN="")                              # unset -> dry run (safe default)
    assert sd.decide_mode(False, None)[0] == "dry_run"
    _env(monkeypatch, GITHUB_ACTIONS="")                       # local machine -> never live
    assert sd.decide_mode(False, None) == ("dry_run", "live sending only runs on GitHub Actions")


def test_paused_sends_nothing(conn, monkeypatch):
    _ready(conn)
    _env(monkeypatch, PAUSED="true")
    smtp = FakeSMTP()
    out = run(conn, smtp)
    assert out["stopped_by"] == "PAUSED" and smtp.sent == [] and out["sent"] == 0
    assert conn.execute("SELECT COUNT(*) FROM outreach").fetchone()[0] == 0


def test_dry_run_records_but_never_calls_smtp(conn, monkeypatch):
    _ready(conn)
    _env(monkeypatch, DRY_RUN="true")
    smtp = FakeSMTP()
    out = run(conn, smtp)
    assert out["mode"] == "dry_run" and out["sent"] == 2 and smtp.sent == []
    assert {r[0] for r in conn.execute("SELECT status FROM drafts")} == {"queued"}         # still queued
    assert {r[0] for r in conn.execute("SELECT status FROM contacts")} == {"verified"}
    assert list((config.EXPORTS_DIR / "dry_run").rglob("*.eml"))


def test_live_send_marks_sent_and_writes_eml_without_the_cv(conn, monkeypatch):
    _ready(conn)
    _env(monkeypatch)
    smtp = FakeSMTP()
    out = run(conn, smtp)
    assert out["mode"] == "live" and out["sent"] == 2 and len(smtp.sent) == 2
    first = smtp.sent[0]
    assert first["To"] == "jobs@acme.io" and first["Message-ID"]                       # job emails go first
    assert [p.get_filename() for p in first.iter_attachments()] == [sd.attachment_name(config.ROOT / "assets/cv.pdf")]
    assert sd.attachment_name(config.ROOT / "assets/cv.pdf").endswith("_CV.pdf")
    rows = conn.execute("SELECT stage, status, mode, message_id, eml_path FROM outreach").fetchall()
    assert {(r["stage"], r["status"], r["mode"]) for r in rows} == {("initial", "sent", "live")}
    assert {r[0] for r in conn.execute("SELECT status FROM drafts")} == {"sent"}
    assert {r[0] for r in conn.execute("SELECT status FROM contacts")} == {"contacted"}
    eml = sorted((config.EXPORTS_DIR / "sent").rglob("*.eml"))
    assert [p.name for p in eml] == ["acme_job_initial.eml", "beta_cold_initial.eml"]
    saved = message_from_bytes(eml[0].read_bytes(), policy=default_policy)
    assert saved["Message-ID"] == first["Message-ID"]
    assert b"%PDF" not in eml[0].read_bytes() and b"attachment omitted from the repo copy" in eml[0].read_bytes()
    assert run(conn, smtp)["stopped_by"] == "nothing queued"                            # never twice


def test_test_mode_only_to_own_address(conn, monkeypatch):
    _ready(conn)
    _env(monkeypatch)
    smtp = FakeSMTP()
    out = run(conn, smtp, test_to="someone@else.com")
    assert out["sent"] == 0 and "own address" in out["stopped_by"] and smtp.sent == []
    out = run(conn, smtp, test_to=ME, start=FRIDAY)                                     # any day
    assert out["sent"] == 1 and smtp.sent[0]["To"] == ME
    assert smtp.sent[0]["Subject"].startswith("[TEST -> jobs@acme.io] Application:")
    assert {r[0] for r in conn.execute("SELECT status FROM drafts")} == {"queued"}
    assert conn.execute("SELECT mode FROM outreach").fetchone()[0] == "test"


# ------------------------------------------------------------------ limits

def test_not_on_friday(conn, monkeypatch):
    _ready(conn)
    _env(monkeypatch)
    out = run(conn, start=FRIDAY)
    assert out["sent"] == 0 and "not a sending day" in out["stopped_by"]


def test_daily_cap_ramp_and_max(conn, monkeypatch):
    _ready(conn)
    _env(monkeypatch)
    assert sd.daily_cap(conn, MONDAY_EU_MORNING) == 15
    conn.execute("""INSERT INTO outreach (contact_id, stage, to_email, sent_at, status, mode)
                    VALUES (1, 'initial', 'x@y.z', '2026-11-01T08:00:00Z', 'sent', 'live')""")
    assert sd.daily_cap(conn, MONDAY_EU_MORNING) == 20                                  # 29 days after the first
    st = config.settings()
    monkeypatch.setattr(sd.config, "settings", lambda: {**st, "sending": {**st["sending"], "daily_new_emails_after": 40}})
    assert sd.daily_cap(conn, MONDAY_EU_MORNING) == 25                                  # never above the max


def test_cap_counts_todays_live_emails(conn, monkeypatch):
    _ready(conn)
    _env(monkeypatch)
    for i in range(14):
        conn.execute("""INSERT INTO outreach (contact_id, stage, to_email, sent_at, status, mode)
                        VALUES (99, 'initial', ?, '2026-11-30T06:00:00Z', 'sent', 'live')""", (f"a{i}@x.io",))
    out = run(conn)
    assert out["cap"] == 1 and out["sent"] == 1 and out["stopped_by"] == "daily cap"


def test_time_cap_leaves_the_rest_queued(conn, monkeypatch):
    _ready(conn)
    _env(monkeypatch)
    out = sd.send_queued(conn, now_fn=_clock(MONDAY_EU_MORNING, step_s=60 * 60), sleep_fn=lambda s: None,
                         smtp_factory=FakeSMTP(), ignore_window=True)
    assert out["sent"] == 1 and out["stopped_by"].startswith("time cap")
    assert conn.execute("SELECT COUNT(*) FROM drafts WHERE status='queued'").fetchone()[0] == 1


def test_random_gap_between_live_emails(conn, monkeypatch):
    _ready(conn)
    _env(monkeypatch)
    waits = []
    sd.send_queued(conn, now_fn=_clock(MONDAY_EU_MORNING), sleep_fn=waits.append, smtp_factory=FakeSMTP(),
                   ignore_window=True)
    assert len(waits) == 1 and 60 <= waits[0] <= 180


def test_morning_window(conn, monkeypatch):
    _ready(conn)
    _env(monkeypatch)
    out = run(conn, start=datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc), ignore_window=False)
    assert out["sent"] == 0 and out["skipped_window"] == 2                              # Europe afternoon
    assert sd.in_window("americas", datetime(2026, 11, 30, 14, 0, tzinfo=timezone.utc))
    assert not sd.in_window("europe", datetime(2026, 11, 30, 14, 0, tzinfo=timezone.utc))


@pytest.mark.parametrize("company,job,region", [
    ({"domain": "x.io"}, {"description": "Headquarters: Remote - US\nWe build"}, "americas"),
    ({"domain": "x.io"}, {"description": "", "location_text": "REMOTE (Canada)"}, "americas"),
    ({"domain": "x.io", "regions": "Germany, Europe, Remote"}, None, "europe"),
    ({"domain": "x.in", "regions": "worldwide"}, None, "asia_pacific"),
    ({"domain": "x.io", "regions": "worldwide", "description": "Tools for us and our users."}, None, "europe"),
])
def test_likely_region(company, job, region):
    assert sd.likely_region(company, job) == region


# ------------------------------------------------------------------ re-checks and kill switches

def test_recheck_before_sending(conn, monkeypatch):
    _ready(conn)
    _env(monkeypatch)
    conn.execute("INSERT INTO do_not_contact (email, domain, reason, added_at) VALUES (NULL, 'beta.dev', 'opt-out', 't')")
    conn.commit()
    smtp = FakeSMTP()
    out = run(conn, smtp)
    assert [m["To"] for m in smtp.sent] == ["jobs@acme.io"]
    assert any("beta.dev" in s and "do-not-contact" in s for s in out["skipped_checks"])
    assert conn.execute("SELECT status FROM drafts WHERE to_email='hello@beta.dev'").fetchone()[0] == "superseded"


def test_three_smtp_errors_halt_and_alert(conn, monkeypatch):
    _ready(conn)
    _env(monkeypatch)
    conn.execute("UPDATE contacts SET status='verified'")
    err = smtplib.SMTPServerDisconnected("gone")
    smtp = FakeSMTP(fail=[err, err, None])                         # 2 errors (only 2 drafts) then alert works
    monkeypatch.setitem(config.settings()["kill_switches"], "max_consecutive_smtp_errors", 2)
    out = run(conn, smtp)
    assert out["stopped_by"].startswith("kill switch: 2 SMTP errors in a row")
    assert out["alerts"] == [True] and smtp.sent[0]["Subject"].startswith("[job-outreach] ALERT")
    assert smtp.sent[0]["X-JobSearch-Report"] == "alert" and smtp.sent[0]["To"] == ME
    assert sd.kv_get(conn, "sending_halted")
    assert "halted since" in run(conn, FakeSMTP())["stopped_by"]                        # stays halted
    sd.clear_halt(conn)
    assert run(conn, FakeSMTP())["sent"] == 2


def test_bounce_rate_kill_switch(conn, monkeypatch):
    _ready(conn)
    _env(monkeypatch)
    for i in range(50):
        conn.execute("""INSERT INTO outreach (contact_id, stage, to_email, sent_at, status, mode)
                        VALUES (99, 'initial', ?, '2026-11-20T08:00:00Z', ?, 'live')""",
                     (f"a{i}@x.io", "bounced" if i < 1 else "sent"))
    assert sd.bounce_reason(conn) is None                                                # 1/50 = 2%
    conn.execute("UPDATE outreach SET status='bounced' WHERE to_email='a1@x.io'")
    assert "4.0%" in sd.bounce_reason(conn)                                              # 2/50 = 4% > 3%
    smtp = FakeSMTP()
    out = run(conn, smtp)
    assert out["sent"] == 0 and out["stopped_by"].startswith("kill switch: bounce rate")
    assert [m["Subject"] for m in smtp.sent] == ["[job-outreach] ALERT: sending stopped: high bounce rate"]
    assert sd.kv_get(conn, "sending_halted")


def test_bounce_switch_needs_a_minimum_sample(conn, monkeypatch):
    _ready(conn)
    for i in range(10):
        conn.execute("""INSERT INTO outreach (contact_id, stage, to_email, sent_at, status, mode)
                        VALUES (99, 'initial', ?, '2026-11-20T08:00:00Z', 'bounced', 'live')""", (f"a{i}@x.io",))
    assert sd.bounce_reason(conn) is None                                                # < 20 live emails


def test_test_mode_with_chosen_drafts(conn, monkeypatch):
    _ready(conn)
    _env(monkeypatch)
    cold = conn.execute("SELECT id FROM drafts WHERE stage='cold_initial'").fetchone()[0]
    smtp = FakeSMTP()
    out = run(conn, smtp, test_to=ME, draft_ids=[cold])
    assert out["sent"] == 1 and "hello@beta.dev" in smtp.sent[0]["Subject"]
    assert "only works with --test-to" in run(conn, FakeSMTP(), draft_ids=[cold])["stopped_by"]

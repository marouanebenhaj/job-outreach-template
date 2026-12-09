"""Phase 10: daily report + tracker.csv (SMTP is a fake; nothing leaves the machine)."""
import csv
from datetime import datetime, timezone

from src import config, report as rp
from tests.test_drafts import conn  # noqa: F401  (fixture)
from tests.test_phase8 import TUESDAY_NEXT_WEEK, _check, _mail, _sent
from tests.test_sender import ME, FakeSMTP, _env, _ready, run

MONDAY_AFTERNOON = datetime(2026, 11, 30, 13, 30, tzinfo=timezone.utc)


def _report(conn, now, smtp=None, daily=True):
    return rp.run_report(conn, now_fn=lambda: now, smtp_factory=smtp or FakeSMTP(), daily=daily)


def test_template_variables_are_all_known():
    vals = {k: k.upper() for k in rp.REPORT_VARS}
    subject, body = rp.render_report(vals)
    assert subject.startswith("[job-outreach] DATE") and "ATTENTION_BLOCK" in body and "RUN_URL" in body


def test_dry_run_report_is_a_file_only(conn, monkeypatch):
    _env(monkeypatch, DRY_RUN="true")
    _ready(conn)
    run(conn, FakeSMTP())                       # dry run: 2 would be sent
    smtp = FakeSMTP()
    out = _report(conn, MONDAY_AFTERNOON, smtp)
    assert smtp.sent == [] and out["email"].startswith("not emailed (dry_run")
    text = out["file"].read_text(encoding="utf-8")
    assert out["file"].name == "2026-11-30.txt"
    assert text.startswith("Subject: [job-outreach] Mon 2026-11-30: 0 (dry run, 2 would be) sent, 0 replies | DRY RUN")
    assert "DRY RUN: nothing was emailed" in text and "Would have sent 2" in text
    assert "NEXT SENDING DAY (Tue 2026-12-01)" in text
    rows = list(csv.DictReader(open(out["tracker"], encoding="utf-8")))
    assert rows == []                           # the tracker only lists real (live) emails


def test_live_report_emailed_once_per_day_and_tracker(conn, monkeypatch):
    sent = _sent(conn, monkeypatch)
    reply = _mail("Jane Doe <jane@acme.io>", "Re: x", "Happy to chat, are you free Thursday?",
                  In_Reply_To=sent["jobs@acme.io"]["message_id"])
    _check(conn, [reply])
    smtp = FakeSMTP()
    out = _report(conn, TUESDAY_NEXT_WEEK, smtp)
    assert out["email"] == f"emailed to {ME}" and len(smtp.sent) == 1
    msg = smtp.sent[0]
    assert msg["X-JobSearch-Report"] == "report" and msg["To"] == ME and not list(msg.iter_attachments())
    assert "1 replies" in msg["Subject"] and "DRY RUN" not in msg["Subject"]
    body = msg.get_content()
    assert "1 new reply to answer yourself: Acme" in body
    assert '"Happy to chat, are you free Thursday?"' in body

    again = FakeSMTP()
    assert _report(conn, TUESDAY_NEXT_WEEK, again)["email"] == "not emailed (already emailed today)"
    assert again.sent == []
    manual = FakeSMTP()
    assert "manual run" in _report(conn, TUESDAY_NEXT_WEEK, manual, daily=False)["email"] and manual.sent == []

    rows = {r["company"]: r for r in csv.DictReader(open(out["tracker"], encoding="utf-8"))}
    assert set(rows) == {"Acme", "Beta"}
    assert rows["Acme"]["status"] == "replied" and rows["Acme"]["type"] == "job"
    assert rows["Acme"]["job_title"] == "Backend Engineer" and rows["Acme"]["first_email"] == "2026-11-30"
    assert rows["Acme"]["last_reply_kind"] == "reply" and rows["Acme"]["last_reply_from"] == "jane@acme.io"
    assert rows["Beta"]["status"] == "sent" and rows["Beta"]["type"] == "cold"


def test_report_policy_never_and_reply_marker(conn, monkeypatch):
    sent = _sent(conn, monkeypatch)
    st = dict(config.settings())
    st["report"] = {"email": "never"}
    monkeypatch.setattr(config, "settings", lambda: st)
    smtp = FakeSMTP()
    assert "never" in _report(conn, TUESDAY_NEXT_WEEK, smtp)["email"] and smtp.sent == []
    # a reply already shown in a daily report is not listed again the next day
    _check(conn, [_mail("jobs@acme.io", "Re: x", "Thanks, we'll look.", In_Reply_To=sent["jobs@acme.io"]["message_id"])])
    first = _report(conn, TUESDAY_NEXT_WEEK.replace(hour=14))
    nxt = _report(conn, TUESDAY_NEXT_WEEK.replace(day=9, hour=14))
    assert "Replies: 1" in first["body"] and "Replies: none." in nxt["body"]


def test_halt_and_review_show_up(conn, monkeypatch):
    _env(monkeypatch, DRY_RUN="true")
    _ready(conn)
    from src.sender import kv_set

    kv_set(conn, "sending_halted", {"reason": "3 SMTP errors in a row", "at": "2026-11-30T07:00:00Z"})
    conn.execute("UPDATE drafts SET status = 'needs_review', review_reason = 'no confirmed skill' WHERE stage = 'cold_initial'")
    conn.commit()
    out = _report(conn, MONDAY_AFTERNOON)
    assert "| HALTED" in out["subject"]
    assert "SENDING HALTED since 2026-11-30T07:00:00Z: 3 SMTP errors in a row" in out["body"]
    assert "1 draft need your review" in out["body"] and "Beta" in out["body"]

"""Phase 8: follow-ups, reply/bounce/opt-out detection, forget. No network: SMTP and IMAP are fakes."""
from datetime import date, datetime, timezone
from email.message import EmailMessage

from src import config, contacts as ct, followups as fu, forget as fg, replies as rp
from tests.test_drafts import conn  # noqa: F401  (fixture)
from tests.test_sender import ME, MONDAY_EU_MORNING, FakeSMTP, _env, _ready, run

TUESDAY_NEXT_WEEK = datetime(2026, 12, 8, 7, 30, tzinfo=timezone.utc)      # 6 business days after Mon 30 Nov
FOOTER = "If this isn't relevant, just reply and I won't follow up."


def _sent(conn, monkeypatch):
    """Both initial drafts sent live on Monday 30 Nov; returns {to_email: outreach row}."""
    _env(monkeypatch)
    _ready(conn)
    run(conn, FakeSMTP())
    return {r["to_email"]: dict(r) for r in conn.execute("SELECT * FROM outreach WHERE mode = 'live'")}


# ------------------------------------------------------------------ business days + scheduling

def test_add_business_days_skips_weekends():
    assert fu.add_business_days(date(2026, 11, 30), 6) == date(2026, 12, 8)     # Mon -> Tue next week
    assert fu.add_business_days(date(2026, 12, 4), 1) == date(2026, 12, 7)      # Fri -> Mon
    assert fu.add_business_days(date(2026, 12, 8), 10) == date(2026, 12, 22)


def test_followup1_only_when_due_and_threaded(conn, monkeypatch):
    sent = _sent(conn, monkeypatch)
    assert len(sent) == 2
    out = fu.schedule_followups(conn, today=date(2026, 12, 7))
    assert out["created"]["followup1"] == 0 and out["not_due"] == 2
    out = fu.schedule_followups(conn, today=date(2026, 12, 8))
    assert out["created"]["followup1"] == 2
    rows = {r["to_email"]: dict(r) for r in conn.execute("SELECT * FROM drafts WHERE stage = 'followup1'")}
    job = rows["jobs@acme.io"]
    assert job["subject"] == "Re: " + sent["jobs@acme.io"]["subject"]
    assert "about the Backend Engineer role at Acme" in job["body"]
    assert "remote engineering roles at Beta" in rows["hello@beta.dev"]["body"]
    assert job["attachments"] == "[]" and job["status"] == "queued" and job["body"].rstrip().endswith(FOOTER)
    assert job["parent_outreach_id"] == sent["jobs@acme.io"]["id"]
    assert fu.schedule_followups(conn, today=date(2026, 12, 9))["created"]["followup1"] == 0   # never twice

    smtp = FakeSMTP()
    res = run(conn, smtp, start=TUESDAY_NEXT_WEEK)
    assert res["sent"] == 2 and {e["stage"] for e in res["emails"]} == {"followup1"}
    msg = next(m for m in smtp.sent if m["To"] == "jobs@acme.io")
    assert msg["In-Reply-To"] == sent["jobs@acme.io"]["message_id"]
    assert msg["References"] == sent["jobs@acme.io"]["message_id"]
    assert not list(msg.iter_attachments())
    o = conn.execute("SELECT * FROM outreach WHERE stage = 'fu1' AND to_email = 'jobs@acme.io'").fetchone()
    assert o["status"] == "sent" and o["in_reply_to"] == sent["jobs@acme.io"]["message_id"]

    # followup2: 10 business days after fu1 (Tue 8 Dec -> Tue 22 Dec), References carry the whole thread
    assert fu.schedule_followups(conn, today=date(2026, 12, 21))["created"]["followup2"] == 0
    assert fu.schedule_followups(conn, today=date(2026, 12, 22))["created"]["followup2"] == 2
    smtp2 = FakeSMTP()
    run(conn, smtp2, start=datetime(2026, 12, 22, 7, 30, tzinfo=timezone.utc))
    m2 = next(m for m in smtp2.sent if m["To"] == "jobs@acme.io")
    assert m2["In-Reply-To"] == o["message_id"]
    assert m2["References"] == f"{sent['jobs@acme.io']['message_id']} {o['message_id']}"
    assert "One last note" in m2.get_content()
    assert fu.schedule_followups(conn, today=date(2027, 2, 1))["created"] == {"followup1": 0, "followup2": 0}


def _reserve(monkeypatch, n):
    st = dict(config.settings())
    st["followups"] = dict(st["followups"], reserved_slots_per_day=n)
    monkeypatch.setattr(config, "settings", lambda: st)


def test_new_emails_go_first_unless_slots_reserved(conn, monkeypatch):
    _sent(conn, monkeypatch)
    _reserve(monkeypatch, 0)
    fu.schedule_followups(conn, today=date(2026, 12, 8))
    # two fresh initial drafts for two new companies
    from src import companies as co, drafts as dr

    for n in ("gamma", "delta"):
        cid = co.upsert_company(conn, {"name": n.title(), "domain": f"{n}.io", "team_size": 10,
                                       "tech": ["python"], "description": f"{n.title()} builds billing software."},
                                "remoteintech")
        conn.execute("UPDATE companies SET outreach_type='cold', score=60 WHERE id=?", (cid,))
        ct.add_contact(conn, cid, f"jobs@{n}.io", "website", f"https://{n}.io/careers")
    conn.execute("UPDATE contacts SET status='verified', priority=1 WHERE status='new'")
    conn.commit()
    dr.draft_all(conn)
    res = run(conn, FakeSMTP(), start=TUESDAY_NEXT_WEEK, limit=2)
    assert [e["stage"] for e in res["emails"]] == ["cold_initial", "cold_initial"]

    conn.execute("UPDATE drafts SET status='queued' WHERE stage='cold_initial' AND to_email LIKE 'jobs@%' "
                 "AND to_email IN ('jobs@gamma.io','jobs@delta.io')")
    conn.execute("DELETE FROM outreach WHERE to_email IN ('jobs@gamma.io','jobs@delta.io')")
    conn.execute("UPDATE contacts SET status='verified' WHERE email IN ('jobs@gamma.io','jobs@delta.io')")
    conn.commit()
    _reserve(monkeypatch, 1)
    res = run(conn, FakeSMTP(), start=TUESDAY_NEXT_WEEK, limit=2)
    assert sorted(e["stage"] for e in res["emails"]) == ["cold_initial", "followup1"]


def test_followup_stops_when_company_replied(conn, monkeypatch):
    sent = _sent(conn, monkeypatch)
    fu.schedule_followups(conn, today=date(2026, 12, 8))
    conn.execute("UPDATE outreach SET status = 'replied' WHERE id = ?", (sent["jobs@acme.io"]["id"],))
    conn.commit()
    res = run(conn, FakeSMTP(), start=TUESDAY_NEXT_WEEK)
    assert [e["to"] for e in res["emails"]] == ["hello@beta.dev"]
    d = conn.execute("SELECT status, review_reason FROM drafts WHERE stage='followup1' AND to_email='jobs@acme.io'").fetchone()
    assert d["status"] == "superseded" and "previous email is replied" in d["review_reason"]


# ------------------------------------------------------------------ inbox messages

def _mail(frm, subject, body, **headers):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = frm, ME, subject
    m["Message-ID"] = headers.pop("msgid", f"<{abs(hash((frm, subject, body)))}@mail.test>")
    m["Date"] = "Tue, 08 Dec 2026 10:00:00 +0000"
    for k, v in headers.items():
        m[k.replace("_", "-")] = v
    m.set_content(body)
    return m


def _bounce(rcpt, orig_msgid, status="5.1.1", action="failed"):
    m = EmailMessage()
    m["From"] = "Mail Delivery Subsystem <mailer-daemon@googlemail.com>"
    m["To"], m["Subject"] = ME, "Delivery Status Notification (Failure)"
    m["Message-ID"] = f"<dsn-{status}-{rcpt}@google.test>"
    m.set_content(f"Address not found: {rcpt}")
    m.make_mixed()
    m.replace_header("Content-Type", 'multipart/report; report-type="delivery-status"')
    dsn = EmailMessage()
    dsn.set_content(f"Reporting-MTA: dns; googlemail.com\n\nFinal-Recipient: rfc822; {rcpt}\nAction: {action}\n"
                    f"Status: {status}\n")
    m.attach(dsn)
    orig = EmailMessage()
    orig.set_content(f"Message-ID: {orig_msgid}\nTo: {rcpt}\nSubject: x\n")
    orig.replace_header("Content-Type", "text/rfc822-headers")
    m.attach(orig)
    return m


class FakeIMAP:
    def __init__(self, msgs):
        self.msgs = [m.as_bytes() for m in msgs]

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def since(self, day):
        return [str(i).encode() for i in range(len(self.msgs))]

    def fetch(self, uid):
        return self.msgs[int(uid)]


def _check(conn, msgs, **kw):
    return rp.check_replies(conn, imap_factory=FakeIMAP(msgs), now_fn=lambda: TUESDAY_NEXT_WEEK, **kw)


def test_classification(conn, monkeypatch):
    sent = _sent(conn, monkeypatch)
    acme = sent["jobs@acme.io"]
    own = {ME}
    cases = [
        (_mail("Jane <jane@acme.io>", "Re: x", "Sounds great, let's talk Thursday.\n\nOn Mon, someone wrote:\n> "
               + FOOTER, In_Reply_To=acme["message_id"]), "reply"),
        (_mail("jobs@acme.io", "Re: x", "Please remove me from your list."), "opt_out"),
        (_mail("jobs@acme.io", "Re: x", "We're not interested, thanks."), "opt_out"),
        (_mail("jobs@acme.io", "Automatic reply: x", "I'm away until Monday.", Auto_Submitted="auto-replied"),
         "auto_reply"),
        (_mail("hr@acme.io", "Re: " + acme["subject"], "Forwarded to our CTO."), "reply"),      # domain + subject
        (_mail("news@acme.io", "Our December newsletter", "New features!"), "unmatched"),      # domain only
        (_mail("someone@else.com", "Hello", "Unrelated"), "unmatched"),
        (_mail(ME, "[job-outreach] daily report", "report", X_JobSearch_Report="report"), "own"),
        (_bounce("jobs@acme.io", acme["message_id"]), "bounce"),
        (_bounce("jobs@acme.io", acme["message_id"], "4.4.1", "delayed"), "bounce_soft"),
    ]
    for msg, kind in cases:
        from email import message_from_bytes
        from email.policy import default

        parsed = message_from_bytes(msg.as_bytes(), policy=default)
        assert rp.classify(conn, parsed, own)["kind"] == kind, (msg["From"], msg["Subject"])


def test_quoted_footer_is_not_an_opt_out():
    text = "Thanks Sam, can you do a call Friday?\n\nOn Mon, 30 Nov 2026 Sam wrote:\n> Hi\n> " + FOOTER
    assert rp.new_text(text) == "Thanks Sam, can you do a call Friday?"
    assert not rp.OPT_OUT_RX.search(rp.new_text(text))


def test_reply_stops_company_and_lists_it(conn, monkeypatch):
    sent = _sent(conn, monkeypatch)
    fu.schedule_followups(conn, today=date(2026, 12, 8))
    reply = _mail("Jane <jane@acme.io>", "Re: x", "Let's talk!", In_Reply_To=sent["jobs@acme.io"]["message_id"])
    out = _check(conn, [reply])
    assert out["new"] == 1 and out["matched"][0]["kind"] == "reply"
    assert conn.execute("SELECT status FROM outreach WHERE to_email='jobs@acme.io'").fetchone()[0] == "replied"
    assert conn.execute("SELECT status FROM drafts WHERE stage='followup1' AND to_email='jobs@acme.io'").fetchone()[0] \
        == "superseded"
    assert conn.execute("SELECT status FROM drafts WHERE stage='followup1' AND to_email='hello@beta.dev'").fetchone()[0] \
        == "queued"
    assert ct.in_dnc(conn, "anyone@acme.io") and not ct.in_dnc(conn, "x@beta.dev")
    assert _check(conn, [reply])["new"] == 0                     # same message twice: processed once
    assert conn.execute("SELECT COUNT(*) FROM replies").fetchone()[0] == 1


def test_hard_bounce_marks_and_feeds_kill_switch(conn, monkeypatch):
    sent = _sent(conn, monkeypatch)
    out = _check(conn, [_bounce("hello@beta.dev", sent["hello@beta.dev"]["message_id"]),
                        _bounce("jobs@acme.io", sent["jobs@acme.io"]["message_id"], "4.2.2", "delayed")])
    assert out["kinds"] == {"bounce": 1, "bounce_soft": 1}
    o = {r["to_email"]: r["status"] for r in conn.execute("SELECT to_email, status FROM outreach")}
    assert o == {"hello@beta.dev": "bounced", "jobs@acme.io": "sent"}
    k = conn.execute("SELECT status, reject_reason FROM contacts WHERE email='hello@beta.dev'").fetchone()
    assert tuple(k) == ("rejected", "bounced")
    assert ct.in_dnc(conn, "hello@beta.dev") and not ct.in_dnc(conn, "other@beta.dev")   # address only
    assert fu.schedule_followups(conn, today=date(2026, 12, 8))["created"]["followup1"] == 1


def test_dry_run_and_no_live_email(conn, monkeypatch):
    _env(monkeypatch)
    _ready(conn)
    assert _check(conn, [])["status"] == "skipped"                # nothing sent yet: no IMAP at all
    run(conn, FakeSMTP())
    msgid = conn.execute("SELECT message_id FROM outreach WHERE to_email='jobs@acme.io'").fetchone()[0]
    out = _check(conn, [_mail("jobs@acme.io", "Re: x", "No thanks.", In_Reply_To=msgid)], dry_run=True)
    assert out["matched"][0]["kind"] == "opt_out"
    assert conn.execute("SELECT COUNT(*) FROM replies").fetchone()[0] == 0
    assert conn.execute("SELECT status FROM outreach WHERE to_email='jobs@acme.io'").fetchone()[0] == "sent"


def test_imap_error_is_reported_not_raised(conn, monkeypatch):
    _sent(conn, monkeypatch)

    def boom():
        raise OSError("network down")
    out = rp.check_replies(conn, imap_factory=boom, now_fn=lambda: TUESDAY_NEXT_WEEK)
    assert out["status"] == "error" and "OSError" in out["message"]


# ------------------------------------------------------------------ do-not-contact + forget

def test_add_dnc_address_vs_domain(conn):
    ct.add_dnc(conn, "a@gmail.com", "gmail.com", "opt-out")             # free-mail: never the whole domain
    ct.add_dnc(conn, "b@bounce.io", None, "bounced")
    ct.add_dnc(conn, None, "blocked.io", "manual")
    assert ct.in_dnc(conn, "a@gmail.com") and not ct.in_dnc(conn, "z@gmail.com")
    assert ct.in_dnc(conn, "b@bounce.io") and not ct.in_dnc(conn, "c@bounce.io")
    assert ct.in_dnc(conn, "anyone@blocked.io")
    ct.add_dnc(conn, "b@bounce.io", "bounce.io", "opted out")           # upgrade an address row to the domain
    assert ct.in_dnc(conn, "c@bounce.io")


def test_forget(conn, monkeypatch, tmp_path):
    sent = _sent(conn, monkeypatch)
    real_config = config.CONFIG_DIR
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path / "config")
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "manual_contacts.csv").write_text(
        "name,title,company,domain,email,source,notes\nJ,CTO,Acme,acme.io,jobs@acme.io,x,\nK,,B,b.io,k@b.io,x,\n",
        encoding="utf-8")
    eml = tmp_path / "exports" / "sent" / "acme.eml"
    eml.parent.mkdir(parents=True, exist_ok=True)
    eml.write_text("x")
    conn.execute("UPDATE outreach SET eml_path = 'exports/sent/acme.eml' WHERE id = ?", (sent["jobs@acme.io"]["id"],))
    conn.commit()
    out = fg.forget(conn, "Jobs@Acme.io")
    assert out["contacts"] == 1 and "exports/sent/acme.eml" in out["files_deleted"] and out["manual_csv_rows"] == 1
    assert not eml.exists()
    assert "k@b.io" in (tmp_path / "config" / "manual_contacts.csv").read_text(encoding="utf-8")
    assert ct.in_dnc(conn, "jobs@acme.io") and not ct.in_dnc(conn, "other@acme.io")
    k = conn.execute("SELECT status, name FROM contacts WHERE email='jobs@acme.io'").fetchone()
    assert tuple(k) == ("rejected", None)
    assert conn.execute("SELECT body FROM drafts WHERE to_email='jobs@acme.io'").fetchone()[0] == "[forgotten]"
    assert conn.execute("SELECT COUNT(*) FROM outreach WHERE to_email='jobs@acme.io'").fetchone()[0] == 1   # caps
    monkeypatch.setattr(config, "CONFIG_DIR", real_config)                                     # templates
    assert fu.schedule_followups(conn, today=date(2026, 12, 8))["created"]["followup1"] == 1           # only Beta
    fg.forget(conn, "hello@beta.dev", company=True)
    assert ct.in_dnc(conn, "anyone@beta.dev")

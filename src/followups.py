"""Phase 8: schedule follow-up drafts (followup1 / followup2). `send` sends them, after new emails, in the same cap.

followup1: `followups.fu1_business_days_after_initial` (6) business days (Mon-Fri, local date) after the live initial
email, if that email is still 'sent' (not bounced / replied / opted out / closed).
followup2: `followups.fu2_business_days_after_fu1` (10) business days after the live followup1, same conditions.
A sequence stops for good when ANY live email to the company is replied / opted_out / closed, the address or company
is on the do-not-contact list, the contact is no longer 'contacted' (bounce, forget) or the company was excluded.
Follow-ups reuse the initial email's subject ("Re: <subject>"), are threaded on the previous email (In-Reply-To /
References, set by the sender from `drafts.parent_outreach_id`) and never carry an attachment.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Any

from . import config

STOP_STATUSES = ("replied", "opted_out", "closed")
NEXT = {"initial": ("followup1", "fu1_business_days_after_initial", 6),
        "fu1": ("followup2", "fu2_business_days_after_fu1", 10)}


def add_business_days(d: date, n: int) -> date:
    while n > 0:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


def local_date(iso: str) -> date:

    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(config.local_tz()).date()


def stop_reason(conn: sqlite3.Connection, contact_id: int, company_id: int, parent_id: int | None,
                to_email: str) -> str | None:
    """Why this sequence must not get another email (None = it may continue)."""
    from .verify import dnc_reason

    k = conn.execute("SELECT status FROM contacts WHERE id = ?", (contact_id,)).fetchone()
    if not k or k["status"] != "contacted":
        return f"contact is now {k['status'] if k else 'gone'}"
    c = conn.execute("SELECT domain, excluded_reason FROM companies WHERE id = ?", (company_id,)).fetchone()
    if not c or c["excluded_reason"]:
        return "company excluded"
    if (r := dnc_reason(conn, to_email, c["domain"])):
        return r
    if parent_id is not None:
        p = conn.execute("SELECT status FROM outreach WHERE id = ?", (parent_id,)).fetchone()
        if not p or p["status"] != "sent":
            return f"previous email is {p['status'] if p else 'gone'}"
    stopped = conn.execute(
        f"""SELECT o.status FROM outreach o LEFT JOIN companies c ON c.id = o.company_id WHERE o.mode = 'live'
            AND o.status IN ({",".join("?" * len(STOP_STATUSES))})
            AND (o.company_id = ? OR (c.domain IS NOT NULL AND c.domain = ?)) LIMIT 1""",
        (*STOP_STATUSES, company_id, c["domain"])).fetchone()
    if stopped:
        return f"company {stopped['status'].replace('_', ' ')}"
    return None


def supersede_stopped(conn: sqlite3.Connection) -> int:
    """Unsent follow-up drafts whose sequence has stopped become superseded (with the reason)."""
    n = 0
    for d in conn.execute("""SELECT id, contact_id, company_id, parent_outreach_id, to_email FROM drafts
                             WHERE status IN ('queued', 'needs_review') AND stage IN ('followup1', 'followup2')""").fetchall():
        if (why := stop_reason(conn, d["contact_id"], d["company_id"], d["parent_outreach_id"], d["to_email"])):
            conn.execute("UPDATE drafts SET status = 'superseded', review_reason = ? WHERE id = ?", (why, d["id"]))
            n += 1
    conn.commit()
    return n


def schedule_followups(conn: sqlite3.Connection, today: date | None = None) -> dict[str, Any]:
    from .drafts import (_rel, about_text, build_email, clean_role, compile_skills, context_for, draft_text, init_schema,
                         write_draft_file)
    from .sender import init_schema as init_sender

    init_schema(conn)
    init_sender(conn)
    fst = config.settings().get("followups", {})
    today = today or datetime.now(timezone.utc).astimezone(config.local_tz()).date()
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    compiled = compile_skills(config.profile())
    stats: dict[str, Any] = {"created": {"followup1": 0, "followup2": 0}, "needs_review": [], "stopped": {},
                             "not_due": 0, "superseded": supersede_stopped(conn), "day": today.isoformat()}

    parents = conn.execute("""SELECT o.* FROM outreach o WHERE o.mode = 'live' AND o.status = 'sent'
                              AND o.stage IN ('initial', 'fu1') ORDER BY o.sent_at""").fetchall()
    for p in parents:
        p = dict(p)
        stage, key, default = NEXT[p["stage"]]
        nxt_code = "fu1" if stage == "followup1" else "fu2"
        done = conn.execute("""SELECT 1 FROM outreach WHERE mode = 'live' AND contact_id = ? AND stage = ?
                               UNION SELECT 1 FROM drafts WHERE contact_id = ? AND stage = ?
                               AND status IN ('queued', 'needs_review', 'sent')""",
                            (p["contact_id"], nxt_code, p["contact_id"], stage)).fetchone()
        if done:
            continue
        if add_business_days(local_date(p["sent_at"]), int(fst.get(key, default))) > today:
            stats["not_due"] += 1
            continue
        if (why := stop_reason(conn, p["contact_id"], p["company_id"], p["id"], p["to_email"])):
            stats["stopped"][why] = stats["stopped"].get(why, 0) + 1
            continue
        initial = conn.execute("""SELECT o.subject, o.sent_at, d.stage AS draft_stage, d.job_id FROM outreach o
                                  LEFT JOIN drafts d ON d.id = o.draft_id WHERE o.mode = 'live' AND o.contact_id = ?
                                  AND o.stage = 'initial' ORDER BY o.sent_at LIMIT 1""", (p["contact_id"],)).fetchone()
        contact = dict(conn.execute("SELECT * FROM contacts WHERE id = ?", (p["contact_id"],)).fetchone())
        job_id = initial["job_id"] if initial else None
        contact["job_id"] = job_id                    # follow-ups talk about what the FIRST email was about
        ctx = context_for(conn, contact, compiled)
        ctx["review"] = []                            # skill checks were for the initial email
        if job_id:
            job = conn.execute("SELECT title FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if job:
                ctx["values"]["about"] = about_text(config.profile(), clean_role(job["title"]), bool(ctx.get("internship")))
        else:
            ctx["values"]["about"] = about_text(config.profile(), None, bool(ctx.get("internship")))
        subject0 = (initial["subject"] if initial else p["subject"]) or ""
        while subject0.lower().startswith("re: "):
            subject0 = subject0[4:]
        d0 = local_date(initial["sent_at"] if initial else p["sent_at"])
        em = build_email(ctx, stage, original_subject=subject0, sent_date=f"{d0.day} {d0:%B}")
        path = write_draft_file(today.isoformat(), ctx["values"]["company"], stage, draft_text(p["to_email"], em))
        conn.execute("""INSERT INTO drafts (contact_id, company_id, job_id, stage, to_email, subject, body, word_count,
                        attachments, status, review_reason, file_path, created_at, parent_outreach_id)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                     (p["contact_id"], p["company_id"], job_id, stage, p["to_email"], em["subject"], em["body"],
                      em["words"], json.dumps(em["attachments"]), em["status"], em["review_reason"], _rel(path),
                      stamp, p["id"]))
        stats["created"][stage] += 1
        if em["status"] == "needs_review":
            stats["needs_review"].append({"company": ctx["values"]["company"], "email": p["to_email"],
                                          "reason": em["review_reason"]})
    conn.commit()
    stats["queued"] = {s: n for s, n in conn.execute(
        "SELECT stage, COUNT(*) FROM drafts WHERE status = 'queued' AND stage IN ('followup1', 'followup2') GROUP BY stage")}
    return stats

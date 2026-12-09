"""Phase 10: daily report (config/templates/report.txt) + exports/tracker.csv.

One report per day (user 2026-12-09): the pipeline calls `report` after the afternoon send run on sending days
(Mon-Thu) and after `prepare` on the other days (src/pipeline.py). Running `report` by hand always writes it.
Delivery: always written to exports/reports/<date>.txt (committed). Emailed to your own address (profile.report_to,
else GMAIL_ADDRESS) only as `report.email` says: live_only (default, user 2026-12-09: file only while DRY_RUN is
not false), always, never. At most one email per day (kv report_emailed_date); a re-run only rewrites the file.
The email carries `X-JobSearch-Report: report`, so the reply checker skips it.

exports/tracker.csv: one row per company that got a LIVE email: contact, job, dates of every email, status, last
reply. Rewritten by every report (dry runs never appear in it).
"""
from __future__ import annotations

import csv
import io
import json
import sqlite3
import string
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from . import config

TRACKER_FIELDS = ["company", "domain", "type", "job_title", "job_url", "contact_email", "contact_name",
                  "first_email", "followup1", "followup2", "status", "last_reply_kind", "last_reply_at",
                  "last_reply_from"]
STATUS_RANK = ["opted_out", "replied", "bounced", "closed", "sent"]
REPORT_VARS = {"date", "mode", "sent_total", "replies_total", "subject_flags", "prepare_minutes", "send_minutes",
               "alerts_block", "attention_block", "replies_block", "sent_block", "jobs_block", "companies_block",
               "contacts_block", "next_send_day", "queue_block", "commit_url", "tracker_url", "run_url"}


# ------------------------------------------------------------------ helpers

def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _day_bounds(now: datetime) -> tuple[date, str]:

    d = now.astimezone(config.local_tz()).date()
    return d, _iso(datetime.combine(d, datetime.min.time(), config.local_tz()))


def _names(rows: list[Any], key: str = "name", limit: int = 15) -> str:
    from .drafts import display_company

    names = [display_company(r[key]) for r in rows]
    more = len(names) - limit
    return ", ".join(names[:limit]) + (f" (+{more} more)" if more > 0 else "")


def _counts(pairs) -> str:
    return ", ".join(f"{k} {v}" for k, v in pairs) or "none"


def next_send_day(today: date, after_today: bool) -> date:
    days = set(config.settings().get("sending", {}).get("send_weekdays", [0, 1, 2, 3]))
    d = today + timedelta(days=1) if after_today else today
    for _ in range(8):
        if d.weekday() in days:
            return d
        d += timedelta(days=1)
    return d


def links() -> dict[str, str]:
    from . import config as c

    server, repo = c.env("GITHUB_SERVER_URL") or "https://github.com", c.env("GITHUB_REPOSITORY")
    if not repo:
        return {"commit_url": "(local run)", "tracker_url": "exports/tracker.csv", "run_url": "(local run)"}
    sha, run = c.env("GITHUB_SHA") or "", c.env("GITHUB_RUN_ID") or ""
    return {"commit_url": f"{server}/{repo}/commit/{sha}" if sha else f"{server}/{repo}/commits/main",
            "tracker_url": f"{server}/{repo}/blob/main/exports/tracker.csv",
            "run_url": f"{server}/{repo}/actions/runs/{run}" if run else f"{server}/{repo}/actions"}


# ------------------------------------------------------------------ tracker.csv

def build_tracker(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    from .drafts import display_company

    rows = []
    companies = conn.execute("""SELECT DISTINCT c.* FROM companies c JOIN outreach o ON o.company_id = c.id
                                WHERE o.mode = 'live' ORDER BY c.name""").fetchall()
    for c in companies:
        out = conn.execute("""SELECT o.*, d.job_id, d.stage AS draft_stage FROM outreach o
                              LEFT JOIN drafts d ON d.id = o.draft_id
                              WHERE o.mode = 'live' AND o.company_id = ? ORDER BY o.sent_at""", (c["id"],)).fetchall()
        first = next((o for o in out if o["stage"] == "initial"), out[0])
        k = conn.execute("SELECT email, name FROM contacts WHERE id = ?", (first["contact_id"],)).fetchone()
        job = conn.execute("SELECT title, url FROM jobs WHERE id = ?", (first["job_id"],)).fetchone() \
            if first["job_id"] else None
        statuses = {o["status"] for o in out}
        status = next((s for s in STATUS_RANK if s in statuses), out[-1]["status"])
        rep = conn.execute("""SELECT kind, received_at, detected_at, from_email FROM replies WHERE company_id = ?
                              AND kind IN ('reply', 'opt_out', 'bounce') ORDER BY detected_at DESC LIMIT 1""",
                           (c["id"],)).fetchone()
        when = {o["stage"]: o["sent_at"][:10] for o in out}
        rows.append({
            "company": display_company(c["name"]), "domain": c["domain"] or "",
            "type": "job" if first["draft_stage"] == "job_initial" else "cold",
            "job_title": job["title"] if job else "", "job_url": job["url"] if job else "",
            "contact_email": k["email"] if k else first["to_email"], "contact_name": (k["name"] or "") if k else "",
            "first_email": when.get("initial", ""), "followup1": when.get("fu1", ""), "followup2": when.get("fu2", ""),
            "status": status, "last_reply_kind": rep["kind"] if rep else "",
            "last_reply_at": ((rep["received_at"] or rep["detected_at"]) or "")[:10] if rep else "",
            "last_reply_from": (rep["from_email"] or "") if rep else ""})
    return rows


def write_tracker(conn: sqlite3.Connection, path: Path | None = None) -> tuple[Path, int]:
    rows = build_tracker(conn)
    path = path or config.EXPORTS_DIR / "tracker.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=TRACKER_FIELDS, lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    path.write_text(buf.getvalue(), encoding="utf-8", newline="\n")
    return path, len(rows)


# ------------------------------------------------------------------ the report

def build_report(conn: sqlite3.Connection, now: datetime) -> dict[str, Any]:
    from .drafts import display_company
    from .sender import bounce_reason, daily_cap, decide_mode, kv_get

    st = config.settings()
    today, start = _day_bounds(now)
    mode, _why = decide_mode(False, None)
    dry = mode != "live"
    shown_mode = "live" if mode == "live" else "dry_run"
    prep = kv_get(conn, "last_prepare") or {}
    prep_today = prep if prep.get("date") == today.isoformat() else {}
    stage = kv_get(conn, "last_send_stage") or {}
    stage_today = stage if stage.get("date") == today.isoformat() else {}
    halted = kv_get(conn, "sending_halted")
    runs = conn.execute("SELECT * FROM send_runs WHERE run_at >= ? ORDER BY run_at", (start,)).fetchall()

    # ---- emails sent today
    sent = conn.execute("""SELECT o.*, c.name FROM outreach o JOIN companies c ON c.id = o.company_id
                           WHERE o.mode = ? AND o.sent_at >= ? ORDER BY o.sent_at""", (shown_mode, start)).fetchall()
    by_stage = {s: 0 for s in ("initial", "fu1", "fu2")}
    for o in sent:
        by_stage[o["stage"]] = by_stage.get(o["stage"], 0) + 1
    first_live = conn.execute("SELECT MIN(sent_at) FROM outreach WHERE mode = 'live'").fetchone()[0]
    cap = daily_cap(conn, now)
    ramp_days = int(st.get("sending", {}).get("ramp_up_days", 14))
    if first_live:

        day_n = (today - datetime.fromisoformat(first_live.replace("Z", "+00:00")).astimezone(config.local_tz()).date()).days + 1
        ramp = f"ramp-up day {day_n} of {ramp_days}" if day_n <= ramp_days else "after ramp-up"
    else:
        ramp = "ramp-up starts with the first real email"
    verb = "Would have sent" if dry else "Sent"
    sent_lines = [f"{verb} {len(sent)} (cap {cap}/day, {ramp}): new {by_stage['initial']}, "
                  f"followup1 {by_stage['fu1']}, followup2 {by_stage['fu2']}."]
    if runs:
        sent_lines.append("Runs: " + "; ".join(f"{r['run_at'][11:16]} UTC {r['mode']} sent {r['sent']}, "
                                               f"stopped by {r['stopped_by'] or '-'}" for r in runs))
    if sent:
        sent_lines.append("To: " + _names(sent, limit=25))
    if not runs and not sent:
        sent_lines = ["No send run today."]

    # ---- replies since the previous report (or today)
    since = kv_get(conn, "report_last_at") or start
    reps = conn.execute("""SELECT r.*, c.name FROM replies r LEFT JOIN companies c ON c.id = r.company_id
                           WHERE r.detected_at >= ? ORDER BY r.detected_at""", (since,)).fetchall()
    groups: dict[str, list] = {"reply": [], "bounce": [], "opt_out": [], "auto_reply": []}
    for r in reps:
        groups.setdefault(r["kind"], []).append(r)

    def rep_lines(kind: str, label: str) -> list[str]:
        items = groups.get(kind) or []
        if not items:
            return [f"{label}: none."]
        out = [f"{label}: {len(items)}"]
        for r in items:
            snip = f' "{r["snippet"][:140]}"' if r["snippet"] and kind != "bounce" else ""
            out.append(f"- {display_company(r['name'] or '?')} ({r['from_email'] or '?'}){snip}")
        return out
    replies_block = rep_lines("reply", "Replies") + rep_lines("bounce", "Bounces") + rep_lines("opt_out", "Opt-outs")
    if groups.get("auto_reply"):
        replies_block.append(f"Automatic answers (no action): {len(groups['auto_reply'])}")

    # ---- alerts
    alerts = []
    if halted:
        alerts.append(f"SENDING HALTED since {halted.get('at')}: {halted.get('reason')}. "
                      "Fix the cause, then run `send --clear-halt`.")
    if mode == "paused":
        alerts.append("PAUSED=true: nothing is sent until you set it back to false.")
    if (b := bounce_reason(conn)):
        alerts.append(f"Bounce kill switch: {b}")
    for w in prep_today.get("warnings", []):
        alerts.append(f"prepare: {w}")
    if stage_today.get("send_blocked"):
        alerts.append(f"send skipped: {stage_today['send_blocked']}")
    for s in stage_today.get("steps", []):
        if s.get("rc"):
            alerts.append(f"send stage: {s['name']} failed" + (f" ({s['error']})" if s.get("error") else ""))
    if not prep_today:
        alerts.append("No prepare run today (no new jobs/contacts/drafts).")
    win = int(st.get("kill_switches", {}).get("bounce_window", 50))
    live_last = conn.execute("SELECT status FROM outreach WHERE mode = 'live' ORDER BY sent_at DESC LIMIT ?",
                             (win,)).fetchall()
    rate = (sum(1 for r in live_last if r[0] == "bounced") / len(live_last)) if live_last else 0.0
    errors = sum(r["errors"] or 0 for r in runs)
    alerts_block = "\n".join(alerts) if alerts else \
        f"No alerts. Kill switches OK (bounce rate {rate:.1%} of last {len(live_last)}, SMTP errors today {errors})."

    # ---- needs your attention
    attention = []
    human = groups.get("reply", []) + groups.get("opt_out", [])
    if groups.get("reply"):
        attention.append(f"- {len(groups['reply'])} new repl{'y' if len(groups['reply']) == 1 else 'ies'} to answer "
                         f"yourself: {_names(groups['reply'])} (the pipeline won't write to them again).")
    review = conn.execute("""SELECT d.*, c.name FROM drafts d JOIN companies c ON c.id = d.company_id
                             WHERE d.status = 'needs_review' ORDER BY d.created_at""").fetchall()
    if review:
        reasons = sorted({(r["review_reason"] or "").split(";")[0] for r in review})
        attention.append(f"- {len(review)} draft{'s' if len(review) != 1 else ''} need your review (never sent "
                         f"automatically): {_names(review)} ({'; '.join(reasons)[:200]}). Folder: exports/drafts/")
    if halted:
        attention.append("- Sending is halted (see above).")
    if not human:
        attention.append("- 0 new replies.")
    attention_block = "\n".join(attention)

    # ---- jobs
    src = conn.execute("""SELECT source, status, fetched, inserted, message FROM source_runs WHERE run_at >= ?
                          ORDER BY id""", (start,)).fetchall()
    fetched_new = sum(r["inserted"] or 0 for r in src)
    errs = sorted({r["source"] for r in src if r["status"] == "error"})
    status = dict(conn.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status").fetchall())
    new_kept = conn.execute("""SELECT score, title, company FROM jobs WHERE status = 'kept' AND fetched_at >= ?
                               ORDER BY score DESC""", (start,)).fetchall()
    jobs_lines = [f"New jobs fetched today: {fetched_new} | kept today: {len(new_kept)} | kept now: "
                  f"{status.get('kept', 0)} | review: {status.get('review', 0)}"]
    if errs:
        jobs_lines.append("Sources with errors: " + ", ".join(errs))
    for j in new_kept[:5]:
        jobs_lines.append(f"- {j['score'] or 0:>3}  {(j['title'] or '')[:60]} ({(j['company'] or '')[:30]})")
    jobs_lines.append("Country-restricted for manual review: exports/country_restricted.csv")

    # ---- companies
    ot = dict(conn.execute("SELECT outreach_type, COUNT(*) FROM companies GROUP BY outreach_type").fetchall())
    removed = conn.execute("SELECT COUNT(*) FROM companies WHERE excluded_reason IS NOT NULL").fetchone()[0]
    contacted = conn.execute("SELECT COUNT(DISTINCT company_id) FROM outreach WHERE mode = 'live'").fetchone()[0]
    companies_block = (f"Targets: {ot.get('job', 0)} with a kept job, {ot.get('cold', 0)} cold | already emailed: "
                       f"{contacted} | removed (not software / overrides): {removed}\nList: exports/removed_companies.csv")

    # ---- contacts
    all_src = conn.execute("SELECT source, COUNT(*) n FROM contacts GROUP BY source ORDER BY n DESC").fetchall()
    new_src = conn.execute("""SELECT source, COUNT(*) n FROM contacts WHERE found_at >= ? GROUP BY source
                              ORDER BY n DESC""", (start,)).fetchall()
    k = dict(conn.execute("SELECT status, COUNT(*) FROM contacts GROUP BY status").fetchall())
    contacts_block = (f"All contacts by source: {_counts((r['source'], r['n']) for r in all_src)}\n"
                      f"New today: {sum(r['n'] for r in new_src)} ({_counts((r['source'], r['n']) for r in new_src)}) "
                      f"| ready to email: {k.get('verified', 0)} | emailed: {k.get('contacted', 0)} | rejected: "
                      f"{k.get('rejected', 0)} (exports/verify_results.csv)")

    # ---- next sending day
    nxt = next_send_day(today, after_today=now.astimezone(timezone.utc).hour
                        >= int(st.get("report", {}).get("afternoon_hour_utc", 12)))
    queue = conn.execute("""SELECT d.stage, c.name FROM drafts d JOIN companies c ON c.id = d.company_id
                            JOIN contacts k ON k.id = d.contact_id WHERE d.status = 'queued'
                            ORDER BY CASE d.stage WHEN 'job_initial' THEN 0 WHEN 'cold_initial' THEN 1 ELSE 2 END,
                                     k.priority, c.score DESC, d.id""").fetchall()
    n_init = sum(1 for q in queue if q["stage"] in ("job_initial", "cold_initial"))
    n_fu = len(queue) - n_init
    next_cap = daily_cap(conn, datetime.combine(nxt, datetime.min.time(), timezone.utc) + timedelta(hours=8))
    queue_block = (f"{n_init} new emails waiting, {n_fu} follow-ups queued; up to {min(next_cap, len(queue))} will go "
                   f"(cap {next_cap}).")
    if queue:
        queue_block += "\nNext up: " + _names(queue[:next_cap], limit=next_cap)

    flags = []
    if dry:
        flags.append("DRY RUN" if mode == "dry_run" else "PAUSED")
    if halted:
        flags.append("HALTED")
    if alerts and not halted and any(not a.startswith("PAUSED") for a in alerts):
        flags.append("check alerts")
    values = {
        "date": f"{today:%a} {today.isoformat()}",
        "mode": "DRY RUN: nothing was emailed" if mode == "dry_run" else ("PAUSED" if mode == "paused" else "live"),
        "sent_total": f"0 (dry run, {len(sent)} would be)" if dry else str(len(sent)),
        "replies_total": str(len(human)), "subject_flags": "".join(f" | {f}" for f in flags),
        "prepare_minutes": str(prep_today.get("minutes", "-")),
        "send_minutes": f"{sum(r['duration_s'] or 0 for r in runs) / 60:.0f}" if runs else "-",
        "alerts_block": alerts_block, "attention_block": attention_block, "replies_block": "\n".join(replies_block),
        "sent_block": "\n".join(sent_lines), "jobs_block": "\n".join(jobs_lines), "companies_block": companies_block,
        "contacts_block": contacts_block, "next_send_day": f"{nxt:%a} {nxt.isoformat()}", "queue_block": queue_block,
        **links(),
    }
    subject, body = render_report(values)
    return {"subject": subject, "body": body, "mode": mode, "date": today.isoformat(), "alerts": alerts,
            "replies": len(human)}


def render_report(values: dict[str, str], template: Path | None = None) -> tuple[str, str]:
    path = template or config.CONFIG_DIR / "templates" / "report.txt"
    raw = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    names = {f for _t, f, _s, _c in string.Formatter().parse(raw) if f}
    if names - REPORT_VARS:
        raise ValueError(f"report.txt: unknown variable(s) {sorted(names - REPORT_VARS)}")
    first, _, body = raw.partition("\n")
    if not first.startswith("Subject:"):
        raise ValueError("report.txt: first line must be 'Subject: ...'")
    subject = first[len("Subject:"):].strip().format_map(values)
    return " ".join(subject.split()), body.strip("\n").format_map(values).rstrip() + "\n"


def run_report(conn: sqlite3.Connection, now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
               smtp_factory: Callable[[], Any] | None = None, daily: bool = False) -> dict[str, Any]:
    """daily=True: the once-a-day report of the workflow (may email; moves the 'replies since' marker).
    daily=False (manual `report`): file only, nothing else changes."""
    from .replies import init_schema
    from .sender import GmailSMTP, build_message, kv_get, kv_set, own_addresses

    init_schema(conn)
    now = now_fn()
    tracker, n_tracker = write_tracker(conn)
    rep = build_report(conn, now)
    folder = config.EXPORTS_DIR / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{rep['date']}.txt"
    path.write_text(f"Subject: {rep['subject']}\n\n{rep['body']}", encoding="utf-8", newline="\n")
    policy = str(config.settings().get("report", {}).get("email", "live_only")).lower()
    to = next(iter(sorted(own_addresses())), None)
    email_status = "not emailed"
    if not daily:
        email_status = "not emailed (manual run; only the daily report is emailed)"
    elif policy == "never":
        email_status = "not emailed (report.email: never)"
    elif policy == "live_only" and rep["mode"] != "live":
        email_status = f"not emailed ({rep['mode']}; report.email: live_only)"
    elif not to:
        email_status = "not emailed (no report address)"
    elif kv_get(conn, "report_emailed_date") == rep["date"]:
        email_status = "not emailed (already emailed today)"
    else:
        try:
            msg = build_message(config.env("GMAIL_ADDRESS") or to, "job-outreach pipeline", to, rep["subject"],
                                rep["body"], [])
            msg["X-JobSearch-Report"] = "report"
            with (smtp_factory or GmailSMTP)() as smtp:
                smtp.send(msg)
            kv_set(conn, "report_emailed_date", rep["date"])
            email_status = f"emailed to {to}"
        except Exception as e:
            email_status = f"email FAILED: {type(e).__name__}"
    if daily:
        kv_set(conn, "report_last_at", _iso(now))
    return {**rep, "file": path, "tracker": tracker, "tracker_rows": n_tracker, "email": email_status}

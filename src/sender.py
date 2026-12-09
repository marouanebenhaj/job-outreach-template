"""Phase 7: send queued drafts through Gmail SMTP (App Password), with limits and kill switches.

Modes (decided once per run, in this order):
  paused   repo variable PAUSED=true                        -> nothing is sent, not even --test-to
  test     --test-to <addr>: real SMTP send, but ONLY to the user's own address (profile.report_to or
           GMAIL_ADDRESS); subject prefixed "[TEST -> real recipient]"; no outreach row counts, nothing marked
  dry_run  --dry-run, or DRY_RUN is anything but "false", or not running on GitHub Actions
           (sending.live_requires_github_actions): everything except the SMTP call
  live     DRY_RUN=false on GitHub Actions
Limits: daily cap 15 for the first `ramp_up_days` (14) days after the first live email, then 20, never above
daily_new_emails_max (25); all stages count. Follow-up drafts (Phase 8, src/followups.py) are sent AFTER the new
emails of the run, in the same cap (followups.reserved_slots_per_day keeps up to N slots for them). Mon-Thu only
(your time zone). Random 60-180 s between emails (live/test only; dry runs don't wait). Stop after
send_time_cap_minutes (100): the rest stays queued. Recipient's morning: each draft gets a likely region
(europe/americas/asia_pacific, default europe) and is only sent inside that region's UTC window
(sending.morning_windows_utc); outside it stays queued for a run that falls in the window.
Re-checked right before each email: contact still 'verified', not on the do-not-contact list, company still a
target, no other contact of the same company already contacted (one active sequence per company domain).
Follow-ups instead: contact still 'contacted', previous email still 'sent', company not replied / opted out /
closed / excluded, not on the do-not-contact list (followups.stop_reason). They are threaded on the previous email
(In-Reply-To + References) and go out in the recipient region of the first email.
Kill switches: bounce rate > kill_switches.bounce_rate_max over the last bounce_window live emails (once at least
bounce_min_sample were sent) -> sending halted + alert email; max_consecutive_smtp_errors (3) SMTP errors in a row
-> halted + alert. A halt is stored in the `kv` table and persists until `send --clear-halt`.
Copies: exports/sent/<date>/<company>_<stage>.eml for live emails (committed; the CV attachment is replaced by a
note with its size and sha256, to keep the repo small), exports/dry_run/<date>/ and exports/test_sent/<date>/
for the other modes (git-ignored).
Table `outreach`: one row per email (live, dry_run or test) with its Message-ID for threading/replies (Phase 8).
"""
from __future__ import annotations

import hashlib
import json
import logging
import random
import re
import smtplib
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.policy import default as default_policy
from email.utils import format_datetime, formataddr, make_msgid
from email import message_from_bytes
from pathlib import Path
from typing import Any, Callable

from . import config

log = logging.getLogger(__name__)

INITIAL = ("job_initial", "cold_initial")
STAGE_CODE = {"job_initial": "initial", "cold_initial": "initial", "followup1": "fu1", "followup2": "fu2"}

OUTREACH_COLUMNS = {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "contact_id": "INTEGER NOT NULL",
    "company_id": "INTEGER",
    "draft_id": "INTEGER",
    "stage": "TEXT NOT NULL",            # initial / fu1 / fu2
    "to_email": "TEXT NOT NULL",         # the real recipient (for test mode: the contact it stood in for)
    "subject": "TEXT",
    "message_id": "TEXT",
    "in_reply_to": "TEXT",
    "references_hdr": "TEXT",
    "sent_at": "TEXT NOT NULL",
    "status": "TEXT NOT NULL",           # sent / bounced / replied / opted_out / closed (live); dry_run; test
    "mode": "TEXT NOT NULL",             # live / dry_run / test
    "region": "TEXT",
    "eml_path": "TEXT",
    "error": "TEXT",
}
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS outreach (" + ", ".join(f"{k} {v}" for k, v in OUTREACH_COLUMNS.items()) + ");\n"
    "CREATE INDEX IF NOT EXISTS idx_outreach_contact ON outreach(contact_id, stage);\n"
    "CREATE INDEX IF NOT EXISTS idx_outreach_msgid ON outreach(message_id);\n"
    "CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);\n"
    "CREATE TABLE IF NOT EXISTS send_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, run_at TEXT, mode TEXT, cap INTEGER,"
    " sent INTEGER, skipped_window INTEGER, skipped_checks INTEGER, errors INTEGER, stopped_by TEXT,"
    " duration_s REAL, message TEXT);"
)


# ------------------------------------------------------------------ small helpers

def init_schema(conn: sqlite3.Connection) -> None:
    from .db import _ensure_columns
    from .drafts import init_schema as init_drafts

    init_drafts(conn)
    conn.executescript(SCHEMA)
    _ensure_columns(conn, "outreach", OUTREACH_COLUMNS)
    conn.commit()


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def kv_get(conn: sqlite3.Connection, key: str) -> Any:
    r = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return json.loads(r[0]) if r and r[0] else None


def kv_set(conn: sqlite3.Connection, key: str, value: Any) -> None:
    conn.execute("INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET "
                 "value = excluded.value, updated_at = excluded.updated_at",
                 (key, json.dumps(value) if value is not None else None, _iso(datetime.now(timezone.utc))))
    conn.commit()


def own_addresses() -> set[str]:
    prof = config.profile()
    out = {(prof.get("report_to") or "").strip().lower(), (config.env("GMAIL_ADDRESS") or "").strip().lower()}
    return {a for a in out if a}


def decide_mode(dry_run_flag: bool, test_to: str | None) -> tuple[str, str]:
    """(mode, why)."""
    st = config.settings().get("sending", {})
    if config.env_flag("PAUSED", False):
        return "paused", "PAUSED=true"
    if test_to:
        return "test", f"--test-to {test_to}"
    if dry_run_flag:
        return "dry_run", "--dry-run"
    if config.env_flag("DRY_RUN", True):
        return "dry_run", "DRY_RUN is not false"
    if st.get("live_requires_github_actions", True) and (config.env("GITHUB_ACTIONS") or "").lower() != "true":
        return "dry_run", "live sending only runs on GitHub Actions"
    return "live", "DRY_RUN=false"


# ------------------------------------------------------------------ limits

def daily_cap(conn: sqlite3.Connection, today: datetime) -> int:
    st = config.settings().get("sending", {})
    first = conn.execute("SELECT MIN(sent_at) FROM outreach WHERE mode = 'live'").fetchone()[0]
    days = 0 if not first else (today.astimezone(config.local_tz()).date()
                                - datetime.fromisoformat(first.replace("Z", "+00:00")).astimezone(config.local_tz()).date()).days
    cap = int(st.get("daily_new_emails_initial", 15)) if days < int(st.get("ramp_up_days", 14)) \
        else int(st.get("daily_new_emails_after", 20))
    return min(cap, int(st.get("daily_new_emails_max", 25)))


def sent_today(conn: sqlite3.Connection, now: datetime) -> int:
    start = datetime.combine(now.astimezone(config.local_tz()).date(), datetime.min.time(), config.local_tz())
    return conn.execute("SELECT COUNT(*) FROM outreach WHERE mode = 'live' AND sent_at >= ?",
                        (_iso(start),)).fetchone()[0]


def bounce_reason(conn: sqlite3.Connection) -> str | None:
    ks = config.settings().get("kill_switches", {})
    window = int(ks.get("bounce_window", 50))
    rows = conn.execute("SELECT status FROM outreach WHERE mode = 'live' ORDER BY sent_at DESC, id DESC LIMIT ?",
                        (window,)).fetchall()
    if len(rows) < int(ks.get("bounce_min_sample", 20)):
        return None
    bounced = sum(1 for r in rows if r[0] == "bounced")
    rate = bounced / len(rows)
    if rate > float(ks.get("bounce_rate_max", 0.03)):
        return f"bounce rate {rate:.1%} ({bounced} of the last {len(rows)} emails) is above {float(ks.get('bounce_rate_max', 0.03)):.0%}"
    return None


# ------------------------------------------------------------------ recipient region (morning timing)

AMERICAS_RX = re.compile(r"\b(united states|usa|u\.s\.|us-based|america|americas|canada|mexico|brazil|argentina|"
                         r"colombia|chile|peru|new york|san francisco|california|seattle|austin|boston|chicago|"
                         r"los angeles|denver|toronto|vancouver|montreal|miami|atlanta|silicon valley|bay area|"
                         r"\b(ny|ca|tx|wa|ma)\b)", re.I)
US_RX = re.compile(r"(?<![A-Za-z])(US|USA|U\.S\.)(?![A-Za-z])")
ASIA_RX = re.compile(r"\b(india|bangalore|bengaluru|mumbai|delhi|pune|hyderabad|ahmedabad|chennai|singapore|"
                     r"japan|tokyo|china|hong kong|taiwan|korea|seoul|australia|sydney|melbourne|new zealand|"
                     r"indonesia|philippines|vietnam|malaysia|thailand|bangkok)\b", re.I)
EUROPE_RX = re.compile(r"\b(europe|european|uk|united kingdom|london|germany|berlin|munich|france|paris|spain|"
                       r"madrid|barcelona|italy|netherlands|amsterdam|portugal|lisbon|poland|warsaw|ireland|dublin|"
                       r"sweden|stockholm|denmark|norway|finland|estonia|switzerland|austria|belgium|czech|romania|"
                       r"ukraine|greece|turkey|istanbul|israel|tel aviv|cyprus|emea|africa|tunisia|morocco|egypt|"
                       r"nigeria|kenya|uae|dubai)\b", re.I)
TLD_REGION = {"in": "asia_pacific", "sg": "asia_pacific", "au": "asia_pacific", "jp": "asia_pacific",
              "nz": "asia_pacific", "ca": "americas", "us": "americas", "br": "americas", "mx": "americas"}


def likely_region(company: dict[str, Any], job: dict[str, Any] | None) -> str:
    """Where the recipient most likely sits: the post's 'Headquarters:' line, then the company blurb / YC regions,
    then the domain's country code. Unknown -> europe (most targets, and the user's own morning)."""
    texts = []
    if job:
        m = re.search(r"headquarters:\s*([^\n]{0,80})", job.get("description") or "", re.I)
        if m:
            texts.append(m.group(1))
        m = re.search(r"\(([^)]{2,40})\)", job.get("location_text") or "")      # HN: "REMOTE (Canada)"
        if m:
            texts.append(m.group(1))
    texts +=[company.get("regions") or "", (company.get("description") or "")[:400]]
    for t in texts:
        t = US_RX.sub(" United States ", t)      # "Remote - US", "US/Canada": uppercase only (not "us")
        hits = [(rx.search(t).start(), name) for rx, name in ((AMERICAS_RX, "americas"), (ASIA_RX, "asia_pacific"),
                                                             (EUROPE_RX, "europe")) if rx.search(t)]
        if hits and not re.fullmatch(r"\s*(worldwide|remote|anywhere[^\n]*)\s*", t, re.I):
            return min(hits)[1]
    tld = (company.get("domain") or "").rsplit(".", 1)[-1].lower()
    return TLD_REGION.get(tld, "europe")


def in_window(region: str, now: datetime) -> bool:
    wins = config.settings().get("sending", {}).get("morning_windows_utc") or {}
    start, end = wins.get(region, wins.get("europe", [6, 10]))
    h = now.astimezone(timezone.utc).hour + now.astimezone(timezone.utc).minute / 60
    return start <= h < end if start <= end else (h >= start or h < end)


# ------------------------------------------------------------------ message building

def attachment_name(path: Path) -> str:
    """assets/cv.pdf goes out as '<Full_Name>_CV.pdf' (what a recruiter sees); other files keep their name."""
    name = (config.profile().get("name") or "").strip()
    if path.name == "cv.pdf" and name:
        return "_".join(name.split()) + "_CV.pdf"
    return path.name


def build_message(from_addr: str, from_name: str, to_addr: str, subject: str, body: str, attachments: list[str],
                  in_reply_to: str | None = None, references: str | None = None,
                  now: datetime | None = None) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr((from_name, from_addr))
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg["Date"] = format_datetime((now or datetime.now(timezone.utc)).astimezone(config.local_tz()))
    msg["Message-ID"] = make_msgid(domain=from_addr.split("@")[-1] or "localhost")
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = references or in_reply_to
    msg.set_content(body)
    for rel in attachments:
        path = config.ROOT / rel
        msg.add_attachment(path.read_bytes(), maintype="application", subtype="pdf", filename=attachment_name(path))
    return msg


def repo_copy(msg: EmailMessage) -> bytes:
    """The .eml stored in the repo: identical headers and body, attachments replaced by a short note."""
    copy = message_from_bytes(msg.as_bytes(), policy=default_policy)
    for part in copy.walk():
        if part.get_filename():
            data = part.get_payload(decode=True) or b""
            name = part.get_filename()
            note = (f"[attachment omitted from the repo copy: {name}, {len(data)} bytes, "
                    f"sha256 {hashlib.sha256(data).hexdigest()}]\n")
            part.set_content(note)
            part["X-Omitted-Attachment"] = name
    return copy.as_bytes()


def write_eml(mode: str, day: str, company: str, stage: str, data: bytes) -> Path:
    from .drafts import slug

    sub = {"live": "sent", "dry_run": "dry_run", "test": "test_sent"}[mode]
    folder = config.EXPORTS_DIR / sub / day
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{slug(company)}_{stage}.eml"
    n = 2
    while path.exists():
        path = folder / f"{slug(company)}_{stage}_{n}.eml"
        n += 1
    path.write_bytes(data)
    return path


class GmailSMTP:
    """Thin wrapper so tests can inject a fake. Credentials come from env only and are never logged."""

    def __init__(self) -> None:
        st = config.settings().get("sending", {})
        self.host, self.port = st.get("smtp_host", "smtp.gmail.com"), int(st.get("smtp_port", 465))
        self.user = config.env("GMAIL_ADDRESS") or ""
        self._password = config.env("GMAIL_APP_PASSWORD") or ""
        self._smtp: smtplib.SMTP_SSL | None = None

    def __enter__(self) -> "GmailSMTP":
        if not self.user or not self._password:
            raise RuntimeError("GMAIL_ADDRESS / GMAIL_APP_PASSWORD not set")
        self._smtp = smtplib.SMTP_SSL(self.host, self.port, timeout=60)
        self._smtp.login(self.user, self._password)
        return self

    def send(self, msg: EmailMessage) -> None:
        assert self._smtp is not None
        self._smtp.send_message(msg)

    def __exit__(self, *exc) -> None:
        try:
            if self._smtp:
                self._smtp.quit()
        except Exception:
            pass


# ------------------------------------------------------------------ pre-send checks

def blocked_reason(conn: sqlite3.Connection, d: dict[str, Any]) -> str | None:
    from .verify import dnc_reason

    k = conn.execute("SELECT status FROM contacts WHERE id = ?", (d["contact_id"],)).fetchone()
    if not k or k["status"] != "verified":
        return f"contact is now {k['status'] if k else 'gone'}"
    c = conn.execute("SELECT * FROM companies WHERE id = ?", (d["company_id"],)).fetchone()
    if not c or c["excluded_reason"] or c["outreach_type"] not in ("job", "cold"):
        return "company no longer a target"
    if (r := dnc_reason(conn, d["to_email"], c["domain"])):
        return r
    other = conn.execute("""SELECT 1 FROM outreach o JOIN companies c ON c.id = o.company_id WHERE o.mode = 'live'
                            AND (o.company_id = ? OR (c.domain IS NOT NULL AND c.domain = ?)) LIMIT 1""",
                         (d["company_id"], c["domain"])).fetchone()
    if other:
        return "company already has an active sequence"
    return None


def followup_block(conn: sqlite3.Connection, d: dict[str, Any]) -> str | None:
    from .followups import stop_reason

    if not d.get("parent_outreach_id"):
        return "follow-up without a previous email"
    return stop_reason(conn, d["contact_id"], d["company_id"], d["parent_outreach_id"], d["to_email"])


# ------------------------------------------------------------------ the run

def send_alert(smtp: Any, subject: str, body: str, mode: str) -> bool:
    """Alert email to the user's own address (live only; other modes just log it)."""
    to = next(iter(sorted(own_addresses())), None)
    if mode != "live" or smtp is None or not to:
        log.warning("ALERT (%s, not emailed): %s", mode, subject)
        return False
    try:
        msg = build_message(config.env("GMAIL_ADDRESS") or to, "job-outreach pipeline", to,
                            f"[job-outreach] ALERT: {subject}", body, [])
        msg["X-JobSearch-Report"] = "alert"          # the reply checker skips these (Phase 8)
        smtp.send(msg)
        return True
    except Exception as e:  # an alert failing must not hide the original problem
        log.error("alert email failed: %s", type(e).__name__)
        return False


def send_queued(conn: sqlite3.Connection, *, dry_run: bool = False, test_to: str | None = None,
                limit: int | None = None, ignore_window: bool = False, draft_ids: list[int] | None = None,
                now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                sleep_fn: Callable[[float], None] = time.sleep,
                smtp_factory: Callable[[], Any] = GmailSMTP) -> dict[str, Any]:
    init_schema(conn)
    st = config.settings()
    sst, ks = st.get("sending", {}), st.get("kill_switches", {})
    profile = config.profile()
    start = now_fn()
    mode, why = decide_mode(dry_run, test_to)
    stats: dict[str, Any] = {"mode": mode, "why": why, "sent": 0, "skipped_window": 0, "skipped_checks": [],
                             "errors": [], "stopped_by": None, "cap": 0, "emails": [], "alerts": []}

    def finish(msg: str = "") -> dict[str, Any]:
        stats["duration_s"] = round((now_fn() - start).total_seconds(), 1)
        conn.execute("""INSERT INTO send_runs (run_at, mode, cap, sent, skipped_window, skipped_checks, errors,
                        stopped_by, duration_s, message) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                     (_iso(start), mode, stats["cap"], stats["sent"], stats["skipped_window"],
                      len(stats["skipped_checks"]), len(stats["errors"]), stats["stopped_by"], stats["duration_s"],
                      msg or why))
        conn.commit()
        return stats

    if mode == "paused":
        stats["stopped_by"] = "PAUSED"
        return finish()
    if mode == "test":
        if test_to.strip().lower() not in own_addresses():
            stats["stopped_by"] = "--test-to must be your own address (profile.report_to or GMAIL_ADDRESS)"
            return finish()
    halted = kv_get(conn, "sending_halted")
    if halted and mode != "test":
        stats["stopped_by"] = f"halted since {halted.get('at')}: {halted.get('reason')} (clear with send --clear-halt)"
        return finish()
    if mode != "test" and (reason := bounce_reason(conn)):
        stats["stopped_by"] = f"kill switch: {reason}"
        if mode == "live":
            kv_set(conn, "sending_halted", {"reason": reason, "at": _iso(start)})
            with smtp_factory() as smtp:
                stats["alerts"].append(send_alert(smtp, "sending stopped: high bounce rate", reason, mode))
        return finish()
    local = start.astimezone(config.local_tz())
    if mode != "test" and local.weekday() not in set(sst.get("send_weekdays", [0, 1, 2, 3])):
        stats["stopped_by"] = f"not a sending day ({local:%A})"
        return finish()

    if draft_ids and mode != "test":
        stats["stopped_by"] = "--draft-id only works with --test-to"
        return finish()
    cap = (limit or len(draft_ids or []) or 1) if mode == "test" else max(0, daily_cap(conn, start) - sent_today(conn, start))
    if limit and mode != "test":
        cap = min(cap, limit)
    stats["cap"] = cap
    deadline = start + timedelta(minutes=float(sst.get("send_time_cap_minutes", 100)))
    delay = sst.get("delay_seconds", [60, 180])
    max_errors = int(ks.get("max_consecutive_smtp_errors", 3))
    queue = [dict(r) for r in conn.execute(
        """SELECT d.*, c.name AS company_name, c.score AS company_score, k.priority, p.message_id AS parent_msgid,
                  p.references_hdr AS parent_refs, p.region AS parent_region, p.sent_at AS parent_sent_at
           FROM drafts d JOIN companies c ON c.id = d.company_id JOIN contacts k ON k.id = d.contact_id
           LEFT JOIN outreach p ON p.id = d.parent_outreach_id
           WHERE d.status = 'queued' AND d.stage IN ('job_initial', 'cold_initial', 'followup1', 'followup2')
           ORDER BY CASE d.stage WHEN 'job_initial' THEN 0 WHEN 'cold_initial' THEN 1 ELSE 2 END,
                    CASE WHEN d.stage LIKE 'followup%' THEN p.sent_at END, k.priority, c.score DESC, d.id""")]
    if draft_ids:
        queue = [d for d in queue if d["id"] in set(draft_ids)]
    # follow-ups come after new emails; up to followups.reserved_slots_per_day of the cap are kept for them
    n_fu = sum(1 for d in queue if d["stage"] not in INITIAL)
    reserved = min(int((st.get("followups") or {}).get("reserved_slots_per_day", 0) or 0), n_fu)
    initial_cap = cap if mode == "test" else max(0, cap - reserved)
    sent_initial = 0
    if not queue:
        stats["stopped_by"] = "nothing queued"
        return finish()

    from_addr = config.env("GMAIL_ADDRESS") or "you@example.com"
    from .drafts import display_company

    smtp_cm = smtp_factory() if mode in ("live", "test") else None
    try:
        smtp = smtp_cm.__enter__() if smtp_cm else None
    except Exception as e:
        stats["errors"].append(f"SMTP login failed: {type(e).__name__}")
        stats["stopped_by"] = "SMTP login failed"
        return finish()
    consecutive = 0
    try:
        for d in queue:
            now = now_fn()
            if stats["sent"] >= cap:
                stats["stopped_by"] = "daily cap" if mode != "test" else "test limit"
                break
            if now >= deadline:
                stats["stopped_by"] = f"time cap ({sst.get('send_time_cap_minutes', 100)} min)"
                break
            company = dict(conn.execute("SELECT * FROM companies WHERE id = ?", (d["company_id"],)).fetchone())
            job = conn.execute("SELECT * FROM jobs WHERE id = ?", (d["job_id"],)).fetchone() if d["job_id"] else None
            is_fu = d["stage"] not in INITIAL
            region = (d["parent_region"] or "europe") if is_fu else likely_region(company, dict(job) if job else None)
            if not is_fu and sent_initial >= initial_cap:
                continue                                  # the rest of the cap is kept for follow-ups
            if mode != "test":
                why_not = followup_block(conn, d) if is_fu else blocked_reason(conn, d)
                if why_not and is_fu:
                    stats["skipped_checks"].append(f"{d['to_email']} ({d['stage']}): {why_not}")
                    conn.execute("UPDATE drafts SET status = 'superseded', review_reason = ? WHERE id = ?",
                                 (why_not, d["id"]))
                    continue
                if why_not:
                    stats["skipped_checks"].append(f"{d['to_email']}: {why_not}")
                    if why_not.startswith(("contact is now", "company no longer", "do-not-contact")):
                        conn.execute("UPDATE drafts SET status = 'superseded', review_reason = ? WHERE id = ?",
                                     (why_not, d["id"]))
                    continue
                if not ignore_window and sst.get("respect_morning_windows", True) and not in_window(region, now):
                    stats["skipped_window"] += 1
                    continue
            if stats["sent"] and mode == "live":
                sleep_fn(random.uniform(float(delay[0]), float(delay[1])))
            to = test_to if mode == "test" else d["to_email"]
            subject = d["subject"] if mode != "test" else f"[TEST -> {d['to_email']}] {d['subject']}"
            refs = " ".join(x for x in (d["parent_refs"], d["parent_msgid"]) if x) if is_fu else None
            msg = build_message(from_addr, profile.get("name", ""), to, subject, d["body"],
                                json.loads(d["attachments"] or "[]"), now=now,
                                in_reply_to=d["parent_msgid"] if is_fu else None, references=refs or None)
            status, error = {"live": "sent", "dry_run": "dry_run", "test": "test"}[mode], None
            if smtp is not None:
                try:
                    smtp.send(msg)
                    consecutive = 0
                except smtplib.SMTPRecipientsRefused as e:
                    status, error = "bounced", f"recipient refused: {list(e.recipients.values())[:1]}"
                    consecutive = 0
                except Exception as e:  # network / auth / server errors
                    consecutive += 1
                    stats["errors"].append(f"{d['to_email']}: {type(e).__name__}")
                    if consecutive >= max_errors:
                        reason = f"{consecutive} SMTP errors in a row (last: {type(e).__name__})"
                        stats["stopped_by"] = f"kill switch: {reason}"
                        if mode == "live":
                            kv_set(conn, "sending_halted", {"reason": reason, "at": _iso(now)})
                            stats["alerts"].append(send_alert(smtp, "sending stopped: SMTP errors", reason, mode))
                        break
                    continue
            day = now.astimezone(config.local_tz()).date().isoformat()
            eml = write_eml(mode, day, display_company(d["company_name"]), d["stage"],
                            repo_copy(msg) if mode == "live" else msg.as_bytes())
            conn.execute("""INSERT INTO outreach (contact_id, company_id, draft_id, stage, to_email, subject, message_id,
                            in_reply_to, references_hdr, sent_at, status, mode, region, eml_path, error)
                            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                         (d["contact_id"], d["company_id"], d["id"], STAGE_CODE[d["stage"]], d["to_email"],
                          d["subject"], msg["Message-ID"], msg["In-Reply-To"], msg["References"], _iso(now), status,
                          mode, region,
                          eml.relative_to(config.ROOT).as_posix() if eml.is_relative_to(config.ROOT) else str(eml),
                          error))
            if mode == "live":
                conn.execute("UPDATE drafts SET status = 'sent' WHERE id = ?", (d["id"],))
                conn.execute("UPDATE contacts SET status = 'contacted' WHERE id = ?", (d["contact_id"],))
            conn.commit()
            stats["sent"] += 1
            sent_initial += 0 if is_fu else 1
            stats["emails"].append({"to": d["to_email"], "company": display_company(d["company_name"]),
                                    "stage": d["stage"], "region": region, "status": status})
        else:
            stats["stopped_by"] = stats["stopped_by"] or "queue done"
    finally:
        if smtp_cm:
            smtp_cm.__exit__(None, None, None)
    conn.commit()
    return finish()


def clear_halt(conn: sqlite3.Connection) -> Any:
    init_schema(conn)
    before = kv_get(conn, "sending_halted")
    kv_set(conn, "sending_halted", None)
    return before

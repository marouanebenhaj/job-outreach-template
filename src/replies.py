"""Phase 8: read the Gmail inbox over IMAP (App Password, read-only) and act on replies, bounces and opt-outs.

Only messages that belong to one of OUR live emails are used (matched by In-Reply-To/References Message-ID, then the
sender's address, then the company's own domain + the same subject). Everything else is ignored and NOT stored.
Skipped always: our own messages (From = GMAIL_ADDRESS / profile.report_to: daily reports, alerts, --test-to copies)
and anything carrying the X-JobSearch-Report header.

Kinds and effects:
  bounce      hard delivery failure (5.x.x / Action: failed) from mailer-daemon/postmaster -> outreach 'bounced',
              contact 'rejected' (bounced), address on the do-not-contact list (address only). Counts for the
              bounce-rate kill switch. Soft (4.x.x / delayed) notices are recorded as bounce_soft and change nothing.
  opt_out     a reply whose NEW text (quoted part removed) asks to stop / says not interested -> every live email to
              the company 'opted_out', address + company domain on the do-not-contact list (free-mail domains:
              address only), unsent follow-ups superseded.
  reply       any other human reply -> every live email to the company 'replied', address + company domain on the
              do-not-contact list (reason 'replied': the pipeline never writes to them again, you take over),
              unsent follow-ups superseded.
  auto_reply  out-of-office / ticket robots (Auto-Submitted, X-Autoreply, Precedence, typical subjects) -> recorded only;
              follow-ups continue.
Matched messages are stored in `replies` (Message-ID UNIQUE, so re-reading the same mail is harmless).
"""
from __future__ import annotations

import imaplib
import logging
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from email.message import Message
from email.policy import default as default_policy
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from typing import Any, Callable

from . import config

log = logging.getLogger(__name__)

REPLY_COLUMNS = {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "message_id": "TEXT UNIQUE",
    "outreach_id": "INTEGER",
    "company_id": "INTEGER",
    "contact_id": "INTEGER",
    "kind": "TEXT NOT NULL",             # reply / opt_out / bounce / bounce_soft / auto_reply
    "matched_by": "TEXT",                # message_id / address / domain_subject / bounce_original / bounce_recipient
    "from_email": "TEXT",
    "subject": "TEXT",
    "received_at": "TEXT",
    "snippet": "TEXT",                   # first ~300 chars of the new text (private repo DB only)
    "detected_at": "TEXT NOT NULL",
}
SCHEMA = ("CREATE TABLE IF NOT EXISTS replies (" + ", ".join(f"{k} {v}" for k, v in REPLY_COLUMNS.items()) + ");\n"
          "CREATE INDEX IF NOT EXISTS idx_replies_company ON replies(company_id);")

MSGID_RX = re.compile(r"<[^<>\s]+>")
BOUNCE_FROM_RX = re.compile(r"^(mailer-daemon|postmaster|mail-daemon|mailerdaemon)@", re.I)
STATUS_RX = re.compile(r"^\s*Status:\s*([245])\.\d{1,3}\.\d{1,3}", re.I | re.M)
ACTION_RX = re.compile(r"^\s*Action:\s*(failed|delayed|delivered|relayed|expanded)", re.I | re.M)
FINAL_RCPT_RX = re.compile(r"^\s*(?:Final|Original)-Recipient:\s*rfc822;\s*<?([^\s<>;]+@[^\s<>;]+)>?", re.I | re.M)
ORIG_MSGID_RX = re.compile(r"^\s*Message-ID:\s*(<[^<>\s]+>)", re.I | re.M)
AUTO_SUBJECT_RX = re.compile(r"^\s*(automatic reply|auto[- ]?reply|autoreply|auto:|out of (the )?office|ooo\b|"
                             r"abwesenheit|r[ée]ponse automatique|absence|away from|on vacation|on leave|"
                             r"thank you for (your )?(email|message|contacting)|we('ve| have) received your)", re.I)
OPT_OUT_RX = re.compile(r"\b(unsubscribe|opt[- ]?out|remove (me|us|this address|my (email|address))|take (me|us) off|"
                        r"stop (emailing|contacting|sending|writing|messaging)|(do not|don'?t) (contact|email|e-mail|"
                        r"write|message|reach out)|not interested|no,? thanks?|no thank you|leave (me|us) alone|"
                        r"never contact)\b", re.I)
QUOTE_START_RX = re.compile(r"^(On .{5,200}wrote:\s*$|Le .{5,200}a [ée]crit\s*:\s*$|Am .{5,200}schrieb.*:\s*$|"
                            r"-{2,}\s*(Original Message|Forwarded message|Message d'origine)\s*-{2,}|"
                            r"From:\s.+|De\s?:\s.+|Von:\s.+|_{10,})", re.I)


def init_schema(conn: sqlite3.Connection) -> None:
    from .db import _ensure_columns
    from .sender import init_schema as init_sender

    init_sender(conn)
    conn.executescript(SCHEMA)
    _ensure_columns(conn, "replies", REPLY_COLUMNS)
    conn.commit()


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------------ parsing helpers

def addr(value: str | None) -> str:
    return (parseaddr(value or "")[1] or "").strip().lower()


def message_ids(msg: Message) -> list[str]:
    ids: list[str] = []
    for h in ("In-Reply-To", "References"):
        ids += MSGID_RX.findall(str(msg.get(h) or ""))
    return list(dict.fromkeys(ids))


def text_of(msg: Message) -> str:
    """Plain text of the message (first text/plain part, else text/html stripped)."""
    plain = html = None
    for part in msg.walk():
        if part.is_multipart() or part.get_content_disposition() == "attachment":
            continue
        ctype = part.get_content_type()
        try:
            content = part.get_content()
        except Exception:
            payload = part.get_payload(decode=True) or b""
            content = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else str(payload)
        if not isinstance(content, str):
            continue
        if ctype == "text/plain" and plain is None:
            plain = content
        elif ctype == "text/html" and html is None:
            html = content
    if plain is not None:
        return plain
    if html is not None:
        from .sources.base import html_to_text

        return html_to_text(html)
    return ""


def new_text(text: str) -> str:
    """The part the sender wrote: stop at the first quote header / quoted line block."""
    out = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if QUOTE_START_RX.match(line.strip()) or line.lstrip().startswith(">"):
            break
        out.append(line)
    return "\n".join(out).strip()


def all_text(msg: Message) -> str:
    """Every textual part incl. delivery-status and attached headers (for bounce parsing)."""
    chunks = []
    for part in msg.walk():
        ctype = part.get_content_type()
        if ctype in ("message/delivery-status", "message/rfc822", "text/rfc822-headers") or part.get_content_maintype() == "text":
            payload = part.get_payload(decode=True)
            if isinstance(payload, bytes):
                chunks.append(payload.decode("utf-8", errors="replace"))
            elif isinstance(part.get_payload(), list):
                for sub in part.get_payload():
                    if isinstance(sub, Message):
                        chunks.append(str(sub))
            elif isinstance(part.get_payload(), str):
                chunks.append(part.get_payload())
    return "\n".join(chunks)


def is_bounce(msg: Message) -> bool:
    if BOUNCE_FROM_RX.match(addr(msg.get("From"))) or msg.get("X-Failed-Recipients"):
        return True
    return msg.get_content_type() == "multipart/report" and \
        (msg.get_param("report-type") or "").lower() == "delivery-status"


def bounce_info(msg: Message) -> dict[str, Any]:
    """{'hard': bool, 'recipients': [...], 'original_ids': [...]}"""
    text = all_text(msg)
    statuses = STATUS_RX.findall(text)
    actions = [a.lower() for a in ACTION_RX.findall(text)]
    subject = str(msg.get("Subject") or "")
    if statuses:
        hard = "5" in statuses
    elif actions:
        hard = "failed" in actions
    else:
        hard = not re.search(r"\b(delay|delayed|retry|will retry|temporar)", subject + "\n" + text[:2000], re.I)
    rcpts = [r.lower() for r in FINAL_RCPT_RX.findall(text)]
    rcpts += [a.lower() for _n, a in getaddresses([str(msg.get("X-Failed-Recipients") or "")]) if a]
    ids = ORIG_MSGID_RX.findall(text)
    return {"hard": hard, "recipients": list(dict.fromkeys(rcpts)), "original_ids": list(dict.fromkeys(ids))}


def is_auto_reply(msg: Message) -> bool:
    auto = str(msg.get("Auto-Submitted") or "").strip().lower()
    if auto and auto != "no":
        return True
    if msg.get("X-Autoreply") or msg.get("X-Autorespond") or msg.get("X-Auto-Response-Suppress"):
        return True
    if str(msg.get("Precedence") or "").strip().lower() in ("auto_reply", "bulk", "junk", "list"):
        return True
    return bool(AUTO_SUBJECT_RX.match(re.sub(r"^\s*((re|aw|fwd?|tr)\s*:\s*)+", "", str(msg.get("Subject") or ""), flags=re.I)))


def norm_subject(s: str) -> str:
    s = re.sub(r"^\s*((re|aw|sv|fwd?|tr|wg)\s*:\s*)+", "", s or "", flags=re.I)
    return re.sub(r"\s+", " ", s).strip().lower()


# ------------------------------------------------------------------ matching

def _outreach_by_ids(conn: sqlite3.Connection, ids: list[str]) -> sqlite3.Row | None:
    for mid in ids:
        r = conn.execute("SELECT * FROM outreach WHERE mode = 'live' AND message_id = ?", (mid,)).fetchone()
        if r:
            return r
    return None


def match_reply(conn: sqlite3.Connection, msg: Message, sender: str) -> tuple[sqlite3.Row | None, str | None]:
    r = _outreach_by_ids(conn, message_ids(msg))
    if r:
        return r, "message_id"
    r = conn.execute("SELECT * FROM outreach WHERE mode = 'live' AND to_email = ? ORDER BY sent_at DESC LIMIT 1",
                     (sender,)).fetchone()
    if r:
        return r, "address"
    from .contacts import FREE_MAIL

    dom = sender.split("@", 1)[-1]
    if dom and dom not in FREE_MAIL:
        subj = norm_subject(str(msg.get("Subject") or ""))
        for r in conn.execute("""SELECT o.* FROM outreach o JOIN companies c ON c.id = o.company_id
                                 WHERE o.mode = 'live' AND c.domain = ? ORDER BY o.sent_at DESC""", (dom,)):
            if subj and norm_subject(r["subject"] or "") and norm_subject(r["subject"]) in subj:
                return r, "domain_subject"
    return None, None


def match_bounce(conn: sqlite3.Connection, info: dict[str, Any]) -> tuple[sqlite3.Row | None, str | None]:
    r = _outreach_by_ids(conn, info["original_ids"])
    if r:
        return r, "bounce_original"
    for rcpt in info["recipients"]:
        r = conn.execute("SELECT * FROM outreach WHERE mode = 'live' AND to_email = ? ORDER BY sent_at DESC LIMIT 1",
                         (rcpt,)).fetchone()
        if r:
            return r, "bounce_recipient"
    return None, None


def classify(conn: sqlite3.Connection, msg: Message, own: set[str]) -> dict[str, Any]:
    """{'kind': own|unmatched|reply|opt_out|bounce|bounce_soft|auto_reply, 'outreach': row|None, ...}"""
    sender = addr(msg.get("From"))
    if msg.get("X-JobSearch-Report") or sender in own:
        return {"kind": "own", "outreach": None, "from": sender}
    if is_bounce(msg):
        info = bounce_info(msg)
        row, how = match_bounce(conn, info)
        return {"kind": ("bounce" if info["hard"] else "bounce_soft") if row else "unmatched", "outreach": row,
                "matched_by": how, "from": sender, "snippet": ", ".join(info["recipients"])[:300]}
    row, how = match_reply(conn, msg, sender)
    if not row:
        return {"kind": "unmatched", "outreach": None, "from": sender}
    body = new_text(text_of(msg))
    if is_auto_reply(msg):
        kind = "auto_reply"
    elif OPT_OUT_RX.search(body) or OPT_OUT_RX.search(norm_subject(str(msg.get("Subject") or ""))):
        kind = "opt_out"
    else:
        kind = "reply"
    return {"kind": kind, "outreach": row, "matched_by": how, "from": sender,
            "snippet": re.sub(r"\s+", " ", body)[:300]}


# ------------------------------------------------------------------ effects

def apply(conn: sqlite3.Connection, res: dict[str, Any], msg: Message, now: datetime) -> bool:
    """Store + act on one matched message. False if this Message-ID was already processed."""
    from .contacts import add_dnc
    from .followups import supersede_stopped

    o = res["outreach"]
    mid = str(msg.get("Message-ID") or "").strip() or f"<no-id-{hash(msg.as_bytes())}>"
    try:
        received = _iso(parsedate_to_datetime(str(msg.get("Date"))))
    except Exception:
        received = None
    cur = conn.execute("""INSERT OR IGNORE INTO replies (message_id, outreach_id, company_id, contact_id, kind,
                          matched_by, from_email, subject, received_at, snippet, detected_at)
                          VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                       (mid, o["id"], o["company_id"], o["contact_id"], res["kind"], res.get("matched_by"),
                        res.get("from"), str(msg.get("Subject") or "")[:200], received, res.get("snippet"), _iso(now)))
    if cur.rowcount == 0:
        return False
    kind = res["kind"]
    if kind == "bounce":
        conn.execute("UPDATE outreach SET status = 'bounced', error = COALESCE(error, 'bounced (DSN)') WHERE id = ?",
                     (o["id"],))
        conn.execute("UPDATE contacts SET status = 'rejected', reject_reason = 'bounced' WHERE id = ?",
                     (o["contact_id"],))
        add_dnc(conn, o["to_email"], None, "bounced")
    elif kind in ("reply", "opt_out"):
        new_status = "replied" if kind == "reply" else "opted_out"
        c = conn.execute("SELECT domain FROM companies WHERE id = ?", (o["company_id"],)).fetchone()
        domain = c["domain"] if c else None
        conn.execute("""UPDATE outreach SET status = ? WHERE mode = 'live' AND status = 'sent' AND company_id IN
                        (SELECT id FROM companies WHERE id = ? OR (domain IS NOT NULL AND domain = ?))""",
                     (new_status, o["company_id"], domain))
        reason = "replied" if kind == "reply" else "opted out"
        for email in {o["to_email"], res.get("from") or ""} - {""}:
            add_dnc(conn, email, domain, reason)
    conn.commit()
    supersede_stopped(conn)
    return True


# ------------------------------------------------------------------ IMAP

class GmailIMAP:
    """Read-only INBOX access (EXAMINE: nothing is marked read). Credentials from env only, never logged."""

    def __init__(self) -> None:
        st = config.settings().get("replies", {})
        self.host, self.port = st.get("imap_host", "imap.gmail.com"), int(st.get("imap_port", 993))
        self.mailbox = st.get("mailbox", "INBOX")
        self.user = config.env("GMAIL_ADDRESS") or ""
        self._password = config.env("GMAIL_APP_PASSWORD") or ""
        self._imap: imaplib.IMAP4_SSL | None = None

    def __enter__(self) -> "GmailIMAP":
        if not self.user or not self._password:
            raise RuntimeError("GMAIL_ADDRESS / GMAIL_APP_PASSWORD not set")
        self._imap = imaplib.IMAP4_SSL(self.host, self.port, timeout=60)
        self._imap.login(self.user, self._password)
        typ, _ = self._imap.select(f'"{self.mailbox}"', readonly=True)
        if typ != "OK":
            raise RuntimeError(f"cannot open mailbox {self.mailbox}")
        return self

    def since(self, day: datetime) -> list[bytes]:
        assert self._imap is not None
        typ, data = self._imap.uid("SEARCH", None, f"(SINCE {day:%d-%b-%Y})")
        return (data[0] or b"").split() if typ == "OK" and data else []

    def fetch(self, uid: bytes) -> bytes | None:
        assert self._imap is not None
        typ, data = self._imap.uid("FETCH", uid, "(BODY.PEEK[])")
        for item in data or []:
            if isinstance(item, tuple) and len(item) == 2:
                return item[1]
        return None

    def __exit__(self, *exc) -> None:
        try:
            if self._imap:
                self._imap.logout()
        except Exception:
            pass


def check_replies(conn: sqlite3.Connection, *, days: int | None = None, dry_run: bool = False,
                  now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                  imap_factory: Callable[[], Any] = GmailIMAP) -> dict[str, Any]:
    """Scan the inbox since the last check (minus a 2-day overlap) or since the first live email.
    `days` forces the window; `dry_run` classifies and reports but changes nothing."""
    from .sender import kv_get, kv_set, own_addresses

    init_schema(conn)
    now = now_fn()
    stats: dict[str, Any] = {"scanned": 0, "kinds": {}, "matched": [], "new": 0, "status": "ok", "message": ""}
    first = conn.execute("SELECT MIN(sent_at) FROM outreach WHERE mode = 'live'").fetchone()[0]
    if days is None and not first:
        stats.update(status="skipped", message="no live email sent yet")
        return stats
    last = kv_get(conn, "replies_last_check")
    if days is not None:
        since = now - timedelta(days=days)
    else:
        since = datetime.fromisoformat(first.replace("Z", "+00:00")) - timedelta(days=1)
        if last:
            since = max(since, datetime.fromisoformat(last.replace("Z", "+00:00")) - timedelta(days=2))
    stats["since"] = since.date().isoformat()
    own = own_addresses()
    try:
        with imap_factory() as box:
            for uid in box.since(since):
                raw = box.fetch(uid)
                if not raw:
                    continue
                stats["scanned"] += 1
                msg = message_from_bytes(raw, policy=default_policy)
                res = classify(conn, msg, own)
                stats["kinds"][res["kind"]] = stats["kinds"].get(res["kind"], 0) + 1
                if res["outreach"] is None:
                    continue
                o = res["outreach"]
                item = {"kind": res["kind"], "to": o["to_email"], "from": res.get("from"),
                        "subject": str(msg.get("Subject") or "")[:80], "snippet": (res.get("snippet") or "")[:120]}
                if not dry_run and apply(conn, res, msg, now):
                    stats["new"] += 1
                    stats["matched"].append(item)
                elif dry_run:
                    stats["matched"].append(item)
    except Exception as e:  # login / network: report, never crash the pipeline
        stats.update(status="error", message=f"{type(e).__name__}: {str(e)[:120]}" if "password" not in str(e).lower()
                     else type(e).__name__)
        log.error("check-replies failed: %s", stats["message"])
        return stats
    if not dry_run and days is None:
        kv_set(conn, "replies_last_check", _iso(now))
    return stats

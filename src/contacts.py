"""Phase 4: find contacts, cheapest source first, stopping at the first source that gives a usable address.

Per company (outreach_type job/cold, active, highest score first):
  1. job_post      emails published in the company's kept job posts (high confidence)
  2. website       emails published on the company's OWN site: /careers /jobs /contact /about /team, only addresses
                   on the company's domain; robots.txt respected; polite delay; budget per run
  3. remoteintech  the 'How to apply' email of the company's remoteintech profile (medium confidence), used only
                   once the website was checked and gave nothing (the company's own site wins)
Always (every run): import new rows of config/manual_contacts.csv (dedupe vs contacts and do_not_contact).

NEVER invents addresses: every email stored here was literally published (post, site, list) or supplied in
manual_contacts.csv. Final accept/reject (MX, catch-all, DNC, one sequence per domain) happens in verify (Phase 5).
"""
from __future__ import annotations

import csv
import json
import logging
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from . import config
from .sources.base import NON_COMPANY_HOSTS, domain_matches_company, extract_emails, registrable_host

log = logging.getLogger(__name__)

CONTACT_COLUMNS = {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "company_id": "INTEGER NOT NULL",
    "job_id": "INTEGER",                 # set when the contact relates to a specific kept job
    "name": "TEXT",
    "title": "TEXT",
    "email": "TEXT NOT NULL UNIQUE",     # lower-case
    "email_kind": "TEXT",                # person / hiring / generic
    "source": "TEXT NOT NULL",           # job_post / website / remoteintech / manual (or the CSV's source value)
    "source_url": "TEXT",                # where it was published
    "found_at": "TEXT NOT NULL",
    "confidence": "TEXT",                # high / medium / low
    "status": "TEXT DEFAULT 'new'",      # new -> verified / standby / rejected (Phase 5); contacted (Phase 7)
    "mx_ok": "INTEGER",                  # Phase 5: 1 MX found, 0 no mail server, NULL not checked / DNS error
    "reject_reason": "TEXT",             # Phase 5: why rejected (or why on standby)
    "notes": "TEXT",
    "priority": "INTEGER",               # Phase 5: 1 hiring, 2 person, 3 general (small co), 4 general (size unknown)
    "mx_hosts": "TEXT",                  # Phase 5: JSON list of MX hosts (lowest preference first)
    "mx_checked_at": "TEXT",             # Phase 5
    "verified_at": "TEXT",               # Phase 5: last time verify evaluated this contact
}

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS contacts (
    {", ".join(f"{k} {v}" for k, v in CONTACT_COLUMNS.items())}
);
CREATE INDEX IF NOT EXISTS idx_contacts_company ON contacts(company_id);
CREATE TABLE IF NOT EXISTS do_not_contact (
    email TEXT PRIMARY KEY,
    domain TEXT,
    reason TEXT,
    added_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dnc_domain ON do_not_contact(domain);
"""

# ------------------------------------------------------------------ address classification

BLOCKED_LOCALS = {
    "noreply", "no-reply", "no_reply", "donotreply", "do-not-reply", "support", "sales", "privacy", "billing",
    "abuse", "security", "legal", "dpo", "gdpr", "compliance", "accounts", "accounting", "invoice", "invoices",
    "finance", "payments", "webmaster", "postmaster", "hostmaster", "admin", "root", "mailer-daemon", "press",
    "media", "pr", "marketing", "newsletter", "unsubscribe", "notifications", "alerts", "help", "helpdesk",
    "service", "customerservice", "customer-service", "customersuccess", "orders", "shop", "store", "partners",
    "partnerships", "investors", "ir", "events", "feedback", "bugs", "reply", "bounce", "devnull", "spam",
}
PLACEHOLDER_LOCALS = {"jane.doe", "john.doe", "jane.diaz", "janedoe", "johndoe", "jdoe", "name",
                      "yourname", "your.name", "firstname.lastname", "first.last", "firstname", "you", "user",
                      "username", "email", "example", "test", "someone"}
HIRING_LOCALS = re.compile(r"^(employment|\w*jobs?|\w*careers?|hr|hiring|recruit\w*|talent\w*|people|apply|applications?|join(us)?|"
                           r"work(withus)?|team-?hiring|cv|resumes?|staffing|humanresources|rh|emploi|candidatures?)$")
GENERIC_LOCALS = {"hello", "hi", "hey", "contact", "contactus", "info", "questions", "team", "office", "mail", "inquiries",
                  "enquiries", "general", "howdy", "bonjour", "hallo", "connect", "founders"}
# substrings that mark non-application mailboxes (EEO/accommodation desks, privacy, sales, tracking ids)
BLOCKED_SUBSTRINGS = re.compile(r"accommodat|candidateprotection|candidateprivacy|privacy|accessib|^eeo|^ada$|sentry|"
                                r"^demo|^partner|^import|^bd$|^biz|^business|^creators?$|payroll|benefits|^ops$|^team[a-z]{3,}$|"
                                r"abuse|^sales|^support|^billing|^legal|^security|^press|^marketing|^media|^programs?$|"
                                r"^hello[a-z]{3,}$|u002f|[0-9a-f]{12,}")
FREE_MAIL = {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "yahoo.com", "proton.me", "protonmail.com",
             "icloud.com", "me.com", "live.com", "fastmail.com", "hey.com", "pm.me", "gmx.com", "gmx.de", "zoho.com"}


def classify_address(email: str) -> tuple[str, str | None]:
    """Return (kind, blocked_reason). kind: person / hiring / generic / blocked."""
    local = email.split("@", 1)[0].lower()
    base = re.split(r"[+]", local)[0]
    if base in PLACEHOLDER_LOCALS or email.split("@", 1)[1].lower() in ("example.com", "example.org", "domain.com"):
        return "blocked", f"placeholder address '{base}@'"
    if base in BLOCKED_LOCALS or base.startswith(("noreply", "no-reply", "donotreply", "bounce")):
        return "blocked", f"role address '{base}@'"
    if BLOCKED_SUBSTRINGS.search(base) or len(base) > 40:
        return "blocked", f"not an application mailbox '{base}@'"
    if HIRING_LOCALS.match(base):
        return "hiring", None
    if base in GENERIC_LOCALS:
        return "generic", None
    return "person", None


PERSON_PAGE_RX = re.compile(r"/(team|about|contact|people|company)", re.I)
CAREERS_PAGE_RX = re.compile(r"/(careers?|jobs?|join(-?us)?|work-?with-?us|hiring|vacanc\w*|open-?(positions|roles)|"
                             r"positions|opportunities)(/|$|\?|#|\.)", re.I)


def size_class(team_size: int | None, small_max: int, size_is_min: bool | int = False) -> str:
    """'small' (known <= small_max), 'large' (known > small_max, also from a lower bound like '400+'),
    'unknown' (no size, or only a lower bound that doesn't settle it, e.g. '50+')."""
    if team_size is None:
        return "unknown"
    if team_size > small_max:
        return "large"
    return "unknown" if size_is_min else "small"


def generic_context(source: str, source_url: str | None) -> str | None:
    """Where a general address (info@, hello@...) was published, for the unknown-size rule (user, 2026-11-30):
    'careers_page' = the company's own careers/jobs page, 'job_post' = inside a job ad (an application address
    published for applicants). None = anywhere else (contact/about page, list profile, manual CSV)."""
    if source == "job_post":
        return "job_post"
    if source == "website" and source_url and CAREERS_PAGE_RX.search(urlsplit(source_url).path or "/"):
        return "careers_page"
    return None


def generic_rule(size_cls: str, context: str | None, team_size: int | None = None) -> tuple[bool, str | None]:
    """General addresses (user rule, 2026-11-30): OK at a company known to be <= 200 people; NEVER at a company
    known to be larger; with an unknown size only when found on a careers/jobs page (or in a job ad)."""
    if size_cls == "small":
        return True, None
    if size_cls == "large":
        return False, f"general address at a company of {team_size}+ people"
    if context in ("careers_page", "job_post"):
        return True, None
    return False, "general address, company size unknown, not on a careers/jobs page"


SOURCE_RANK = {"job_post": 0, "manual": 1, "website": 2, "remoteintech": 3}


def contact_priority(kind: str, size_cls: str) -> int:
    """Lower = preferred. Hiring mailboxes first, then named people, then general addresses at known-small
    companies, then general addresses at companies of unknown size (user: lower priority than hiring addresses)."""
    if kind == "hiring":
        return 1
    if kind == "person":
        return 2
    return 3 if size_cls == "small" else 4


def usable(email: str, team_size: int | None, small_max: int, size_is_min: bool | int = False) -> bool:
    """Rule for addresses published in a job post."""
    kind, _ = classify_address(email)
    if kind == "blocked":
        return False
    if kind == "generic":
        return generic_rule(size_class(team_size, small_max, size_is_min), "job_post")[0]
    return True


def usable_on_site(email: str, team_size: int | None, small_max: int, page_url: str, domain: str,
                   size_is_min: bool | int = False) -> bool:
    """Stricter rule for addresses found on a company website: hiring mailboxes always; generic ones for known-small
    companies, or on a careers/jobs page when the size is unknown; personal addresses only at known-small companies
    and only on a team/about/contact page (not the homepage, where example/placeholder addresses appear).
    The address must be on the company's exact domain."""
    if email.split("@", 1)[1].lower() != domain:
        return False
    kind, _ = classify_address(email)
    cls = size_class(team_size, small_max, size_is_min)
    if kind == "hiring":
        return True
    if kind == "generic":
        return generic_rule(cls, generic_context("website", page_url))[0]
    if kind == "person":
        path = urlsplit(page_url).path or "/"
        return cls == "small" and bool(PERSON_PAGE_RX.search(path))
    return False


def confidence_for(source: str, kind: str) -> str:
    if source in ("job_post", "website"):
        return "high" if kind in ("hiring", "person") else "medium"
    return "medium"


def email_on_domain(email: str, domain: str) -> bool:
    d = email.split("@", 1)[1].lower()
    return d == domain or d.endswith("." + domain)


# ------------------------------------------------------------------ website extraction

def decode_cfemail(hexstr: str) -> str | None:
    """Cloudflare 'email protection' only hides an address that IS published on the page; decode it."""
    try:
        data = bytes.fromhex(hexstr)
        key = data[0]
        return "".join(chr(b ^ key) for b in data[1:])
    except (ValueError, IndexError):
        return None


_FORM_ATTR_RX = re.compile(r"""\s(?:placeholder|value)\s*=\s*(?:"[^"]*"|'[^']*')""", re.I)
_ESCAPE_RX = re.compile(r"\?u00[0-9a-f]{2}", re.I)


def emails_from_html(html: str) -> list[str]:
    """Published addresses on a page. Form placeholders/values (example addresses) are removed first, and
    JSON escapes such as '\u003e' are dropped so they can't glue onto an address."""
    html = _ESCAPE_RX.sub(" ", _FORM_ATTR_RX.sub(" ", html))
    found = set(extract_emails(html))
    try:
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup.select("[data-cfemail]"):
            e = decode_cfemail(tag.get("data-cfemail", ""))
            if e:
                found.update(extract_emails(e))
        for a in soup.find_all("a", href=True):
            m = re.search(r"/cdn-cgi/l/email-protection#([0-9a-f]+)", a["href"])
            if m:
                e = decode_cfemail(m.group(1))
                if e:
                    found.update(extract_emails(e))
    except Exception:  # malformed HTML: regex results are still valid
        pass
    return sorted(found)


def crawl_company_site(http, domain: str, team_size: int | None, small_max: int, paths: list[str],
                       size_is_min: bool | int = False) -> tuple[list[tuple[str, str]], int]:
    """Visit the company's own pages in order; return [(email, page_url)] from the first page that has a usable
    address on the company's domain. Pages that redirect off the company's domain (e.g. to an ATS) are ignored."""
    from .http_client import RobotsDisallowed

    pages = 0
    for path in paths:
        url = f"https://{domain}{path}"
        try:
            r = http.get(url, ttl_hours=24 * 7)
        except RobotsDisallowed:
            log.info("robots.txt disallows %s", url)
            continue
        except Exception as e:  # DNS/TLS/timeouts: the site is unreachable, stop here
            log.info("site %s unreachable: %s", domain, type(e).__name__)
            break
        pages += 1
        if not r.ok:
            continue
        final_host = registrable_host(r.url)
        if not (final_host == domain or final_host.endswith("." + domain)):
            continue
        hits = [(e, r.url) for e in emails_from_html(r.text)
                if usable_on_site(e, team_size, small_max, r.url, domain, size_is_min)]
        if hits:
            return hits, pages
    return [], pages


# ------------------------------------------------------------------ storage

def init_schema(conn: sqlite3.Connection) -> None:
    from .companies import init_schema as init_companies
    from .db import _ensure_columns

    init_companies(conn)
    conn.executescript(SCHEMA)
    _ensure_columns(conn, "contacts", CONTACT_COLUMNS)
    conn.commit()


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def in_dnc(conn: sqlite3.Connection, email: str) -> bool:
    """Address listed, or its domain blocked (a row's `domain` blocks the whole domain; never free-mail domains)."""
    dom = email.split("@", 1)[1]
    if conn.execute("SELECT 1 FROM do_not_contact WHERE email = ?", (email,)).fetchone():
        return True
    return dom not in FREE_MAIL and conn.execute("SELECT 1 FROM do_not_contact WHERE domain = ?",
                                                 (dom,)).fetchone() is not None


def add_dnc(conn: sqlite3.Connection, email: str | None, domain: str | None, reason: str) -> None:
    """Permanent do-not-contact row. `domain` (when given and not free-mail) blocks the WHOLE company domain;
    leave it None to block only the address (bounces). A domain-only row has email NULL."""
    email = (email or "").strip().lower() or None
    domain = (domain or "").strip().lower() or None
    if domain in FREE_MAIL:
        domain = None
    if email:
        row = conn.execute("SELECT domain FROM do_not_contact WHERE email = ?", (email,)).fetchone()
        if row:
            if domain and not row["domain"]:
                conn.execute("UPDATE do_not_contact SET domain = ?, reason = ? WHERE email = ?", (domain, reason, email))
            return
    elif not domain or conn.execute("SELECT 1 FROM do_not_contact WHERE domain = ?", (domain,)).fetchone():
        return
    conn.execute("INSERT INTO do_not_contact (email, domain, reason, added_at) VALUES (?, ?, ?, ?)",
                 (email, domain, reason, _now()))


def add_contact(conn: sqlite3.Connection, company_id: int, email: str, source: str, source_url: str | None,
                job_id: int | None = None, name: str | None = None, title: str | None = None,
                confidence: str | None = None, notes: str | None = None) -> bool:
    email = email.strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-z]{2,}", email) or in_dnc(conn, email):
        return False
    if conn.execute("SELECT 1 FROM contacts WHERE email = ?", (email,)).fetchone():
        return False
    kind, _ = classify_address(email)
    conn.execute(
        """INSERT INTO contacts (company_id, job_id, name, title, email, email_kind, source, source_url, found_at,
               confidence, status, notes) VALUES (?,?,?,?,?,?,?,?,?,?, 'new', ?)""",
        (company_id, job_id, name, title, email, kind, source, source_url, _now(),
         confidence or confidence_for(source, kind), notes),
    )
    return True


def import_manual_contacts(conn: sqlite3.Connection) -> dict[str, int]:
    from .companies import upsert_company

    path = config.CONFIG_DIR / "manual_contacts.csv"
    stats = {"rows": 0, "added": 0, "duplicate_or_dnc": 0, "invalid": 0}
    if not path.is_file():
        return stats
    with open(path, encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            email = (row.get("email") or "").strip().lower()
            if not email:
                continue
            stats["rows"] += 1
            if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-z]{2,}", email):
                stats["invalid"] += 1
                continue
            domain = (row.get("domain") or "").strip().lower() or email.split("@", 1)[1]
            domain = registrable_host(domain if "://" in domain else "http://" + domain)
            cid = upsert_company(conn, {"name": (row.get("company") or domain).strip(), "domain": domain,
                                        "website": f"https://{domain}", "domain_source": "manual"}, "manual_contact")
            src = (row.get("source") or "manual").strip() or "manual"
            ok = add_contact(conn, cid, email, src if src.startswith("manual") else f"manual:{src}", None,
                             name=(row.get("name") or "").strip() or None, title=(row.get("title") or "").strip() or None,
                             confidence="medium", notes=(row.get("notes") or "").strip() or None)
            stats["added" if ok else "duplicate_or_dnc"] += 1
    conn.commit()
    return stats


# ------------------------------------------------------------------ main step

def find_contacts(conn: sqlite3.Connection, http=None, max_websites: int | None = None) -> dict[str, Any]:
    from .sources import make_session

    init_schema(conn)
    cst = config.settings().get("contacts", {})
    small_max = int(config.settings().get("companies", {}).get("small_company_max_size", 200))
    max_sites = int(cst.get("max_websites_per_run", 80) if max_websites is None else max_websites)
    recheck = timedelta(days=int(cst.get("website_recheck_days", 30)))
    paths = cst.get("website_paths", ["/careers", "/jobs", "/contact", "/about", "/team"])
    now = datetime.now(timezone.utc)
    t0 = time.monotonic()
    # hard time cap for the crawl, so the rest of the daily run (verify, drafts, sending) always gets its share
    deadline = t0 + 60 * float(cst.get("max_crawl_minutes", 30))
    stats: dict[str, Any] = {"job_post": 0, "website": 0, "remoteintech": 0, "websites_crawled": 0, "pages": 0,
                             "crawl_stopped_by_time": False}

    stats["manual"] = import_manual_contacts(conn)

    companies = conn.execute(
        """SELECT * FROM companies c
           WHERE outreach_type IN ('job', 'cold') AND COALESCE(active, 1) = 1
             AND NOT EXISTS (SELECT 1 FROM contacts k WHERE k.company_id = c.id AND k.status != 'rejected')
           ORDER BY CASE outreach_type WHEN 'job' THEN 0 ELSE 1 END, COALESCE(best_job_score, score) DESC, score DESC"""
    ).fetchall()
    for c in companies:
        c = dict(c)
        size, domain, size_min = c.get("team_size"), c.get("domain"), c.get("size_is_min") or 0
        cls = size_class(size, small_max, size_min)

        # 1. emails published in the company's kept job posts
        found = False
        for j in conn.execute("SELECT id, url, post_emails FROM jobs WHERE company_id = ? AND status = 'kept' "
                              "ORDER BY score DESC", (c["id"],)):
            for e in json.loads(j["post_emails"] or "[]"):
                edom = e.split("@", 1)[1]
                if any(edom == h or edom.endswith("." + h) for h in NON_COMPANY_HOSTS):
                    continue  # a job board's / ATS's own address
                if not (edom in FREE_MAIL or (domain and email_on_domain(e, domain)) or domain_matches_company(edom, c["name"])):
                    continue  # probably a recruiting agency or unrelated address
                if usable(e, size, small_max, size_min) and add_contact(conn, c["id"], e, "job_post", j["url"],
                                                                        job_id=j["id"]):
                    stats["job_post"] += 1
                    found = True
        if found or not domain:
            continue

        # 2. the company's own website (budgeted, re-checked at most every website_recheck_days)
        checked = c.get("website_checked_at")
        due = not checked or now - datetime.fromisoformat(checked.replace("Z", "+00:00")) > recheck
        if due and stats["websites_crawled"] < max_sites and time.monotonic() > deadline:
            stats["crawl_stopped_by_time"] = True
        elif due and stats["websites_crawled"] < max_sites:
            if http is None:
                http = make_session()
            hits, pages = crawl_company_site(http, domain, size, small_max, paths, size_min)
            stats["websites_crawled"] += 1
            stats["pages"] += pages
            conn.execute("UPDATE companies SET website_checked_at = ? WHERE id = ?", (_now(), c["id"]))
            for e, url in hits:
                if add_contact(conn, c["id"], e, "website", url, job_id=c.get("best_job_id")):
                    stats["website"] += 1
                    found = True
            conn.commit()
            checked = _now()
        if found:
            continue

        # 3. remoteintech 'How to apply' address, only after the website was checked (own site wins)
        if checked and "remoteintech" in (c.get("origins") or ""):
            for e in json.loads(c.get("apply_emails") or "[]"):
                kind, _ = classify_address(e)
                if kind == "blocked" or (kind == "generic" and not generic_rule(cls, None)[0]):
                    continue
                if add_contact(conn, c["id"], e, "remoteintech", c.get("profile_url"), job_id=c.get("best_job_id"),
                               confidence="medium"):
                    stats["remoteintech"] += 1
                    break
    conn.commit()
    stats["crawl_seconds"] = round(time.monotonic() - t0, 1)

    stats["companies_with_contact"] = {
        t: conn.execute("""SELECT COUNT(DISTINCT c.id) FROM companies c JOIN contacts k ON k.company_id = c.id
                           WHERE c.outreach_type = ? AND k.status != 'rejected'""", (t,)).fetchone()[0]
        for t in ("job", "cold")}
    stats["companies_total"] = {
        t: conn.execute("SELECT COUNT(*) FROM companies WHERE outreach_type = ? AND COALESCE(active,1)=1",
                        (t,)).fetchone()[0] for t in ("job", "cold")}
    if now.weekday() == int(cst.get("contact_targets_weekday", 0)):
        stats["targets_exported"] = export_contact_targets(conn)
    return stats


def export_contact_targets(conn: sqlite3.Connection) -> int:
    """Top-N companies (highest score) still missing a contact, for the user / the other agent to look up."""
    n = int(config.settings().get("contacts", {}).get("contact_targets_top_n", 25))
    rows = conn.execute(
        """SELECT c.score, c.name, c.domain, c.outreach_type, c.team_size, c.regions, j.title AS job_title,
                  j.url AS job_url, c.profile_url, c.website_checked_at
           FROM companies c LEFT JOIN jobs j ON j.id = c.best_job_id
           WHERE c.outreach_type IN ('job', 'cold') AND COALESCE(c.active, 1) = 1
             AND NOT EXISTS (SELECT 1 FROM contacts k WHERE k.company_id = c.id AND k.status != 'rejected')
           ORDER BY COALESCE(c.best_job_score, c.score) DESC, c.score DESC LIMIT ?""", (n,)).fetchall()
    path = config.EXPORTS_DIR / "contact_targets.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["score", "company", "domain", "outreach_type", "team_size", "regions", "open_job", "job_url",
                    "profile_url", "website_checked_at"])
        for r in rows:
            w.writerow(list(r))
    return len(rows)

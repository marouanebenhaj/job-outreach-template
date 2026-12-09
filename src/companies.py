"""Phase 3: companies table.

Sources (each company keeps the list of origins it came from):
  job           companies of KEPT jobs (Phase 2) -> outreach_type 'job' (email about the opening)
  remoteintech  remoteintech/remote-jobs company profiles (ISC license), downloaded as ONE repo tarball from
                codeload.github.com, refreshed weekly; filtered to remote regions + my tech
  yc            yc-oss/api 'hiring.json' (unofficial daily export of YC's public directory, GitHub Pages),
                refreshed every 3 days; filtered to remote-friendly software companies.
                ycombinator.com itself is NOT fetched (no official API; robots.txt disallows /companies?*)
  manual        config/manual_companies.csv (company,domain,notes), re-read every run

Companies without a kept job get outreach_type 'cold' (short "open to remote opportunities" email, Phase 6)
when they have a domain and score >= companies.cold_min_score (manual companies always qualify).
"""
from __future__ import annotations

import ast
import csv
import io
import json
import logging
import re
import sqlite3
import tarfile
from datetime import datetime, timezone
from typing import Any

import yaml

from . import config
from .filter import compile_skills, home_from_profile, is_bonus_match, match_skills
from .software_check import field_check, is_tech_field, software_check
from .sources.base import domain_from_url, norm_company, registrable_host

log = logging.getLogger(__name__)

COMPANY_COLUMNS = {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "name": "TEXT NOT NULL",
    "name_norm": "TEXT NOT NULL",
    "domain": "TEXT",                    # registrable host of the company's own website (never an ATS/job board)
    "website": "TEXT",
    "origins": "TEXT",                   # JSON list: job / remoteintech / yc / manual
    "team_size": "INTEGER",              # numeric estimate (YC team_size, remoteintech size bucket upper bound)
    "size_hint": "TEXT",                 # as published ('1-10', 'small', '58')
    "remote_policy": "TEXT",             # remoteintech remote_policy / YC 'Fully Remote' ...
    "regions": "TEXT",                   # as published
    "tech": "TEXT",                      # JSON list of technologies/tags
    "description": "TEXT",               # short blurb (<= 600 chars), used for personalisation
    "apply_text": "TEXT",                # remoteintech 'How to apply' section
    "apply_emails": "TEXT",              # JSON: emails written in that section (published by the list)
    "profile_url": "TEXT",               # remoteintech / YC page
    "is_hiring": "INTEGER",              # 1 if a list says so or we have a kept job
    "open_jobs": "TEXT",                 # JSON list of kept job ids
    "best_job_id": "INTEGER",
    "best_job_score": "INTEGER",
    "outreach_type": "TEXT",             # job / cold / none
    "score": "INTEGER",                  # 0-100 company fit (for cold outreach priority)
    "score_reasons": "TEXT",             # JSON list
    "notes": "TEXT",                     # manual_companies.csv notes
    "domain_source": "TEXT",             # where the domain came from: list / job_field / post_link / apply_link / post_email / manual
    "profile_updated_at": "TEXT",        # remoteintech front-matter updatedAt (staleness penalty)
    "active": "INTEGER DEFAULT 1",       # 0 = homepage did not load (enrich) -> never contacted
    "inactive_reason": "TEXT",
    "homepage_checked_at": "TEXT",
    "website_checked_at": "TEXT",        # last contacts website crawl (contacts.py)
    "tech_text": "TEXT",                 # remoteintech 'Company technologies' section (<= 1000 chars)
    "excluded_reason": "TEXT",           # software_check failure or company_overrides.csv exclude -> outreach none
    "size_source": "TEXT",               # where team_size came from: yc / remoteintech / profile_text / job_post
    "size_is_min": "INTEGER DEFAULT 0",  # 1 = team_size is only a lower bound ("400+ people")
    "created_at": "TEXT NOT NULL",
    "updated_at": "TEXT NOT NULL",
}

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS companies (
    {", ".join(f"{k} {v}" for k, v in COMPANY_COLUMNS.items())}
);
CREATE INDEX IF NOT EXISTS idx_companies_name ON companies(name_norm);
CREATE UNIQUE INDEX IF NOT EXISTS idx_companies_domain ON companies(domain) WHERE domain IS NOT NULL;
"""

SIZE_BUCKETS = {"tiny": (10, "1-10"), "small": (50, "11-50"), "medium": (200, "51-200"), "large": (1000, "201-1000"),
                "enterprise": (5000, "1000+")}
SOFTWARE_YC_INDUSTRIES = {"B2B", "Fintech", "Consumer", "Education", "Healthcare", "Government", "Real Estate and Construction"}
HARDWARE_TAGS = {"hardware", "hard tech", "robotics", "manufacturing", "biotech", "drug discovery", "therapeutics",
                 "medical devices", "space exploration", "aerospace", "climate tech hardware", "nuclear",
                 "agriculture", "construction", "food tech", "consumer products", "diagnostics"}


def init_schema(conn: sqlite3.Connection) -> None:
    from .db import _ensure_columns

    conn.executescript(SCHEMA)
    _ensure_columns(conn, "companies", COMPANY_COLUMNS)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}
    if "company_id" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN company_id INTEGER")
    conn.commit()


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pylist(v: Any) -> list[str]:
    """yc-oss stores lists either as JSON lists or as Python-repr strings ("['A', 'B']")."""
    if isinstance(v, list):
        return [str(x) for x in v]
    if isinstance(v, str) and v.startswith("["):
        try:
            val = ast.literal_eval(v)  # literals only, never executes code
        except (ValueError, SyntaxError):
            return []
        return [str(x) for x in val] if isinstance(val, (list, tuple)) else []
    return []


def _int(v: Any) -> int | None:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ upsert

def upsert_company(conn: sqlite3.Connection, rec: dict[str, Any], origin: str) -> int:
    """Merge by domain first, then by normalized name. Never overwrites a known value with an empty one."""
    rec = {k: v for k, v in rec.items() if v not in (None, "", [], {})}
    name = rec.get("name") or ""
    nn = norm_company(name)
    domain = rec.get("domain")
    row = None
    if domain:
        row = conn.execute("SELECT * FROM companies WHERE domain = ?", (domain,)).fetchone()
    if row is None and nn:
        cands = conn.execute("SELECT * FROM companies WHERE name_norm = ?", (nn,)).fetchall()
        # same name: merge only if domains don't conflict
        row = next((c for c in cands if not c["domain"] or not domain or c["domain"] == domain), None)
    now = _now()
    for k in ("tech", "apply_emails", "open_jobs"):
        if k in rec and not isinstance(rec[k], str):
            rec[k] = json.dumps(rec[k], ensure_ascii=False)
    if row is None:
        rec.update(name=name, name_norm=nn, origins=json.dumps([origin]), created_at=now, updated_at=now)
        cols = [c for c in rec if c in COMPANY_COLUMNS]
        cur = conn.execute(f"INSERT INTO companies ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                           [rec[c] for c in cols])
        return int(cur.lastrowid)
    origins = sorted(set(json.loads(row["origins"] or "[]")) | {origin})
    updates = {"origins": json.dumps(origins), "updated_at": now}
    for k, v in rec.items():
        if k in COMPANY_COLUMNS and k not in ("id", "name", "name_norm", "origins", "created_at"):
            if row[k] in (None, "", "[]") or k in ("is_hiring", "notes"):
                updates[k] = v
    if domain and not row["domain"]:
        clash = conn.execute("SELECT id FROM companies WHERE domain = ?", (domain,)).fetchone()
        if clash:
            updates.pop("domain", None)
    sets = ", ".join(f"{k} = ?" for k in updates)
    conn.execute(f"UPDATE companies SET {sets} WHERE id = ?", [*updates.values(), row["id"]])
    return int(row["id"])


# ------------------------------------------------------------------ sources

def _md_section(body: str, heading: str) -> str:
    m = re.search(rf"^##\s*{re.escape(heading)}\s*$(.*?)(?=^##\s|\Z)", body, re.M | re.S | re.I)
    return m.group(1).strip() if m else ""


def parse_remoteintech_profile(text: str) -> dict[str, Any] | None:
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)$", text, re.S)
    if not m:
        return None
    try:
        fm = yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError:
        return None
    body = m.group(2)
    from .sources.base import extract_emails

    size = str(fm.get("company_size") or "").lower()
    team, hint = SIZE_BUCKETS.get(size, (None, size or None))
    size_text = _md_section(body, "Company size")
    size_source = "remoteintech" if team else None
    size_is_min = 0
    if team is None and size_text:
        parsed = parse_size_hint(size_text)
        if parsed:
            team, size_is_min, size_source = parsed[0], int(not parsed[1]), "profile_text"
    apply_text = _md_section(body, "How to apply")
    return {
        "name": str(fm.get("title") or "").strip(),
        "website": fm.get("website"),
        "domain": domain_from_url(fm.get("website")),
        "regions": str(fm.get("region") or ""),
        "remote_policy": str(fm.get("remote_policy") or ""),
        "team_size": team,
        "size_hint": size_text or hint,
        "size_source": size_source,
        "size_is_min": size_is_min,
        "tech": [str(t) for t in (fm.get("technologies") or [])],
        "description": re.sub(r"\s+", " ", _md_section(body, "Company blurb"))[:600],
        "tech_text": _md_section(body, "Company technologies")[:1000],
        "apply_text": apply_text[:1000],
        "apply_emails": extract_emails(apply_text),
        "profile_url": f"https://remoteintech.company/{fm.get('slug')}/" if fm.get("slug") else None,
        "profile_updated_at": str(fm.get("updatedAt") or fm.get("addedAt") or "") or None,
        "domain_source": "list",
    }


def parse_size_hint(text: str) -> tuple[int, bool] | None:
    """A published 'Company size' text: '20-50', '~10', 'Fewer than 10 people.', '15+', '30 people', '51-200'.
    Returns (size, exact) like company_size.parse_size; ranges use the upper bound, 'N+' is a lower bound."""
    t = (text or "").strip().lower()
    m = re.match(r"^(?:fewer than|less than|under|up to)\s+(\d+)", t)
    if m:
        return int(m.group(1)), True
    m = re.match(r"^(?:about|around|approximately|approx\.?|~)?\s*(\d{1,3}(?:,\d{3})*|\d+)\s*(?:-|–|to)\s*(\d{1,3}(?:,\d{3})*|\d+)", t)
    if m:
        return int(m.group(2).replace(",", "")), True
    m = re.match(r"^(?:about|around|approximately|approx\.?|~|over|more than|&gt;|>)?\s*(\d{1,3}(?:,\d{3})*|\d+)\s*(\+)?", t)
    if m:
        lower = bool(m.group(2)) or t.startswith(("over", "more than", "&gt;", ">"))
        return int(m.group(1).replace(",", "")), not lower
    from .company_size import parse_size

    return parse_size(text)


def fetch_remoteintech(http, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    data = http.get_bytes(cfg["url"])
    out = []
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for member in tar.getmembers():
            # only read company markdown files; never extract to disk
            if not member.isfile() or not re.search(r"/src/companies/[^/]+\.md$", member.name):
                continue
            fh = tar.extractfile(member)
            if fh is None:
                continue
            rec = parse_remoteintech_profile(fh.read(200_000).decode("utf-8", errors="replace"))
            if rec and rec["name"]:
                out.append(rec)
    return out


def keep_remoteintech(rec: dict[str, Any], cfg: dict[str, Any], skills) -> bool:
    region = (rec.get("regions") or "").lower()
    if not any(r in region for r in cfg.get("keep_regions", ["worldwide"])):
        return False
    text = " ".join([" ".join(rec.get("tech") or []), rec.get("tech_text") or "", rec.get("description") or ""])
    return bool(match_skills(text, skills))


def fetch_yc(http, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    items = http.get(cfg["url"], ttl_hours=cfg.get("refresh_hours", 72)).json()
    out = []
    for c in items:
        regions = _pylist(c.get("regions"))
        tags = _pylist(c.get("tags")) + _pylist(c.get("industries"))
        out.append({
            "name": str(c.get("name") or "").strip(),
            "website": c.get("website"),
            "domain": domain_from_url(c.get("website")),
            "regions": ", ".join(regions),
            "remote_policy": "fully remote" if "Fully Remote" in regions else
                             ("remote" if "Remote" in regions else ("partly remote" if "Partly Remote" in regions else "")),
            "team_size": _int(c.get("team_size")),
            "size_source": "yc" if _int(c.get("team_size")) else None,
            "size_hint": str(c.get("team_size") or ""),
            "tech": tags,
            "description": re.sub(r"\s+", " ", f"{c.get('one_liner') or ''}. {c.get('long_description') or ''}")[:600],
            "profile_url": c.get("url"),
            "is_hiring": 1 if str(c.get("isHiring")).lower() == "true" else 0,
            "domain_source": "list",
            "_industry": c.get("industry"),
            "_status": c.get("status"),
            "_regions": regions,
        })
    return out


def keep_yc(rec: dict[str, Any], cfg: dict[str, Any]) -> bool:
    if rec.get("_status") not in ("Active", "Public"):
        return False
    regions = set(rec.get("_regions") or [])
    remote_ok = "Fully Remote" in regions or (
        regions & {"Remote", "Partly Remote"} and regions & set(cfg.get("remote_with_regions", [])))
    if not remote_ok:
        return False
    if rec.get("_industry") not in SOFTWARE_YC_INDUSTRIES:
        return False
    tags = {t.lower() for t in rec.get("tech") or []}
    software_tags = tags - HARDWARE_TAGS
    return bool(software_tags) and not (tags & HARDWARE_TAGS and len(software_tags) <= 2)


def read_manual_companies() -> list[dict[str, Any]]:
    path = config.CONFIG_DIR / "manual_companies.csv"
    if not path.is_file():
        return []
    out = []
    with open(path, encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            name = (row.get("company") or "").strip()
            dom = (row.get("domain") or "").strip()
            if not name and not dom:
                continue
            domain = domain_from_url(dom) if dom else None
            out.append({"name": name or dom, "domain": domain, "website": f"https://{domain}" if domain else None,
                        "notes": (row.get("notes") or "").strip(), "domain_source": "manual" if domain else None})
    return out


# ------------------------------------------------------------------ scoring

def profile_age_years(c: dict[str, Any]) -> float | None:
    raw = c.get("profile_updated_at")
    if not raw or "remoteintech" not in (c.get("origins") or ""):
        return None
    try:
        d = datetime.fromisoformat(str(raw)[:10]).replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return (datetime.now(timezone.utc) - d).days / 365.25


def base_domain(host: str) -> str:
    """customers.twilio.com -> twilio.com, shop.acme.co.uk -> acme.co.uk."""
    parts = host.lower().split(".")
    if len(parts) >= 3 and parts[-2] in {"co", "com", "org", "net", "ac", "gov"} and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def discover_job_domain(job: dict[str, Any]) -> tuple[str | None, str | None]:
    d, src = _discover_job_domain(job)
    return (base_domain(d), src) if d else (None, None)


def _discover_job_domain(job: dict[str, Any]) -> tuple[str | None, str | None]:
    """Company domain for a job that has none, ONLY from data in the post: (1) post links whose domain matches the
    company name, (2) an apply link on the company's own site, (3) the domain of an email published in the post
    when it matches the company name. ATS/job boards are never used. Emails are not created or collected here."""
    from .sources.base import domain_matches_company

    company = job.get("company") or ""
    extra = json.loads(job.get("extra") or "{}") if isinstance(job.get("extra"), str) else (job.get("extra") or {})
    for d in extra.get("link_domains") or []:
        if domain_matches_company(d, company):
            return d, "post_link"
    apply = job.get("apply_url")
    d = domain_from_url(apply) if apply else None
    if d:
        host = registrable_host(apply)
        if domain_matches_company(d, company) or re.match(r"(careers|jobs|apply)\.", host):
            return d, "apply_link"
    for e in json.loads(job.get("post_emails") or "[]"):
        d = e.split("@", 1)[1]
        if domain_from_url("https://" + d) and domain_matches_company(d, company):
            return d, "post_email"
    return None, None

def score_company(c: dict[str, Any], profile: dict[str, Any], st: dict[str, Any], skills) -> tuple[int, list[str]]:
    reasons = []
    origins = json.loads(c.get("origins") or "[]")
    tech = json.loads(c.get("tech") or "[]")
    text = " ".join([" ".join(tech), c.get("description") or ""])
    sk = match_skills(text, skills)
    sk_pts = min(35, 7 * len(sk))
    reasons.append(f"stack +{sk_pts}: " + (", ".join(sk) if sk else "no confirmed skill found"))

    regions = (c.get("regions") or "").lower()
    policy = (c.get("remote_policy") or "").lower()
    home = home_from_profile(profile)
    home_regions = [r for r in home.regions if r in regions] + (["africa"] if "africa" in home.regions and "africa" in regions else [])
    if "worldwide" in regions or home_regions:
        rp, why = 25, "hires worldwide" + (f" / {home_regions[0]}" if home_regions else "")
    elif "europe" in regions and ("fully" in policy or "remote" in policy):
        rp, why = 15, "remote in Europe (contractor angle)"
    elif "fully remote" in policy or "fully-remote" in policy:
        rp, why = 15, "fully remote"
    elif "job" in origins:
        rp, why = 20, "has a kept job that fits your location rules"
    elif "remote" in policy:
        rp, why = 8, "remote (region unclear)"
    else:
        rp, why = 5, "remote policy unknown"
    reasons.append(f"remote +{rp}: {why}")

    size = c.get("team_size")
    small = int(st.get("small_company_max_size", 200))
    if size is None:
        sz = 8
    elif size <= 50:
        sz = 15
    elif size <= small:
        sz = 12
    elif size <= 1000:
        sz = 6
    else:
        sz = 3
    reasons.append(f"size +{sz}: {size if size is not None else 'unknown'}")

    if c.get("best_job_score") is not None:
        hp = 15
        reasons.append(f"hiring +15: kept job scored {c['best_job_score']}")
    elif c.get("is_hiring"):
        hp = 10
        reasons.append("hiring +10: listed as hiring")
    else:
        hp = 0
        reasons.append("hiring +0: no hiring signal")

    fp = 10 if sk else 4
    reasons.append(f"field +{fp}: " + ("uses your skills" if sk else "skills unclear"))
    score = sk_pts + rp + sz + hp + fp
    bonus = profile.get("bonus") or {}
    if bonus.get("signals") and is_bonus_match({"title": "", "company": c.get("name", ""), "description": text},
                                               bonus.get("signals") or []):
        b = int(bonus.get("points", 10))
        score += b
        reasons.append(f"{bonus.get('label') or 'special interest'} +{b}")
    if "manual" in origins:
        score += 20
        reasons.append("added by hand +20")
    age = profile_age_years(c)
    if age is not None and "job" not in origins:
        if age >= 5:
            score -= 20
            reasons.append(f"remoteintech profile not updated for {age:.1f} years -20")
        elif age >= 3:
            score -= 10
            reasons.append(f"remoteintech profile not updated for {age:.1f} years -10")
    return max(0, min(100, score)), reasons


# ------------------------------------------------------------------ size + removed list

def fill_sizes_from_posts(conn: sqlite3.Connection) -> int:
    """Companies with no known size get one from their kept job posts ("we're a team of 30", "400+ people").
    Sizes from lists (YC, remoteintech) are never overwritten; post-derived sizes are refreshed every run."""
    from .company_size import parse_size

    n = 0
    rows = conn.execute("""SELECT id, open_jobs FROM companies WHERE open_jobs IS NOT NULL
                           AND (team_size IS NULL OR size_source = 'job_post')""").fetchall()
    for r in rows:
        best = None
        for jid in json.loads(r["open_jobs"] or "[]"):
            j = conn.execute("SELECT description FROM jobs WHERE id = ?", (jid,)).fetchone()
            res = parse_size(j["description"]) if j and j["description"] else None
            if res and (best is None or (res[1] and not best[1]) or (res[1] == best[1] and res[0] > best[0])):
                best = res
        if best:
            conn.execute("UPDATE companies SET team_size = ?, size_is_min = ?, size_source = 'job_post' WHERE id = ?",
                         (best[0], int(not best[1]), r["id"]))
            n += 1
    conn.commit()
    return n


def export_removed(removed: list[dict[str, Any]]) -> None:
    """exports/removed_companies.csv: companies removed by the software check or company_overrides.csv, for review."""
    path = config.EXPORTS_DIR / "removed_companies.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["company", "domain", "origins", "reason", "profile_url"])
        for r in sorted(removed, key=lambda x: x["name"].lower()):
            w.writerow([r["name"], r["domain"], r.get("origins", ""), r["reason"], r["profile_url"]])


# ------------------------------------------------------------------ company_overrides.csv

TRUE_WORDS = {"true", "yes", "y", "1", "x"}


def read_company_overrides(path=None) -> dict[str, dict[str, Any]]:
    """config/company_overrides.csv (domain,size,exclude,notes), user-maintained.
    size: overrides any detected size (exact). exclude=true: removed from all outreach."""
    path = path or config.CONFIG_DIR / "company_overrides.csv"
    out: dict[str, dict[str, Any]] = {}
    if not path.is_file():
        return out
    with open(path, encoding="utf-8-sig", newline="") as fh:
        for i, row in enumerate(csv.DictReader(fh), start=2):
            raw = (row.get("domain") or "").strip()
            dom = (domain_from_url(raw) if "/" in raw or raw.startswith("http") else raw) or ""
            dom = dom.lower().removeprefix("www.")
            if not dom:
                continue
            size_raw = (row.get("size") or "").strip().replace(",", "")
            size = None
            if size_raw:
                if size_raw.isdigit():
                    size = int(size_raw)
                else:
                    log.warning("company_overrides.csv line %d: size %r is not a number, ignored", i, size_raw)
            out[dom] = {"domain": dom, "size": size,
                        "exclude": (row.get("exclude") or "").strip().lower() in TRUE_WORDS,
                        "notes": (row.get("notes") or "").strip()}
    return out


def override_for(domain: str | None, overrides: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    if not domain or not overrides:
        return None
    d = domain.lower().removeprefix("www.")
    return overrides.get(d) or overrides.get(base_domain(d))


def apply_overrides(conn: sqlite3.Connection, overrides: dict[str, dict[str, Any]] | None = None) -> dict[str, int]:
    """Write override sizes (size_source='override', exact) and exclusions into the companies table.
    A size that is no longer overridden is cleared (lists / job posts fill it again). Idempotent; also called by
    `verify`, so an edit to the CSV takes effect even if `companies` did not run."""
    overrides = read_company_overrides() if overrides is None else overrides
    sized = excluded = 0
    for c in conn.execute("SELECT id, domain, size_source FROM companies").fetchall():
        ov = override_for(c["domain"], overrides)
        if ov and ov["size"] is not None:
            conn.execute("UPDATE companies SET team_size = ?, size_is_min = 0, size_source = 'override' WHERE id = ?",
                         (ov["size"], c["id"]))
            sized += 1
        elif c["size_source"] == "override":
            conn.execute("UPDATE companies SET team_size = NULL, size_is_min = 0, size_source = NULL WHERE id = ?",
                         (c["id"],))
        if ov and ov["exclude"]:
            conn.execute("UPDATE companies SET excluded_reason = ?, outreach_type = 'none' WHERE id = ?",
                         ("excluded in company_overrides.csv" + (f" ({ov['notes']})" if ov["notes"] else ""), c["id"]))
            excluded += 1
    conn.commit()
    return {"rows": len(overrides), "sized": sized, "excluded": excluded}


# ------------------------------------------------------------------ runner

def build_companies(conn: sqlite3.Connection, http=None, force_refresh: bool = False) -> dict[str, Any]:
    from .sources import iso, make_session, rate_limit_reason, _record

    init_schema(conn)
    st = config.settings()
    cst = st.get("companies", {})
    profile = config.profile()
    skills = compile_skills(profile)
    http = http or make_session()
    now = datetime.now(timezone.utc)
    stats: dict[str, Any] = {}
    tech = is_tech_field(profile)

    # (b) curated lists, refreshed on their own schedule (history in source_runs)
    for name, fetch, keep in (("remoteintech", fetch_remoteintech, lambda r, c: keep_remoteintech(r, c, skills)),
                              ("yc", fetch_yc, keep_yc)):
        cfg = cst.get(name) or {}
        res = {"source": f"companies:{name}", "status": "ok", "fetched": 0, "kept": 0, "inserted": 0,
               "duplicates": 0, "requests": 0, "duration_s": 0.0, "message": ""}
        if not cfg.get("enabled", True) or not tech:
            res.update(status="disabled", message="" if tech else "tech-company list; your field is not tech (profile field.tech)")
            stats[name] = res
            continue
        limited = None if force_refresh else rate_limit_reason(
            conn, f"companies:{name}", {"min_hours_between_runs": cfg.get("refresh_hours", 168)}, now)
        if limited:
            res.update(status="skipped", message=limited)
            stats[name] = res
            _record(conn, now, res)
            continue
        r0 = http.network_requests
        try:
            recs = fetch(http, cfg)
            res["fetched"] = len(recs)
            kept = [r for r in recs if r["name"] and keep(r, cfg)]
            res["kept"] = len(kept)
            before = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
            for r in kept:
                cid = upsert_company(conn, {k: v for k, v in r.items() if not k.startswith("_")}, name)
                if name == "remoteintech" and r.get("tech_text"):
                    conn.execute("UPDATE companies SET tech_text = ? WHERE id = ?", (r["tech_text"], cid))
            res["inserted"] = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0] - before
            res["duplicates"] = res["kept"] - res["inserted"]
        except Exception as e:  # a list being down must not stop the pipeline
            log.exception("company source %s failed", name)
            res.update(status="error", message=f"{type(e).__name__}: {str(e)[:200]}")
        res["requests"] = http.network_requests - r0
        stats[name] = res
        _record(conn, now, res)
    conn.commit()

    # (c) manual companies (every run)
    manual = read_manual_companies()
    for r in manual:
        upsert_company(conn, r, "manual")
    stats["manual"] = {"kept": len(manual)}

    # (a) companies of kept jobs (every run) + link jobs.company_id
    conn.execute("UPDATE companies SET open_jobs = NULL, best_job_id = NULL, best_job_score = NULL")
    jobs = conn.execute("SELECT id, company, company_domain, score, extra, apply_url, post_emails FROM jobs "
                        "WHERE status = 'kept' ORDER BY score DESC").fetchall()
    found_domains = 0
    for j in jobs:
        domain, dsrc = j["company_domain"], "job_field" if j["company_domain"] else None
        if not domain:
            domain, dsrc = discover_job_domain(dict(j))
            if domain:
                found_domains += 1
                conn.execute("UPDATE jobs SET company_domain = ? WHERE id = ?", (domain, j["id"]))
        cid = upsert_company(conn, {"name": j["company"], "domain": domain, "domain_source": dsrc,
                                    "website": f"https://{domain}" if domain else None,
                                    "is_hiring": 1}, "job")
        conn.execute("UPDATE jobs SET company_id = ? WHERE id = ?", (cid, j["id"]))
        row = conn.execute("SELECT open_jobs, best_job_score FROM companies WHERE id = ?", (cid,)).fetchone()
        open_jobs = json.loads(row["open_jobs"] or "[]") + [j["id"]]
        if row["best_job_score"] is None or (j["score"] or 0) > row["best_job_score"]:
            conn.execute("UPDATE companies SET best_job_id = ?, best_job_score = ? WHERE id = ?", (j["id"], j["score"], cid))
        conn.execute("UPDATE companies SET open_jobs = ? WHERE id = ?", (json.dumps(open_jobs), cid))
    stats["job"] = {"kept": len(jobs), "domains_found": found_domains}
    overrides = read_company_overrides()
    stats["overrides"] = apply_overrides(conn, overrides)
    stats["sizes_from_posts"] = fill_sizes_from_posts(conn)

    # score + outreach type
    min_cold = int(cst.get("cold_min_score", 55))
    counts: dict[str, int] = {}
    min_terms = int(cst.get("min_tech_terms", 2))
    removed: list[dict[str, Any]] = []
    for c in conn.execute("SELECT * FROM companies").fetchall():
        c = dict(c)
        score, reasons = score_company(c, profile, cst, skills)
        origins = json.loads(c["origins"] or "[]")
        has_job = bool(c.get("open_jobs") and json.loads(c["open_jobs"]))
        ov = override_for(c.get("domain"), overrides)
        if ov and ov["exclude"]:
            reason = "excluded in company_overrides.csv" + (f" ({ov['notes']})" if ov["notes"] else "")
        elif "manual" in origins:
            reason = None  # the user added it by hand: never removed by the software check
        else:
            rec = dict(c, tech=json.loads(c.get("tech") or "[]"))
            # origin "job" = it had a kept software job (possibly expired since): that still vouches for it
            reason = software_check(rec, min_terms, origins, has_job or "job" in origins) if tech                 else field_check(rec, profile)
        excluded = bool(reason)
        conn.execute("UPDATE companies SET excluded_reason = ? WHERE id = ?", (reason, c["id"]))
        if excluded:
            removed.append({"name": c["name"], "domain": c.get("domain"), "origins": ",".join(origins),
                            "reason": reason, "profile_url": c.get("profile_url")})
        stale = profile_age_years(c)
        awaiting_check = ("job" not in origins and "manual" not in origins and stale is not None
                          and stale >= float(st.get("enrich", {}).get("stale_profile_years", 3))
                          and (not c.get("homepage_checked_at")
                               or str(c.get("inactive_reason") or "").startswith("homepage not checkable")))
        if c.get("active") == 0 or excluded:
            otype = "none"
        elif awaiting_check and not (c.get("open_jobs") and json.loads(c["open_jobs"])):
            otype = "none"  # stale profile: cold only after enrich confirms the homepage loads
        elif c.get("open_jobs") and json.loads(c["open_jobs"]):
            otype = "job"
        elif c.get("domain") and ("manual" in origins or score >= min_cold):
            otype = "cold"
        else:
            otype = "none"
        counts[otype] = counts.get(otype, 0) + 1
        conn.execute("UPDATE companies SET score = ?, score_reasons = ?, outreach_type = ? WHERE id = ?",
                     (score, json.dumps(reasons, ensure_ascii=False), otype, c["id"]))
    conn.commit()
    stats["removed_not_software"] = removed
    export_removed(removed)
    stats["outreach_type"] = counts
    stats["total"] = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
    stats["with_domain"] = conn.execute("SELECT COUNT(*) FROM companies WHERE domain IS NOT NULL").fetchone()[0]
    stats["at"] = iso(now)
    return stats

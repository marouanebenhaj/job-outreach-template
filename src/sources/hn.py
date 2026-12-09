"""Hacker News 'Ask HN: Who is hiring?' threads via the public HN Algolia API (no key, no robots.txt).
Each top-level comment is one company's post; by thread rules the first line is usually
'Company | Role | Location | REMOTE/ONSITE | ...'. Job URL = the HN comment permalink."""
from __future__ import annotations

import re
from datetime import timedelta

from .base import Job, domain_from_url, extract_emails, html_to_text, links_in_html, normalize_employment_type, parse_dt

_ROLE_RX = re.compile(
    r"engineer|developer|programmer|devops|sre\b|scientist|full[- ]?stack|frontend|front[- ]end|backend|"
    r"back[- ]end|mobile|ios|android|ml\b|machine learning|data|architect|founding|swe\b|software|platform",
    re.I,
)
_LOC_RX = re.compile(
    r"remote|on-?site|hybrid|anywhere|worldwide|global|emea|europe|\beu\b|\bus\b|usa|\buk\b|canada|"
    r"timezone|time zone|\btz\b|utc|gmt|\bcet\b|\best\b|\bpst\b|\bet\b|\bpt\b|americas|apac|latam|"
    r"san francisco|sf\b|new york|nyc|london|berlin|paris|amsterdam|toronto|seattle|boston|austin",
    re.I,
)
_SALARY_RX = re.compile(r"[$€£]\s?\d|\d+\s?k\b|\d{2,3},\d{3}|salary|equity", re.I)
_CITY_COUNTRY_RX = re.compile(r"^[A-Z][\w .'-]+,\s*[A-Z][\w .'-]+$")
_URL_RX = re.compile(r"https?://\S+|\b[\w-]+\.(?:com|io|ai|co|dev|app|org|net|tech|so|xyz)\b\S*", re.I)


def parse_first_line(first_line: str) -> dict | None:
    """Parse 'Company | Role | Location | ...'. Returns None when the line isn't pipe-structured."""
    parts = [p.strip(" -–—\t") for p in re.split(r"\s*\|\s*", first_line) if p.strip(" -–—\t")]
    if len(parts) < 2:
        return None
    company = _URL_RX.sub("", parts[0])
    company = re.sub(r"\s*\((?:https?://)?[^)]*\.[a-z]{2,}[^)]*\)", "", company)  # "(acme.com)"
    company = re.sub(r"\(\s*\)", "", company)
    company = re.sub(r"\s+", " ", company).strip(" ,;:-(*")
    rest = parts[1:]
    # some posts start with the location ("Cologne, Germany | UMH | Product Engineer"): use the first
    # part that is neither a location, a role, a salary nor a URL as the company
    if _LOC_RX.search(company) or _CITY_COUNTRY_RX.match(company):
        for i, part in enumerate(rest):
            if not (_LOC_RX.search(part) or _ROLE_RX.search(part) or _SALARY_RX.search(part) or _URL_RX.search(part)):
                company = part.strip(" ,;:-(*")
                rest = [parts[0]] + rest[:i] + rest[i + 1:]
                break
    title = next((p for p in rest if _ROLE_RX.search(p) and not _LOC_RX.fullmatch(p)), None) or rest[0]
    locs = [p for p in rest if p is not title and _LOC_RX.search(p) and not _SALARY_RX.search(p)]
    salary = next((p for p in rest if p is not title and _SALARY_RX.search(p)), "")
    return {
        "company": company[:120],
        "title": _URL_RX.sub("", title).strip()[:200],
        "location_text": " | ".join(locs)[:300],
        "salary": salary[:120],
        "first_line": first_line[:500],
    }


def _hiring_threads(http, cfg, ctx) -> list[dict]:
    data = http.get(cfg["search_url"], params={"tags": "story,author_whoishiring", "hitsPerPage": 12}).json()
    threads = []
    for h in data.get("hits", []):
        title = h.get("title") or ""
        created = parse_dt(h.get("created_at"))
        if title.lower().startswith("ask hn: who is hiring") and created:
            threads.append({"id": h["objectID"], "title": title, "created": created})
    threads.sort(key=lambda t: t["created"], reverse=True)
    # Threads are monthly. A thread started up to ~35 days before the cutoff can still hold comments
    # newer than the cutoff (comments are date-filtered in the query).
    oldest_thread = ctx.cutoff - timedelta(days=35)
    return [t for t in threads if t["created"] >= oldest_thread][: int(cfg.get("max_threads", 2))]


def fetch(http, cfg, ctx) -> list[Job]:
    jobs = []
    cutoff_ts = int(ctx.cutoff.timestamp())
    for thread in _hiring_threads(http, cfg, ctx):
        data = http.get(cfg["search_url"], params={
            "tags": f"comment,story_{thread['id']}",
            "numericFilters": f"created_at_i>{cutoff_ts}",
            "hitsPerPage": 1000,
        }).json()
        for c in data.get("hits", []):
            if str(c.get("parent_id")) != str(thread["id"]):
                continue  # replies to posts, not posts
            html = c.get("comment_text") or ""
            text = html_to_text(html)
            if not text:
                continue
            first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
            parsed = parse_first_line(first)
            if not parsed or not parsed["company"]:
                continue
            domain = next((d for d in (domain_from_url(u) for u in links_in_html(html)) if d), None)
            if not domain:
                m = re.search(r"\b((?:[\w-]+\.)+(?:com|io|ai|co|dev|app|org|net|tech|so))\b", first, re.I)
                domain = domain_from_url(m.group(1)) if m else None
            cid = c.get("objectID")
            jobs.append(Job(
                source="hn",
                external_id=str(cid),
                url=f"https://news.ycombinator.com/item?id={cid}",
                title=parsed["title"],
                company=parsed["company"],
                company_domain=domain,
                location_text=parsed["location_text"] or first[:300],
                employment_type=normalize_employment_type(first),
                salary=parsed["salary"],
                tags=["hn-who-is-hiring"],
                description=text,
                post_emails=extract_emails(html, text),
                links=links_in_html(html),
                extra={"thread": thread["title"], "thread_id": thread["id"], "first_line": parsed["first_line"],
                       "author": c.get("author")},
                posted_at=parse_dt(c.get("created_at")),
            ))
    return jobs

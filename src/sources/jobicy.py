"""Jobicy public Jobs API (unified endpoint /api/jobs, no key). Terms: clearly credit Jobicy with a direct
link to the source, and send applicants to the job URL from the feed. The public feed covers a 7-day
publication window (3 h delay), so daily runs accumulate the 30-day history in our DB.
The paid 'commercial' key (direct ATS links, $0.01/job) is NOT used."""
from __future__ import annotations

from .base import (links_in_html, Job, as_float, extract_emails, html_to_text, normalize_employment_type, norm_period,
                   parse_dt, salary_text)


def fetch(http, cfg, ctx) -> list[Job]:
    params = {"count": cfg.get("count", 100), "industry": ",".join(cfg.get("industries", ["engineering"]))}
    jobs = []
    cursor = None
    for _ in range(int(cfg.get("max_pages", 5))):
        p = dict(params)
        if cursor:
            p["cursor"] = cursor
        data = http.get(cfg["url"], params=p).json()
        for it in data.get("jobs", []):
            html = it.get("jobDescription") or ""
            lo, hi = as_float(it.get("salaryMin")), as_float(it.get("salaryMax"))
            cur = it.get("salaryCurrency") if (lo or hi) else None
            period = norm_period(it.get("salaryPeriod")) if (lo or hi) else None
            jobs.append(Job(
                source="jobicy",
                external_id=str(it.get("id")),
                url=it.get("url") or "",
                title=htmltitle(it.get("jobTitle")),
                company=(it.get("companyName") or "").strip(),
                location_text=it.get("jobGeo") or "",
                employment_type=normalize_employment_type(it.get("jobType")),
                salary=salary_text(lo, hi, cur, period),
                salary_min=lo, salary_max=hi, salary_currency=cur, salary_period=period,
                tags=list(it.get("jobIndustry") or []) + ([f"level:{it['jobLevel']}"] if it.get("jobLevel") else []),
                description=html_to_text(html),
                post_emails=extract_emails(html),
                links=links_in_html(html),
                extra={"job_level": it.get("jobLevel")},
                posted_at=parse_dt(it.get("pubDate")),
            ))
        cursor = data.get("nextCursor")
        if not cursor or not data.get("hasMore", True):
            break
    return jobs


def htmltitle(s: str | None) -> str:
    return html_to_text(s or "").replace("\n", " ").strip()

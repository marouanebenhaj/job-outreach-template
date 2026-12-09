"""Remote OK public API. Terms (from the API's own 'legal' field): link back to the Remote OK job URL
and mention Remote OK as the source. One request returns the latest ~100 jobs (all categories)."""
from __future__ import annotations

from .base import links_in_html, Job, as_float, extract_emails, html_to_text, normalize_employment_type, parse_dt, salary_text


def fetch(http, cfg, ctx) -> list[Job]:
    data = http.get(cfg["url"]).json()
    jobs = []
    for it in data:
        if not isinstance(it, dict) or "position" not in it:
            continue  # first element is the legal notice
        html = it.get("description") or ""
        lo, hi = as_float(it.get("salary_min")), as_float(it.get("salary_max"))
        jobs.append(Job(
            source="remoteok",
            external_id=str(it.get("id")),
            url=(it.get("url") or "").replace("remoteOK.com", "remoteok.com"),
            title=(it.get("position") or "").strip(),
            company=(it.get("company") or "").strip(),
            location_text=(it.get("location") or "").strip(),
            employment_type=normalize_employment_type(it.get("tags")),
            salary=salary_text(lo, hi, "USD", "year"),
            salary_min=lo, salary_max=hi, salary_currency="USD" if (lo or hi) else None,
            salary_period="year" if (lo or hi) else None,
            tags=[t for t in (it.get("tags") or []) if isinstance(t, str)],
            description=html_to_text(html),
            post_emails=extract_emails(html),
            links=links_in_html(html),
            apply_url=it.get("apply_url"),
            posted_at=parse_dt(it.get("epoch") or it.get("date")),
        ))
    return jobs

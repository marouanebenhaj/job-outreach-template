"""Working Nomads public JSON endpoint (/api/exposed_jobs/). robots.txt allows everything; the terms
page has no restriction on the public feed. We link back to the Working Nomads job URL."""
from __future__ import annotations

from .base import links_in_html, Job, extract_emails, html_to_text, normalize_employment_type, parse_dt


def fetch(http, cfg, ctx) -> list[Job]:
    data = http.get(cfg["url"]).json()
    jobs = []
    for it in data:
        html = it.get("description") or ""
        tags = [t.strip() for t in (it.get("tags") or "").split(",") if t.strip()]
        jobs.append(Job(
            source="workingnomads",
            external_id=it.get("url"),
            url=it.get("url") or "",
            title=(it.get("title") or "").strip(),
            company=(it.get("company_name") or "").strip(),
            location_text=(it.get("location") or "").strip(),
            employment_type=normalize_employment_type(tags, it.get("title")),
            tags=tags,
            description=html_to_text(html),
            post_emails=extract_emails(html),
            links=links_in_html(html),
            extra={"category": it.get("category_name")},
            posted_at=parse_dt(it.get("pub_date")),
        ))
    return jobs

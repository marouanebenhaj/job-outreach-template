"""Remotive official public API.

ROBOTS.TXT EXCEPTION (approved by the user on 2026-11-28):
remotive.com/robots.txt contains 'Disallow: /api/*' for all user agents, but Remotive's official API
documentation (https://github.com/remotive-com/remote-jobs-api, linked from the API's own 'legal notice')
explicitly grants developers access to https://remotive.com/api/remote-jobs. We therefore:
  - call ONLY that documented endpoint (the exception is limited to that URL prefix in sources.yaml;
    every other Remotive URL is still blocked by the robots check), never the website;
  - call it at most once per run and at most once per ~20 h (fetch_all enforces min_hours_between_runs and
    max_requests_per_day=4, Remotive's documented maximum), with the 12 h HTTP cache on top;
  - keep the Remotive job URL and credit Remotive as the source (their attribution rule);
  - accept the 24 h delay Remotive applies to API listings.
Switch: settings.yaml -> fetch.remotive_enabled (set false if Remotive objects or its terms change)."""
from __future__ import annotations

from .base import links_in_html, Job, extract_emails, html_to_text, normalize_employment_type, parse_dt


def fetch(http, cfg, ctx) -> list[Job]:
    # One request for all categories; non-software jobs are filtered out locally.
    data = http.get(cfg["url"], ttl_hours=20).json()
    jobs = []
    for it in data.get("jobs", []):
        html = it.get("description") or ""
        jobs.append(Job(
            source="remotive",
            external_id=str(it.get("id")),
            url=it.get("url") or "",
            title=(it.get("title") or "").strip(),
            company=(it.get("company_name") or "").strip(),
            location_text=it.get("candidate_required_location") or "",
            employment_type=normalize_employment_type(it.get("job_type")),
            salary=it.get("salary") or "",
            tags=it.get("tags") or [],
            description=html_to_text(html),
            post_emails=extract_emails(html),
            links=links_in_html(html),
            extra={"category": it.get("category"), "attribution": "via Remotive"},
            posted_at=parse_dt(it.get("publication_date")),
        ))
    return jobs

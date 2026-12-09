"""Arbeitnow free job-board API. Terms: free public API, 'please do not abuse', link back appreciated;
commercial use needs a paid agreement (this is personal use). Mostly German on-site jobs: we keep items with
remote=true, plus on-site ones in the user's onsite_places (when they accept on-site/hybrid work), reading a limited
number of pages (300 jobs/page, newest first)."""
from __future__ import annotations

from .. import config

from .base import links_in_html, Job, extract_emails, html_to_text, normalize_employment_type, parse_dt


def _onsite_match(loc: str) -> bool:
    """Non-remote posts are kept only for users who accept on-site/hybrid work in that place (profile)."""
    prof = config.profile()
    if not {"onsite", "hybrid"} & {str(m).lower() for m in prof.get("work_modes") or []}:
        return False
    low = loc.lower()
    return any(str(p).lower() in low for p in prof.get("onsite_places") or [] if str(p).strip())


def fetch(http, cfg, ctx) -> list[Job]:
    jobs = []
    url = cfg["url"]
    for page in range(1, int(cfg.get("max_pages", 3)) + 1):
        data = http.get(url, params={"page": page}).json()
        items = data.get("data", [])
        for it in items:
            loc = (it.get("location") or "").strip()
            if not it.get("remote") and not _onsite_match(loc):
                continue
            html = it.get("description") or ""
            jobs.append(Job(
                source="arbeitnow",
                external_id=it.get("slug"),
                url=it.get("url") or "",
                title=(it.get("title") or "").strip(),
                company=(it.get("company_name") or "").strip(),
                location_text=(f"{loc} (remote)" if loc else "Remote") if it.get("remote") else f"{loc} (on-site)",
                employment_type=normalize_employment_type(it.get("job_types")),
                tags=list(it.get("tags") or []),
                description=html_to_text(html),
                post_emails=extract_emails(html),
                links=links_in_html(html),
                extra={"job_types": it.get("job_types"), "location": loc},
                posted_at=parse_dt(it.get("created_at")),
            ))
        if not items or not (data.get("links") or {}).get("next"):
            break
        # items are newest first: stop once a whole page is older than the cutoff
        oldest = parse_dt(items[-1].get("created_at"))
        if oldest and oldest < ctx.cutoff:
            break
    return jobs

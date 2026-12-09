"""We Work Remotely public RSS feeds. Terms (weworkremotely.com/remote-job-rss-feed): anyone can use the
feed; attribute the links back to We Work Remotely. robots.txt allows everything except account pages."""
from __future__ import annotations

import re

import feedparser

from .base import links_in_html, Job, domain_from_url, extract_emails, html_to_text, normalize_employment_type, parse_dt


def _company_url(html: str) -> str | None:
    m = re.search(r"URL:\s*</strong>\s*<a[^>]+href=\"([^\"]+)\"", html, re.I) or \
        re.search(r"URL:\s*</strong>\s*(https?://\S+?)[<\s]", html, re.I)
    return m.group(1) if m else None


def fetch(http, cfg, ctx) -> list[Job]:
    jobs = []
    seen: set[str] = set()
    for feed_url in cfg["feeds"]:
        resp = http.get(feed_url)
        feed = feedparser.parse(resp.text)
        for e in feed.entries:
            link = e.get("link") or e.get("id") or ""
            if not link or link in seen:
                continue
            seen.add(link)
            raw_title = (e.get("title") or "").strip()
            company, _, title = raw_title.partition(": ")
            if not title:
                company, title = "", raw_title
            html = e.get("summary") or e.get("description") or ""
            region = (e.get("region") or "").strip()
            country = (e.get("country") or "").strip()
            loc = region + (f" ({country})" if country else "")
            jobs.append(Job(
                source="wwr",
                external_id=link,
                url=link,
                title=title.strip(),
                company=company.strip(),
                company_domain=domain_from_url(_company_url(html)),
                location_text=loc,
                employment_type=normalize_employment_type(e.get("type")),
                tags=[t.get("term") for t in e.get("tags", []) if t.get("term")] +
                     [s.strip() for s in (e.get("skills") or "").split(",") if s.strip()],
                description=html_to_text(html),
                post_emails=extract_emails(html),
                links=links_in_html(html),
                extra={"region": region, "country": country, "state": e.get("state") or ""},
                posted_at=parse_dt(e.get("published")),
            ))
    return jobs

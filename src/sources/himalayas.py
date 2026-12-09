"""Himalayas public search API (no key). Terms: show a visible link to the job on Himalayas, use the
applicationLink unchanged, don't pass jobs on to other boards/aggregators.

robots.txt disallows '/jobs*&page=' so we NEVER paginate the search with &page=. Instead we run several
keyword queries (page 1 only, max 20 results each) filtered to jobs open to applicants in the user's country (profile home.country_code)
(country filter includes worldwide roles), sorted by most recent."""
from __future__ import annotations

from .. import config

from .base import (links_in_html, Job, as_float, domain_from_url, extract_emails, html_to_text, norm_period,
                   normalize_employment_type, parse_dt, salary_text)


def _fmt_offset(h: float) -> str:
    sign = "+" if h >= 0 else "-"
    h = abs(h)
    return f"UTC{sign}{int(h)}" + (f":{int(round((h % 1) * 60)):02d}" if h % 1 else "")


def location_text(countries: list[str], tzs: list[float]) -> str:
    if not countries:
        where = "Anywhere"
    elif len(countries) > 25:
        home = (config.home().get("country") or "").strip()
        where = f"{len(countries)} countries incl. " + (home if home and home in countries else ", ".join(countries[:3]))
    else:
        where = ", ".join(countries)
    if not tzs or len(set(tzs)) >= 24:
        tz = "any timezone"
    else:
        tz = f"{_fmt_offset(min(tzs))} to {_fmt_offset(max(tzs))}"
    return f"{where} ({tz})"


def default_queries(profile: dict, n: int = 18) -> list[str]:
    """Search words when sources.yaml gives none: the user's target role titles, round-robin over the groups."""
    groups = [list(v) for v in (profile.get("target_roles") or {}).values()]
    out: list[str] = []
    while groups and len(out) < n:
        for g in groups:
            if g and len(out) < n:
                q = str(g.pop(0))
                if q.lower() not in (x.lower() for x in out):
                    out.append(q)
        groups = [g for g in groups if g]
    return out


def fetch(http, cfg, ctx) -> list[Job]:
    seen: set[str] = set()
    jobs = []
    for q in cfg.get("queries") or default_queries(config.profile()):
        country = cfg.get("country") or config.home().get("country_code") or ""
        params = {"q": q, "sort": "recent", **({"country": country} if country else {})}
        data = http.get(cfg["url"], params=params).json()
        for it in data.get("jobs", []):
            guid = it.get("guid") or ""
            if not guid or guid in seen:
                continue
            seen.add(guid)
            html = it.get("description") or ""
            countries = it.get("locationRestrictions") or []
            tzs = it.get("timezoneRestrictions") or []
            lo, hi = as_float(it.get("minSalary")), as_float(it.get("maxSalary"))
            period = norm_period(it.get("salaryPeriod") or "annual")
            cur = it.get("currency") if (lo or hi) else None
            jobs.append(Job(
                source="himalayas",
                external_id=guid,
                url=guid,
                title=(it.get("title") or "").strip(),
                company=(it.get("companyName") or "").strip(),
                company_domain=domain_from_url(it.get("applicationLink")),
                location_text=location_text(countries, tzs),
                employment_type=normalize_employment_type(it.get("employmentType")),
                salary=salary_text(lo, hi, cur, period if (lo or hi) else None),
                salary_min=lo, salary_max=hi, salary_currency=cur, salary_period=period if (lo or hi) else None,
                tags=(it.get("categories") or []) + [f"seniority:{s}" for s in (it.get("seniority") or [])],
                description=html_to_text(html),
                post_emails=extract_emails(html),
                links=links_in_html(html),
                apply_url=it.get("applicationLink"),
                extra={"location_restrictions": countries, "timezone_restrictions": tzs,
                       "seniority": it.get("seniority") or [], "company_slug": it.get("companySlug"),
                       "query": q, "expiry": it.get("expiryDate"),
                       # we query with the user's country code, so Himalayas itself says the job is open to them
                       "open_to_home": (not countries) or (config.home().get("country") in countries)},
                posted_at=parse_dt(it.get("pubDate")),
            ))
    return jobs

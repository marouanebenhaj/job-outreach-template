"""Phase 4: company enrichment that needs the network.

Homepage check (user rule, 2026-11-28): remoteintech profiles not updated for >= enrich.stale_profile_years (3)
must have a homepage that loads (HTTP 2xx after redirects) before the company is treated as a cold target.
If it doesn't load (DNS error, TLS error, timeout, 4xx/5xx after redirects; a redirect to a new domain that loads is
fine), the company is marked active=0 with a reason and its outreach_type becomes 'none'.
If robots.txt disallows '/', nothing is concluded (company stays active, re-checked later).

Missing company domains of job companies are found in `companies` (discover_job_domain): only from links in
the post, apply links to the company's own site, or the domain of an email published in the post; ATS/job
boards are never taken as company domains. Himalayas company pages answer bots with a Cloudflare JavaScript
challenge (HTTP 403), so they are NOT used: we don't bypass challenges.
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from . import config
from .companies import init_schema, profile_age_years
from .sources.base import registrable_host

log = logging.getLogger(__name__)
UNCHECKABLE = "homepage not checkable (robots.txt)"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def check_homepage(http, domain: str) -> tuple[bool | None, str]:
    """True = loads, False = dead (reason), None = can't tell (robots)."""
    from .http_client import RobotsDisallowed

    try:
        r = http.get(f"https://{domain}/", ttl_hours=24 * 7)
    except RobotsDisallowed:
        return None, "robots.txt disallows the homepage"
    except Exception as e:
        return False, f"homepage did not load ({type(e).__name__})"
    if not r.ok:
        return False, f"homepage returned HTTP {r.status}"
    final = registrable_host(r.url)
    return True, "ok" if final == domain or final.endswith("." + domain) else f"ok (redirects to {final})"


def enrich(conn: sqlite3.Connection, http=None, max_checks: int | None = None) -> dict[str, Any]:
    from .sources import make_session

    init_schema(conn)
    est = config.settings().get("enrich", {})
    stale = float(est.get("stale_profile_years", 3))
    recheck = timedelta(days=int(est.get("homepage_recheck_days", 30)))
    min_cold = int(config.settings().get("companies", {}).get("cold_min_score", 55))
    limit = int(est.get("max_homepage_checks_per_run", 150) if max_checks is None else max_checks)
    now = datetime.now(timezone.utc)
    out = {"checked": 0, "ok": 0, "inactive": 0, "robots": 0, "due_left": 0}

    due = []
    for c in conn.execute("""SELECT * FROM companies WHERE domain IS NOT NULL AND origins LIKE '%remoteintech%'
                             AND origins NOT LIKE '%"job"%' ORDER BY score DESC""").fetchall():
        c = dict(c)
        age = profile_age_years(c)
        if age is None or age < stale or (c.get("score") or 0) < min_cold:
            continue
        last = c.get("homepage_checked_at")
        if last and now - datetime.fromisoformat(last.replace("Z", "+00:00")) < recheck:
            continue
        due.append(c)
    for c in due[:limit]:
        http = http or make_session()
        alive, reason = check_homepage(http, c["domain"])
        out["checked"] += 1
        if alive is None:
            out["robots"] += 1
            conn.execute("UPDATE companies SET inactive_reason = ?, outreach_type = 'none', homepage_checked_at = ? "
                         "WHERE id = ?", (UNCHECKABLE, _now(), c["id"]))
        elif alive:
            out["ok"] += 1
            otype = "cold" if (c.get("score") or 0) >= min_cold else "none"
            conn.execute("UPDATE companies SET active = 1, inactive_reason = ?, homepage_checked_at = ?, "
                         "outreach_type = ? WHERE id = ?", (None if reason == "ok" else reason, _now(), otype, c["id"]))
        else:
            out["inactive"] += 1
            conn.execute("UPDATE companies SET active = 0, inactive_reason = ?, outreach_type = 'none', "
                         "homepage_checked_at = ? WHERE id = ?", (reason, _now(), c["id"]))
        conn.commit()
    out["due_left"] = max(0, len(due) - limit)
    return out

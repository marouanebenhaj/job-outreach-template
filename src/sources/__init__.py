"""Fetch orchestration: run each enabled source, keep relevant jobs (profile roles) from the last N days, de-duplicate
(by url, then by normalized company+title) and store them in the jobs table."""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from .. import config
from ..db import tables_referencing_jobs
from ..http_client import PoliteSession, RobotsDisallowed
from . import arbeitnow, himalayas, hn, jobicy, remoteok, remotive, workingnomads, wwr
from .base import Job, build_exclude_rx, build_role_terms, is_relevant_job, link_domains, norm_company, norm_title

log = logging.getLogger(__name__)

MODULES = {
    "remotive": remotive,
    "remoteok": remoteok,
    "himalayas": himalayas,
    "jobicy": jobicy,
    "arbeitnow": arbeitnow,
    "wwr": wwr,
    "workingnomads": workingnomads,
    "hn": hn,
}


@dataclass
class FetchContext:
    cutoff: datetime
    role_terms: list[str]
    now: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


def iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def make_session(use_cache: bool = True) -> PoliteSession:
    f = config.settings()["fetch"]
    return PoliteSession(
        user_agent=f["user_agent"],
        delay_range=tuple(f.get("request_delay_seconds", [1, 3])),
        cache_dir=config.DATA_DIR / "http_cache",
        cache_ttl_hours=f.get("cache_ttl_hours", 12),
        respect_robots=True,
        use_cache=use_cache,
    )


def is_relevant(job: Job, cfg: dict[str, Any], role_terms: list[str]) -> bool:
    if cfg.get("prefiltered"):
        return True
    cats = cfg.get("prefilter_categories") or []
    if cats and job.extra.get("category") in cats:
        return True
    prof = config.profile()
    return is_relevant_job(job.title, role_terms, build_exclude_rx(prof),
                           match_uppercase_it=bool(prof.get("match_uppercase_it")))


def save_jobs(conn: sqlite3.Connection, jobs: list[Job], now: datetime, max_desc: int,
              drop_reason: str | None = None) -> tuple[int, int]:
    """Insert new jobs / update known ones. With drop_reason, jobs are stored already 'dropped' and without a
    description (fetch-time rejects such as non-software titles), so drops stay auditable but cheap."""
    inserted = dupes = 0
    now_s = iso(now)
    for j in jobs:
        cn, tn = norm_company(j.company), norm_title(j.title)
        if j.links or j.description:
            j.extra = {**j.extra, "link_domains": link_domains(j.links, j.description)}
        if not cn or not tn or not j.url:
            continue
        row = conn.execute("SELECT id, seen_in_sources FROM jobs WHERE url = ?", (j.url,)).fetchone() or \
            conn.execute("SELECT id, seen_in_sources FROM jobs WHERE company_norm = ? AND title_norm = ?", (cn, tn)).fetchone()
        if row:
            seen = set(json.loads(row["seen_in_sources"] or "[]")) | {j.source}
            conn.execute(
                """UPDATE jobs SET last_seen_at = ?, seen_in_sources = ?,
                       company_domain = COALESCE(company_domain, ?),
                       salary_min = COALESCE(salary_min, ?), salary_max = COALESCE(salary_max, ?),
                       salary_currency = COALESCE(salary_currency, ?), salary_period = COALESCE(salary_period, ?),
                       salary = CASE WHEN COALESCE(salary,'') = '' THEN ? ELSE salary END,
                       post_emails = CASE WHEN COALESCE(post_emails,'[]') = '[]' THEN ? ELSE post_emails END,
                       apply_url = COALESCE(apply_url, ?),
                       extra = CASE WHEN ? IS NOT NULL AND json_extract(COALESCE(extra,'{}'), '$.link_domains') IS NULL
                                    THEN json_set(COALESCE(extra,'{}'), '$.link_domains', json(?)) ELSE extra END
                   WHERE id = ?""",
                (now_s, json.dumps(sorted(seen)), j.company_domain, j.salary_min, j.salary_max, j.salary_currency,
                 j.salary_period, j.salary, json.dumps(j.post_emails), j.apply_url,
                 json.dumps(j.extra.get("link_domains")) if j.extra.get("link_domains") is not None else None,
                 json.dumps(j.extra.get("link_domains")), row["id"]),
            )
            dupes += 1
            continue
        conn.execute(
            """INSERT INTO jobs (source, external_id, url, title, company, company_norm, title_norm, company_domain,
                   location_text, employment_type, salary, salary_min, salary_max, salary_currency, salary_period,
                   tags, description, post_emails, apply_url, extra, posted_at, fetched_at, last_seen_at,
                   seen_in_sources, status, drop_reason, filtered_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (j.source, j.external_id, j.url, j.title, j.company, cn, tn, j.company_domain, j.location_text,
             j.employment_type, j.salary, j.salary_min, j.salary_max, j.salary_currency, j.salary_period,
             json.dumps(j.tags, ensure_ascii=False), None if drop_reason else (j.description or "")[:max_desc],
             json.dumps(j.post_emails), j.apply_url, json.dumps(j.extra, ensure_ascii=False, default=str),
             iso(j.posted_at), now_s, now_s, json.dumps([j.source]),
             "dropped" if drop_reason else None, drop_reason, now_s if drop_reason else None),
        )
        inserted += 1
    conn.commit()
    return inserted, dupes


def prune_old(conn: sqlite3.Connection, cutoff: datetime) -> int:
    """Delete jobs posted before the cutoff, except jobs referenced by contacts/outreach history."""
    where = "posted_at IS NOT NULL AND posted_at < ?"
    for t in tables_referencing_jobs(conn):
        where += f" AND id NOT IN (SELECT job_id FROM {t} WHERE job_id IS NOT NULL)"
    n = conn.execute(f"DELETE FROM jobs WHERE {where}", (iso(cutoff),)).rowcount
    conn.commit()
    return n


def fetch_all(conn: sqlite3.Connection, only: list[str] | None = None, use_cache: bool = True) -> dict[str, Any]:
    st = config.settings()["fetch"]
    srcs = config.sources()
    now = datetime.now(timezone.utc)
    ctx = FetchContext(cutoff=now - timedelta(days=int(st["max_job_age_days"])),
                       role_terms=build_role_terms(config.profile()), now=now)
    http = make_session(use_cache)
    results = []
    started = time.monotonic()
    for name, module in MODULES.items():
        if only and name not in only:
            continue
        cfg = srcs.get(name) or {}
        res = {"source": name, "status": "ok", "fetched": 0, "kept": 0, "inserted": 0, "duplicates": 0,
               "requests": 0, "duration_s": 0.0, "message": ""}
        if not source_enabled(cfg, st):
            res.update(status="disabled", message=cfg.get("disabled_reason", "") or
                       f"disabled in settings ({cfg.get('enabled_setting', 'enabled')})")
            results.append(res)
            _record(conn, now, res)
            continue
        limited = rate_limit_reason(conn, name, cfg, now)
        if limited:
            res.update(status="skipped", message=limited)
            results.append(res)
            _record(conn, now, res)
            continue
        if cfg.get("robots_exception_prefix"):
            http.robots_exceptions[cfg["robots_exception_prefix"]] = f"{name}: documented public API (user-approved)"
        t0, r0 = time.monotonic(), http.network_requests
        try:
            raw = module.fetch(http, cfg, ctx)
            res["fetched"] = len(raw)
            recent = [j for j in raw if j.title and j.company and j.url
                      and (j.posted_at is None or j.posted_at >= ctx.cutoff)]
            kept = [j for j in recent if is_relevant(j, cfg, ctx.role_terms)]
            rejected = [j for j in recent if not is_relevant(j, cfg, ctx.role_terms)]
            res["kept"] = len(kept)
            max_desc = int(st.get("description_max_chars", 6000))
            res["inserted"], res["duplicates"] = save_jobs(conn, kept, now, max_desc)
            save_jobs(conn, rejected, now, max_desc, drop_reason="not a target role")
        except RobotsDisallowed as e:
            res.update(status="skipped", message=f"robots.txt disallows {e}")
        except Exception as e:  # one broken source must not stop the run
            log.exception("source %s failed", name)
            res.update(status="error", message=f"{type(e).__name__}: {str(e)[:200]}")
        res["requests"] = http.network_requests - r0
        res["duration_s"] = round(time.monotonic() - t0, 1)
        results.append(res)
        _record(conn, now, res)
    pruned = prune_old(conn, now - timedelta(days=int(st.get("prune_after_days", 60))))
    total = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    return {"results": results, "pruned": pruned, "total_jobs": total,
            "duration_s": round(time.monotonic() - started, 1), "cache_hits": http.cache_hits,
            "cutoff": iso(ctx.cutoff)}


def source_enabled(cfg: dict[str, Any], fetch_settings: dict[str, Any]) -> bool:
    """A source is on if `enabled: true`, or if it names a settings.yaml switch (enabled_setting) that is true."""
    if cfg.get("tech_only"):
        from ..software_check import is_tech_field
        if not is_tech_field(config.profile()):
            return False
    if "enabled_setting" in cfg:
        return bool(fetch_settings.get(cfg["enabled_setting"], False))
    return bool(cfg.get("enabled", False))


def rate_limit_reason(conn: sqlite3.Connection, name: str, cfg: dict[str, Any], now: datetime) -> str | None:
    """Per-source request budgets (e.g. Remotive: max 4 requests/day, once per ~20 h). History comes from
    source_runs, which lives in jobs.db and therefore survives between workflow runs."""
    min_h = cfg.get("min_hours_between_runs")
    if min_h:
        last = conn.execute(
            "SELECT MAX(run_at) FROM source_runs WHERE source = ? AND status = 'ok' AND requests > 0", (name,)
        ).fetchone()[0]
        if last and now - datetime.fromisoformat(last.replace("Z", "+00:00")) < timedelta(hours=float(min_h)):
            return f"fetched at {last}; next fetch allowed after {min_h} h"
    max_day = cfg.get("max_requests_per_day")
    if max_day:
        used = conn.execute(
            "SELECT COALESCE(SUM(requests), 0) FROM source_runs WHERE source = ? AND run_at >= ?",
            (name, now.strftime("%Y-%m-%dT00:00:00Z")),
        ).fetchone()[0]
        if used >= int(max_day):
            return f"daily request budget used ({used}/{max_day})"
    return None


def _record(conn: sqlite3.Connection, now: datetime, r: dict[str, Any]) -> None:
    conn.execute(
        """INSERT INTO source_runs (run_at, source, status, fetched, kept, inserted, duplicates, requests,
               duration_s, message) VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (iso(now), r["source"], r["status"], r["fetched"], r["kept"], r["inserted"], r["duplicates"],
         r["requests"], r["duration_s"], r["message"]),
    )
    conn.commit()

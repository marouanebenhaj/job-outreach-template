"""Phase 5: decide which contacts may be emailed.

Every run re-evaluates all contacts that were not emailed yet (rules and company data change), in this order:
  1. do-not-contact   the address, or any DNC entry for the company's domain / the address's own domain
                      (a reply or opt-out stops all mail to that company; free-mail domains are never blocked whole)
  2. role address     noreply/support/sales/... and placeholders (contacts.classify_address)
  3. company target   the company must still be a target: outreach job/cold, active, not removed by the software check
  4. general address  info@/hello@/contact@...: known size <= 200 OK; known > 200 never; unknown size only when
                      found on a careers/jobs page or in a job ad (contacts.generic_rule)
  5. MX               the address's domain must publish an MX record (no A-record fallback, null MX = no mail).
                      A found MX is reused for verify.mx_recheck_days; failures are looked up again every run.
                      A DNS error/timeout is NOT a rejection: the contact stays 'new' and is retried next run.
  6. one sequence per company domain: of the contacts that passed, ONE per company is 'verified' (best priority:
     hiring > named person > general at a small company > general with unknown size; then job post > manual >
     website > remoteintech). The rest are 'standby' (valid backups, used if the chosen one bounces or is
     removed). A company that already has an emailed contact keeps every other contact on standby.

Statuses: verified (ready to email) / standby / rejected / new (DNS to retry) / contacted (Phase 7, never touched).
No mailbox probing (no SMTP RCPT checks): MX only, per the user's decision of 2026-11-28.
"""
from __future__ import annotations

import csv
import json
import logging
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from . import config
from .contacts import (FREE_MAIL, SOURCE_RANK, classify_address, contact_priority, generic_context, generic_rule,
                       init_schema, size_class)

log = logging.getLogger(__name__)

MxResult = tuple[bool | None, list[str], str | None]   # (ok, hosts, reason); ok None = DNS error, retry


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_mx_lookup(timeout: float = 5.0, fallback_nameservers: list[str] | None = None) -> Callable[[str], MxResult]:
    """System resolver first; on a DNS error (timeout, no nameserver answered) the lookup is repeated once through
    `fallback_nameservers` (public resolvers). Found 2026-11-30: this PC's first system nameservers don't answer,
    so lookups waited 2 s each and some timed out (circleci.com) while 1.1.1.1 answered in 0.04 s."""
    primary = _resolver(None, timeout)
    fallback = _resolver(fallback_nameservers, timeout) if fallback_nameservers else None

    def lookup(domain: str) -> MxResult:
        res = _mx(primary, domain)
        if res[0] is None and fallback is not None:
            res = _mx(fallback, domain)
        return res

    return lookup


def _resolver(nameservers: list[str] | None, timeout: float):
    import dns.resolver

    r = dns.resolver.Resolver()
    if nameservers:
        r.nameservers = list(nameservers)
    r.lifetime = timeout
    return r


def _mx(resolver, domain: str) -> MxResult:
    import dns.exception
    import dns.resolver

    try:
        ans = resolver.resolve(domain, "MX")
    except dns.resolver.NXDOMAIN:
        return False, [], "domain does not exist"
    except dns.resolver.NoAnswer:
        return False, [], "no MX record (domain receives no mail)"
    except dns.exception.DNSException as e:  # timeout, no nameserver answered, ...: not a verdict, retry
        return None, [], f"DNS error ({type(e).__name__}), retry next run"
    recs = sorted(ans, key=lambda r: r.preference)
    hosts = [str(r.exchange).rstrip(".") for r in recs]
    if not [h for h in hosts if h]:
        return False, [], "null MX (domain accepts no mail)"
    return True, [h for h in hosts if h], None


def dnc_reason(conn: sqlite3.Connection, email: str, company_domain: str | None) -> str | None:
    row = conn.execute("SELECT reason FROM do_not_contact WHERE email = ?", (email,)).fetchone()
    if row:
        return f"do-not-contact ({row['reason'] or 'listed'})"
    domains = {d for d in (email.split("@", 1)[1], company_domain) if d and d not in FREE_MAIL}
    for d in domains:
        row = conn.execute("SELECT reason FROM do_not_contact WHERE domain = ?", (d,)).fetchone()
        if row:
            return f"do-not-contact: company {d} ({row['reason'] or 'listed'})"
    return None


def company_reason(c: dict[str, Any]) -> str | None:
    """Why the contact's company is no longer a target, or None."""
    if c.get("excluded_reason"):  # set by `companies` (software check) or company_overrides.csv
        return f"company removed: {c['excluded_reason']}"
    if c.get("active") == 0:
        return f"company inactive: {c.get('inactive_reason') or 'homepage dead'}"
    if c.get("outreach_type") not in ("job", "cold"):
        return "company not a target (no kept job, cold score too low or not checked)"
    return None


def reason_category(reason: str) -> str:
    """Short bucket for the summary table."""
    r = reason.lower()
    for key, label in (("do-not-contact", "do-not-contact"), ("role address", "role/noreply address"),
                       ("placeholder", "placeholder address"), ("not an application mailbox", "role/noreply address"),
                       ("company_overrides", "company excluded (overrides file)"),
                       ("company removed", "company removed (not software)"), ("company inactive", "company inactive"),
                       ("not a target", "company not a target"), ("general address at a company of", "general address, company > 200"),
                       ("size unknown", "general address, size unknown, not careers page"),
                       ("does not exist", "domain does not exist"), ("no mx", "no MX record"), ("null mx", "null MX"),
                       ("dns error", "DNS error (retry)"), ("invalid", "invalid address")):
        if key in r:
            return label
    return reason


def verify_contacts(conn: sqlite3.Connection, mx_lookup: Callable[[str], MxResult] | None = None) -> dict[str, Any]:
    init_schema(conn)
    from .companies import apply_overrides

    apply_overrides(conn)  # company_overrides.csv sizes/exclusions, even if `companies` did not run
    st = config.settings()
    vst = st.get("verify", {})
    small_max = int(st.get("companies", {}).get("small_company_max_size", 200))
    recheck = timedelta(days=int(vst.get("mx_recheck_days", 14)))
    mx_lookup = mx_lookup or make_mx_lookup(float(vst.get("dns_timeout_seconds", 5)),
                                            vst.get("fallback_nameservers", ["1.1.1.1", "8.8.8.8"]))
    now = datetime.now(timezone.utc)
    stamp = _now()
    cache: dict[str, MxResult] = {}
    lookups = 0

    rows = conn.execute(
        """SELECT k.*, c.name AS company_name, c.domain AS company_domain, c.team_size, c.size_is_min, c.origins,
                  c.outreach_type, c.active, c.inactive_reason, c.excluded_reason, c.score AS company_score,
                  c.best_job_score
           FROM contacts k JOIN companies c ON c.id = k.company_id
           WHERE COALESCE(k.status, 'new') != 'contacted'""").fetchall()
    active_companies = {r[0] for r in conn.execute("SELECT DISTINCT company_id FROM contacts WHERE status = 'contacted'")}

    passed: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    for r in rows:
        k = dict(r)
        email = k["email"]
        kind, blocked = classify_address(email)
        cls = size_class(k["team_size"], small_max, k["size_is_min"] or 0)
        k["priority"] = contact_priority(kind, cls)
        k["email_kind"] = kind if kind != "blocked" else k.get("email_kind")
        status, reason = "rejected", None
        mx_ok, hosts, checked_at = k.get("mx_ok"), k.get("mx_hosts"), k.get("mx_checked_at")

        reason = dnc_reason(conn, email, k["company_domain"])
        if not reason and kind == "blocked":
            reason = blocked
        if not reason:
            reason = company_reason(k)
        if not reason and kind == "generic":
            ok, why = generic_rule(cls, generic_context(k["source"], k["source_url"]), k["team_size"])
            reason = None if ok else why
        if not reason:
            dom = email.split("@", 1)[1]
            # only a positive MX result is reused; failures are looked up again (cheap, and domains get fixed)
            fresh = (mx_ok == 1 and checked_at
                     and now - datetime.fromisoformat(checked_at.replace("Z", "+00:00")) < recheck)
            if fresh:
                res: MxResult = (True, json.loads(hosts or "[]"), None)
            else:
                if dom not in cache:
                    cache[dom] = mx_lookup(dom)
                    lookups += 1
                res = cache[dom]
                mx_ok = None if res[0] is None else int(res[0])
                hosts = json.dumps(res[1]) if res[0] else None
                checked_at = stamp if res[0] is not None else checked_at
            if res[0] is None:
                status, reason = "new", res[2]
            elif not res[0]:
                reason = res[2]
            else:
                status = "pass"
        k.update(status=status, reject_reason=reason, mx_ok=mx_ok, mx_hosts=hosts, mx_checked_at=checked_at)
        (passed if status == "pass" else results).append(k)

    # one active sequence per company domain
    by_company: dict[int, list[dict[str, Any]]] = {}
    for k in passed:
        by_company.setdefault(k["company_id"], []).append(k)
    used_domains: set[str] = set()
    for cid, group in sorted(by_company.items(), key=lambda kv: -max(x["best_job_score"] or x["company_score"] or 0
                                                                     for x in kv[1])):
        group.sort(key=lambda x: (x["priority"], SOURCE_RANK.get(str(x["source"]).split(":")[0], 9),
                                  0 if x["confidence"] == "high" else 1, x["id"]))
        for i, k in enumerate(group):
            dom = k["company_domain"] or k["email"].split("@", 1)[1]
            edom = k["email"].split("@", 1)[1]
            if cid in active_companies:
                k.update(status="standby", reject_reason="an email sequence is already active for this company")
            elif i > 0:
                k.update(status="standby", reject_reason=f"another contact chosen for {dom} (one sequence per domain)")
            elif edom not in FREE_MAIL and edom in used_domains:
                k.update(status="standby", reject_reason=f"{edom} already has a chosen contact (one sequence per domain)")
            else:
                k.update(status="verified", reject_reason=None)
                if edom not in FREE_MAIL:
                    used_domains.add(edom)
            results.append(k)

    for k in results:
        conn.execute("""UPDATE contacts SET status = ?, reject_reason = ?, mx_ok = ?, mx_hosts = ?, mx_checked_at = ?,
                        priority = ?, email_kind = ?, verified_at = ? WHERE id = ?""",
                     (k["status"], k["reject_reason"], k["mx_ok"], k["mx_hosts"], k["mx_checked_at"], k["priority"],
                      k["email_kind"], stamp, k["id"]))
    conn.commit()

    out: dict[str, Any] = {
        "evaluated": len(results), "dns_lookups": lookups,
        "status": dict(Counter(k["status"] for k in results)),
        "rejected_by_reason": dict(Counter(reason_category(k["reject_reason"]) for k in results
                                           if k["status"] == "rejected").most_common()),
        "retry": dict(Counter(reason_category(k["reject_reason"]) for k in results if k["status"] == "new")),
        "verified_by_priority": dict(sorted(Counter(k["priority"] for k in results if k["status"] == "verified").items())),
        "verified_by_type": dict(Counter(k["outreach_type"] for k in results if k["status"] == "verified")),
        "passed_checks": sum(1 for k in results if k["status"] in ("verified", "standby")),
    }
    export_results(results)
    return out


def export_results(results: list[dict[str, Any]]) -> None:
    """exports/verify_results.csv: every contact with its verify outcome, for review."""
    path = config.EXPORTS_DIR / "verify_results.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    order = {"verified": 0, "standby": 1, "new": 2, "rejected": 3}
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["status", "email", "company", "company_domain", "outreach_type", "kind", "priority", "source",
                    "team_size", "reason", "mx_hosts", "source_url"])
        for k in sorted(results, key=lambda x: (order.get(x["status"], 9), x["priority"] or 9, x["company_name"].lower())):
            w.writerow([k["status"], k["email"], k["company_name"], k["company_domain"], k["outreach_type"],
                        k["email_kind"], k["priority"], k["source"],
                        f"{k['team_size']}{'+' if k['size_is_min'] else ''}" if k["team_size"] else "",
                        k["reject_reason"] or "", ", ".join(json.loads(k["mx_hosts"] or "[]"))[:120], k["source_url"] or ""])

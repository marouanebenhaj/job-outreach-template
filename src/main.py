"""CLI entry point: python -m src.main <command> [options]"""
from __future__ import annotations

import argparse
import logging
import sys

from . import config, db

PLANNED: dict[str, int] = {}
SENDING_COMMANDS = {"send", "followup", "report", "run-all"}


def cmd_fetch(args: argparse.Namespace) -> int:
    from .sources import fetch_all

    conn = db.connect()
    out = fetch_all(conn, only=args.source or None, use_cache=not args.no_cache)
    conn.execute("VACUUM")
    print(f"\n{'source':<14}{'status':<10}{'fetched':>8}{'kept':>6}{'new':>6}{'dupes':>7}{'reqs':>6}{'secs':>7}  note")
    for r in out["results"]:
        print(f"{r['source']:<14}{r['status']:<10}{r['fetched']:>8}{r['kept']:>6}{r['inserted']:>6}"
              f"{r['duplicates']:>7}{r['requests']:>6}{r['duration_s']:>7}  {r['message'][:70]}")
    print(f"\njobs in DB (posted after {out['cutoff']}): {out['total_jobs']} | pruned old: {out['pruned']} | "
          f"cache hits: {out['cache_hits']} | total time: {out['duration_s']}s")
    return 1 if all(r["status"] == "error" for r in out["results"] if r["status"] != "disabled") else 0


def cmd_filter(args: argparse.Namespace) -> int:
    from .filter import run_filter

    conn = db.connect()
    out = run_filter(conn, refilter_all=args.all)
    conn.execute("VACUUM")
    print(f"processed {out['processed']} job(s)")
    print("status:", ", ".join(f"{k}={v}" for k, v in sorted(out["status"].items())))
    print("scopes:", ", ".join(f"{k}={v}" for k, v in sorted(out["scopes"].items(), key=lambda x: -x[1])))
    print(f"exports/country_restricted.csv: {out['review_exported']} job(s) for manual review")
    if args.dropped_sample:
        from .filter import export_dropped_sample

        n = export_dropped_sample(conn, args.dropped_sample)
        print(f"exports/dropped_sample.csv: {n} random dropped job(s)")
    top = conn.execute("SELECT score, title, company, remote_scope FROM jobs WHERE status='kept' "
                       "ORDER BY score DESC LIMIT 10").fetchall()
    print("\ntop kept jobs:")
    for r in top:
        print(f"  {r['score']:>3}  {r['title'][:55]:<55}  {r['company'][:25]:<25}  {r['remote_scope']}")
    return 0


def cmd_companies(args: argparse.Namespace) -> int:
    from .companies import build_companies

    conn = db.connect()
    out = build_companies(conn, force_refresh=args.refresh)
    conn.execute("VACUUM")
    for name in ("remoteintech", "yc"):
        r = out.get(name, {})
        print(f"{name:<13} {r.get('status', ''):<9} fetched={r.get('fetched', 0):<5} kept={r.get('kept', 0):<5} "
              f"new={r.get('inserted', 0):<5} {r.get('message', '')[:70]}")
    print(f"manual        rows={out['manual']['kept']}")
    print(f"job companies from {out['job']['kept']} kept job(s); domains found in posts: {out['job']['domains_found']}")
    print(f"company sizes found in job posts: {out['sizes_from_posts']}")
    print(f"companies: {out['total']} ({out['with_domain']} with domain) | outreach: "
          + ", ".join(f"{k}={v}" for k, v in sorted(out['outreach_type'].items())))
    ov = out["overrides"]
    print(f"company_overrides.csv: {ov['rows']} row(s), sizes set {ov['sized']}, excluded {ov['excluded']}")
    removed = out["removed_not_software"]
    print(f"\nremoved (not software / excluded by overrides): {len(removed)}  -> exports/removed_companies.csv")
    for r in sorted(removed, key=lambda x: x["name"].lower()):
        print(f"  {r['name'][:32]:<32} {r['reason']}")
    print("\ntop cold-outreach companies:")
    for r in conn.execute("SELECT score, name, domain, team_size, origins FROM companies WHERE outreach_type='cold' "
                          "ORDER BY score DESC LIMIT 12"):
        print(f"  {r['score']:>3}  {r['name'][:30]:<30} {str(r['domain'])[:28]:<28} size={str(r['team_size']):<6} {r['origins']}")
    return 0


def cmd_enrich(args: argparse.Namespace) -> int:
    from .enrich import enrich

    conn = db.connect()
    out = enrich(conn, max_checks=args.max_checks)
    print(f"homepage checks: {out['checked']} | ok {out['ok']} | inactive {out['inactive']} | "
          f"skipped (robots) {out['robots']} | still due {out['due_left']}")
    return 0


def cmd_contacts(args: argparse.Namespace) -> int:
    from .contacts import find_contacts, export_contact_targets

    conn = db.connect()
    out = find_contacts(conn, max_websites=args.max_websites)
    if args.targets and "targets_exported" not in out:
        out["targets_exported"] = export_contact_targets(conn)
    m = out["manual"]
    print(f"new contacts: job_post={out['job_post']} website={out['website']} remoteintech={out['remoteintech']} "
          f"manual={m['added']} (csv rows {m['rows']}, dup/dnc {m['duplicate_or_dnc']}, invalid {m['invalid']})")
    print(f"websites crawled: {out['websites_crawled']} ({out['pages']} pages) in {out['crawl_seconds'] / 60:.1f} min"
          + (" - stopped by contacts.max_crawl_minutes" if out["crawl_stopped_by_time"] else ""))
    for t in ("job", "cold"):
        print(f"{t} companies with a contact: {out['companies_with_contact'][t]} / {out['companies_total'][t]}")
    if "targets_exported" in out:
        print(f"exports/contact_targets.csv: {out['targets_exported']} companies")
    print("by source (all contacts):")
    for r in conn.execute("SELECT source, COUNT(*) n FROM contacts GROUP BY source ORDER BY n DESC"):
        print(f"  {r['source']:<14} {r['n']}")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    from .verify import verify_contacts

    conn = db.connect()
    out = verify_contacts(conn)
    s = out["status"]
    print(f"contacts evaluated: {out['evaluated']} (DNS lookups: {out['dns_lookups']})")
    print(f"passed all checks: {out['passed_checks']}  ->  verified (ready to email) {s.get('verified', 0)}, "
          f"standby {s.get('standby', 0)} (another contact chosen for the same company)")
    print(f"failed: {s.get('rejected', 0)}" + (f" | DNS errors, retry next run: {s.get('new', 0)}" if s.get("new") else ""))
    for reason, n in out["rejected_by_reason"].items():
        print(f"  {n:>4}  {reason}")
    labels = {1: "hiring address", 2: "named person", 3: "general, company <= 200", 4: "general, size unknown (careers page / job ad)"}
    print("ready to email, by contact type:")
    for p, n in out["verified_by_priority"].items():
        print(f"  {n:>4}  {labels.get(p, p)}")
    print("ready to email, by outreach type: " + ", ".join(f"{k}={v}" for k, v in out["verified_by_type"].items()))
    print("details: exports/verify_results.csv")
    return 0


def cmd_draft(args: argparse.Namespace) -> int:
    from .drafts import draft_all, write_samples

    conn = db.connect()
    if args.samples:
        out = write_samples(conn, args.samples)
        print(f"samples written to {out} (SAMPLES.md = all of them in one file); the drafts table is unchanged")
        return 0
    out = draft_all(conn, redo=args.redo)
    print(f"drafts created: {out['created']} (queued {out['queued']}, needs review {out['needs_review']}) | "
          f"superseded: {out['superseded']} | files: exports/drafts/{out['day']}/")
    print("queued (not yet sent), by type: " + (", ".join(f"{k}={v}" for k, v in out["by_stage"].items()) or "none"))
    for r in out["review"]:
        print(f"  REVIEW  {r['company'][:28]:<28} {r['email']:<34} {r['reason']}")
    return 0


def cmd_send(args: argparse.Namespace) -> int:
    from .sender import clear_halt, send_queued

    conn = db.connect()
    if args.clear_halt:
        before = clear_halt(conn)
        print(f"halt cleared (was: {before})" if before else "sending was not halted")
        return 0
    out = send_queued(conn, dry_run=args.dry_run, test_to=args.test_to, limit=args.limit,
                      ignore_window=args.any_time, draft_ids=args.draft_id)
    print(f"mode: {out['mode']} ({out['why']}) | cap this run: {out['cap']} | sent: {out['sent']} | "
          f"outside recipient's morning: {out['skipped_window']} | stopped by: {out['stopped_by']} | "
          f"{out.get('duration_s', 0)}s")
    for e in out["emails"]:
        print(f"  {e['status']:<8} {e['stage']:<13} {e['company'][:28]:<28} {e['to']:<34} {e['region']}")
    for s in out["skipped_checks"]:
        print(f"  SKIPPED  {s}")
    for e in out["errors"]:
        print(f"  ERROR    {e}")
    return 1 if out["errors"] and not out["sent"] else 0


def cmd_check_replies(args: argparse.Namespace) -> int:
    from .replies import check_replies

    conn = db.connect()
    out = check_replies(conn, days=args.days, dry_run=args.dry_run)
    if out["status"] != "ok":
        print(f"check-replies {out['status']}: {out['message']}")
        return 1 if out["status"] == "error" else 0
    print(f"inbox messages since {out['since']}: {out['scanned']} | "
          + ", ".join(f"{k}={v}" for k, v in sorted(out["kinds"].items()))
          + (" | DRY RUN: nothing changed" if args.dry_run else f" | newly processed: {out['new']}"))
    for m in out["matched"]:
        print(f"  {m['kind']:<11} {m['to']:<34} from {m['from'] or '?':<34} {m['subject'][:50]}")
        if m["snippet"]:
            print(f"              \"{m['snippet']}\"")
    return 0


def cmd_followup(args: argparse.Namespace) -> int:
    from .followups import schedule_followups

    conn = db.connect()
    out = schedule_followups(conn)
    print(f"follow-up drafts created: followup1={out['created']['followup1']} followup2={out['created']['followup2']} "
          f"| not due yet: {out['not_due']} | superseded (sequence stopped): {out['superseded']}")
    for why, n in out["stopped"].items():
        print(f"  stopped  {n:>3}  {why}")
    for r in out["needs_review"]:
        print(f"  REVIEW  {r['company'][:28]:<28} {r['email']:<34} {r['reason']}")
    print("queued follow-ups (sent by `send` after new emails): "
          + (", ".join(f"{k}={v}" for k, v in out["queued"].items()) or "none"))
    return 0


def cmd_forget(args: argparse.Namespace) -> int:
    from .forget import forget

    conn = db.connect()
    out = forget(conn, args.email, company=args.company)
    print(f"{out['email']} is on the do-not-contact list"
          + (f" (whole domain {out['domain_blocked']} blocked)" if out["domain_blocked"] else ""))
    print(f"erased: contacts {out['contacts']}, drafts {out['drafts']}, outreach rows cleared {out['outreach']}, "
          f"reply snippets {out['replies']}, manual_contacts.csv rows {out['manual_csv_rows']}, "
          f"files {len(out['files_deleted'])}")
    for f in out["files_deleted"]:
        print(f"  deleted {f}")
    if out["files_deleted"]:
        print("note: files already committed stay in git history; commit this deletion, and rewrite history "
              "(git filter-repo) only if the person asks for it.")
    return 0


def cmd_run_all(args: argparse.Namespace) -> int:
    from .pipeline import run_all

    return run_all(args.stage)


def cmd_report(args: argparse.Namespace) -> int:
    from .report import run_report

    conn = db.connect()
    out = run_report(conn, daily=args.daily)
    print(f"report: {out['file'].relative_to(config.ROOT).as_posix() if out['file'].is_relative_to(config.ROOT) else out['file']}"
          f" | {out['email']} | tracker.csv: {out['tracker_rows']} compan{'y' if out['tracker_rows'] == 1 else 'ies'}")
    print()
    print(f"Subject: {out['subject']}")
    print()
    print(out["body"])
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m src.main", description="Remote-job outreach pipeline")
    sub = p.add_subparsers(dest="command", required=True)
    f = sub.add_parser("fetch", help="fetch remote jobs from all enabled sources")
    f.add_argument("--source", action="append", help="only this source (repeatable)")
    f.add_argument("--no-cache", action="store_true", help="ignore the HTTP cache")
    f.set_defaults(func=cmd_fetch)
    fl = sub.add_parser("filter", help="classify remote scope, score and keep/drop jobs")
    fl.add_argument("--all", action="store_true", help="re-evaluate every job that still has a description")
    fl.add_argument("--dropped-sample", type=int, metavar="N", nargs="?", const=50, default=0,
                    help="also write exports/dropped_sample.csv with N random dropped jobs (default 50)")
    fl.set_defaults(func=cmd_filter)
    co = sub.add_parser("companies", help="build/refresh the companies table (jobs + remoteintech + YC + manual)")
    co.add_argument("--refresh", action="store_true", help="refresh remoteintech/YC lists even if not due")
    co.set_defaults(func=cmd_companies)
    en = sub.add_parser("enrich", help="homepage check for stale remoteintech profiles (inactive companies)")
    en.add_argument("--max-checks", type=int, default=None)
    en.set_defaults(func=cmd_enrich)
    ct = sub.add_parser("contacts", help="find published contacts: job post -> company site -> remoteintech; import manual CSV")
    ct.add_argument("--max-websites", type=int, default=None, help="override contacts.max_websites_per_run")
    ct.add_argument("--targets", action="store_true", help="write exports/contact_targets.csv now (default: Mondays)")
    ct.set_defaults(func=cmd_contacts)
    ve = sub.add_parser("verify", help="MX check, role/noreply skip, do-not-contact, one sequence per company domain")
    ve.set_defaults(func=cmd_verify)
    dr = sub.add_parser("draft", help="write one email draft per verified contact (exports/drafts/<date>/)")
    dr.add_argument("--redo", action="store_true", help="supersede all unsent drafts and write them again")
    dr.add_argument("--samples", type=int, metavar="N", default=0,
                    help="write N samples per email type to exports/drafts/samples/ (no table changes)")
    dr.set_defaults(func=cmd_draft)
    se = sub.add_parser("send", help="send queued drafts (Gmail SMTP) within the daily cap; dry run unless DRY_RUN=false on Actions")
    se.add_argument("--dry-run", action="store_true", help="do everything except the SMTP send")
    se.add_argument("--test-to", metavar="EMAIL", help="really send, but only to your own address (subject shows the real recipient)")
    se.add_argument("--limit", type=int, default=None, help="at most N emails this run (test mode default 1)")
    se.add_argument("--draft-id", type=int, action="append", help="with --test-to: send these drafts (repeatable)")
    se.add_argument("--any-time", action="store_true", help="ignore the recipient's-morning windows")
    se.add_argument("--clear-halt", action="store_true", help="clear a kill-switch halt (after fixing the cause)")
    se.set_defaults(func=cmd_send)
    cr = sub.add_parser("check-replies", help="read the inbox (IMAP, read-only): replies, bounces, opt-outs")
    cr.add_argument("--days", type=int, default=None, help="scan the last N days instead of since the last check")
    cr.add_argument("--dry-run", action="store_true", help="classify and print, change nothing")
    cr.set_defaults(func=cmd_check_replies)
    fu = sub.add_parser("followup", help="create due follow-up drafts (followup1/followup2); `send` sends them")
    fu.set_defaults(func=cmd_followup)
    fg = sub.add_parser("forget", help="never contact this address again and erase what we hold about it")
    fg.add_argument("email")
    fg.add_argument("--company", action="store_true", help="also block the whole company domain")
    fg.set_defaults(func=cmd_forget)
    rp = sub.add_parser("report", help="write the daily report (exports/reports/<date>.txt) and exports/tracker.csv")
    rp.add_argument("--daily", action="store_true",
                    help="the once-a-day report (used by the workflow): may email it, see settings report.email")
    rp.set_defaults(func=cmd_report)
    ra = sub.add_parser("run-all", help="the daily pipeline as the workflow runs it (prepare and/or send stage)")
    ra.add_argument("--stage", choices=["prepare", "send", "all"], default="all")
    ra.set_defaults(func=cmd_run_all)
    for name, phase in PLANNED.items():
        sp = sub.add_parser(name, help=f"(Phase {phase}, not implemented yet)")
        if name == "forget":
            sp.add_argument("email")
        if name in SENDING_COMMANDS:
            sp.add_argument("--dry-run", action="store_true")
            sp.add_argument("--test-to", metavar="EMAIL")
        sp.set_defaults(func=lambda a, n=name, ph=phase: _not_yet(n, ph))
    return p


def _not_yet(name: str, phase: int) -> int:
    print(f"'{name}' is not implemented yet (planned for Phase {phase}).")
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    args = build_parser().parse_args(argv)
    config.env("PAUSED")  # loads .env once for local runs; values are never printed
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())

"""Phase 9: `run-all --stage prepare|send|all`: the daily pipeline as the GitHub workflow runs it.

prepare: check-replies, fetch, filter, companies, enrich, contacts, verify, draft
         A step that raises is recorded and the next step still runs (each works on what is in the DB), but the
         stage is then NOT ok. `fetch` returning 1 (every source failed) is only a warning. The result is stored in
         kv `last_prepare` {date (local), ok, minutes, warnings, steps[]}; above run.prepare_warn_minutes -> warning.
send:    check-replies, followup, send, report
Daily report (Phase 10, one a day, user 2026-12-09): `report --daily` runs in the send stage only when the run starts
at/after report.afternoon_hour_utc (12, i.e. the 13:05 run), and at the end of prepare on days that are not sending
days (Fri-Sun). A failing report is a warning, never a reason to block sending.
         Sending only happens when (a) today's prepare finished ok (kv last_prepare, local date) and (b) this
         stage's check-replies succeeded: otherwise an opt-out or bounce received since the last check could be
         ignored. Without (a) or (b) the stage still creates follow-up drafts and the report, and says why it did
         not send. Result in kv `last_send_stage`.
Exit code 1 when the stage is not ok, so the workflow shows the run as failed (and `send` does not start after a
failed `prepare`).
"""
from __future__ import annotations

import logging
import time
import traceback
from datetime import datetime, timezone
from typing import Any, Callable

from . import config, db

log = logging.getLogger(__name__)

PREPARE = ["check-replies", "fetch", "filter", "companies", "enrich", "contacts", "verify", "draft"]
SEND = ["check-replies", "followup", "send", "report"]


def _is_send_day(now: datetime) -> bool:

    return now.astimezone(config.local_tz()).weekday() in set(config.settings().get("sending", {}).get("send_weekdays", [0, 1, 2, 3]))


def _is_afternoon(now: datetime) -> bool:
    return now.astimezone(timezone.utc).hour >= int(config.settings().get("report", {}).get("afternoon_hour_utc", 12))
WARN_ONLY_RC = {"fetch"}          # rc 1 = every source failed: worth a warning, not a reason to stop sending


def _today_local(now: datetime) -> str:

    return now.astimezone(config.local_tz()).date().isoformat()


def _run_step(name: str, args: list[str], cli: Callable[[list[str]], int]) -> dict[str, Any]:
    t0 = time.monotonic()
    step: dict[str, Any] = {"name": name, "rc": None, "secs": 0.0, "error": None}
    print(f"\n===== {name} {' '.join(args)}".rstrip() + " =====", flush=True)
    try:
        step["rc"] = int(cli([name, *args]) or 0)
    except SystemExit as e:                       # argparse / scripts
        step["rc"] = int(e.code or 0) if isinstance(e.code, int) else 1
    except Exception as e:  # keep going: the next steps work on what is already in the DB
        step["rc"] = 1
        step["error"] = f"{type(e).__name__}: {str(e)[:200]}"
        traceback.print_exc()
    step["secs"] = round(time.monotonic() - t0, 1)
    print(f"----- {name}: rc={step['rc']} in {step['secs']}s" + (f" ({step['error']})" if step["error"] else ""),
          flush=True)
    return step


def run_prepare(cli: Callable[[list[str]], int], now_fn: Callable[[], datetime]) -> dict[str, Any]:
    from .sender import kv_set, init_schema

    start = now_fn()
    steps = [_run_step(n, [], cli) for n in PREPARE]
    warnings, ok = [], True
    for s in steps:
        if s["rc"]:
            if s["name"] in WARN_ONLY_RC and not s["error"]:
                warnings.append(f"{s['name']}: every source failed")
            else:
                ok = False
                warnings.append(f"{s['name']} failed: {s['error'] or 'rc ' + str(s['rc'])}")
    minutes = round((now_fn() - start).total_seconds() / 60, 1)
    warn_at = float(config.settings().get("run", {}).get("prepare_warn_minutes", 45))
    if minutes > warn_at:
        warnings.append(f"prepare took {minutes} min (warning above {warn_at:g})")
    res = {"date": _today_local(start), "at": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "ok": ok, "minutes": minutes,
           "warnings": warnings, "steps": steps}
    conn = db.connect()
    init_schema(conn)
    kv_set(conn, "last_prepare", res)
    conn.close()
    if not _is_send_day(start):                  # no send run today: the daily report comes from here
        rep = _run_step("report", ["--daily"], cli)
        steps.append(rep)
        if rep["rc"]:
            res["warnings"].append("report failed")
        conn = db.connect()
        kv_set(conn, "last_prepare", res)
    return res


def run_send(cli: Callable[[list[str]], int], now_fn: Callable[[], datetime]) -> dict[str, Any]:
    from .sender import kv_get, kv_set, init_schema

    start = now_fn()
    conn = db.connect()
    init_schema(conn)
    prep = kv_get(conn, "last_prepare") or {}
    conn.close()
    steps, blocked = [], None
    replies = _run_step("check-replies", [], cli)
    steps.append(replies)
    steps.append(_run_step("followup", [], cli))
    if prep.get("date") != _today_local(start):
        blocked = f"no prepare run today (last: {prep.get('date') or 'never'})"
    elif not prep.get("ok"):
        blocked = "today's prepare run failed"
    elif replies["rc"]:
        blocked = "check-replies failed (opt-outs/bounces unknown)"
    if blocked:
        print(f"\n===== send: SKIPPED - {blocked} =====", flush=True)
        steps.append({"name": "send", "rc": None, "secs": 0.0, "error": None, "skipped": blocked})
    else:
        steps.append(_run_step("send", [], cli))
    def result() -> dict[str, Any]:
        ok = not blocked and all(not s["rc"] for s in steps if s["name"] != "report")
        return {"date": _today_local(start), "at": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "ok": ok,
                "send_blocked": blocked, "minutes": round((now_fn() - start).total_seconds() / 60, 1), "steps": steps}
    if _is_afternoon(start):                     # one report a day: after the last (afternoon) send run
        conn = db.connect()
        kv_set(conn, "last_send_stage", result())    # so the report can show this run's problems
        conn.close()
        steps.append(_run_step("report", ["--daily"], cli))
    else:
        steps.append({"name": "report", "rc": None, "secs": 0.0, "error": None,
                      "skipped": "the daily report comes with the afternoon run"})
    res = result()
    conn = db.connect()
    kv_set(conn, "last_send_stage", res)
    return res


def run_all(stage: str, cli: Callable[[list[str]], int] | None = None,
            now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> int:
    if cli is None:
        from .main import main as cli
    results = []
    if stage in ("prepare", "all"):
        results.append(run_prepare(cli, now_fn))
    if stage in ("send", "all") and (stage == "send" or results[-1]["ok"]):
        results.append(run_send(cli, now_fn))
    print("\n===== summary =====")
    for r in results:
        print(f"{'prepare' if 'warnings' in r else 'send'} ok={r['ok']} {r['minutes']} min"
              + (f" | send skipped: {r['send_blocked']}" if r.get("send_blocked") else "")
              + "".join(f"\n  warning: {w}" for w in r.get("warnings", [])))
        for s in r["steps"]:
            print(f"  {s['name']:<14} rc={s['rc']} {s['secs']:>7}s" + (f"  {s.get('skipped') or s['error'] or ''}"))
    return 0 if results and all(r["ok"] for r in results) else 1

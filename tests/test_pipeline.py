"""Phase 9: run-all stages (the CLI steps are faked; only the orchestration and safety rules are tested)."""
from datetime import datetime, timezone

import pytest

from src import db, pipeline, sender

NOW = datetime(2026, 12, 7, 5, 0, tzinfo=timezone.utc)        # Monday 06:00 Tunis


@pytest.fixture
def fake_db(tmp_path, monkeypatch):
    real = db.connect
    monkeypatch.setattr(db, "connect", lambda *a, **k: real(tmp_path / "t.db"))
    return lambda: real(tmp_path / "t.db")


class FakeCLI:
    def __init__(self, rc=None, raise_on=()):
        self.calls, self.rc, self.raise_on = [], rc or {}, set(raise_on)

    def __call__(self, argv):
        self.calls.append(argv[0])
        if argv[0] in self.raise_on:
            raise RuntimeError(f"{argv[0]} exploded")
        return self.rc.get(argv[0], 0)


def _kv(conn_fn, key):
    conn = conn_fn()
    sender.init_schema(conn)
    return sender.kv_get(conn, key)


def test_prepare_runs_every_step_in_order(fake_db):
    cli = FakeCLI()
    assert pipeline.run_all("prepare", cli, lambda: NOW) == 0
    assert cli.calls == pipeline.PREPARE
    last = _kv(fake_db, "last_prepare")
    assert last["ok"] and last["date"] == "2026-12-07" and last["warnings"] == []


def test_failing_step_does_not_stop_the_rest_but_fails_the_stage(fake_db):
    cli = FakeCLI(raise_on={"contacts"}, rc={"fetch": 1})
    assert pipeline.run_all("prepare", cli, lambda: NOW) == 1
    assert cli.calls == pipeline.PREPARE                       # verify + draft still ran
    last = _kv(fake_db, "last_prepare")
    assert not last["ok"]
    assert "fetch: every source failed" in last["warnings"]
    assert any(w.startswith("contacts failed: RuntimeError") for w in last["warnings"])


def test_all_sources_failing_is_only_a_warning(fake_db):
    assert pipeline.run_all("prepare", FakeCLI(rc={"fetch": 1}), lambda: NOW) == 0


def test_send_needs_todays_ok_prepare(fake_db):
    cli = FakeCLI()
    assert pipeline.run_all("send", cli, lambda: NOW) == 1      # never prepared
    assert cli.calls == ["check-replies", "followup"]                # morning run: no report
    assert _kv(fake_db, "last_send_stage")["send_blocked"].startswith("no prepare run today")

    pipeline.run_all("prepare", FakeCLI(raise_on={"draft"}), lambda: NOW)
    cli = FakeCLI()
    pipeline.run_all("send", cli, lambda: NOW)
    assert "send" not in cli.calls and _kv(fake_db, "last_send_stage")["send_blocked"] == "today's prepare run failed"

    pipeline.run_all("prepare", FakeCLI(), lambda: NOW)
    cli = FakeCLI()
    assert pipeline.run_all("send", cli, lambda: NOW) == 0
    assert cli.calls == ["check-replies", "followup", "send"]


def test_yesterdays_prepare_does_not_count(fake_db):
    pipeline.run_all("prepare", FakeCLI(), lambda: datetime(2026, 12, 6, 5, 0, tzinfo=timezone.utc))
    cli = FakeCLI()
    pipeline.run_all("send", cli, lambda: NOW)
    assert "send" not in cli.calls


def test_no_send_when_reply_check_failed(fake_db):
    pipeline.run_all("prepare", FakeCLI(), lambda: NOW)
    cli = FakeCLI(rc={"check-replies": 1})
    assert pipeline.run_all("send", cli, lambda: NOW) == 1
    assert "send" not in cli.calls and "followup" in cli.calls
    assert "check-replies failed" in _kv(fake_db, "last_send_stage")["send_blocked"]


def test_stage_all_skips_send_after_failed_prepare(fake_db):
    cli = FakeCLI(raise_on={"verify"})
    assert pipeline.run_all("all", cli, lambda: NOW) == 1
    assert cli.calls == pipeline.PREPARE


def test_slow_prepare_is_flagged(fake_db):
    t = {"n": 0}

    def clock():                          # every call 50 minutes later
        t["n"] += 1
        return NOW.replace(minute=0) + (t["n"] * (datetime(2026, 1, 1, 0, 50) - datetime(2026, 1, 1)))
    pipeline.run_all("prepare", FakeCLI(), clock)
    assert any("prepare took" in w for w in _kv(fake_db, "last_prepare")["warnings"])


AFTERNOON = NOW.replace(hour=13, minute=5)
SATURDAY = datetime(2026, 12, 12, 3, 30, tzinfo=timezone.utc)


def test_one_report_a_day_after_the_afternoon_run(fake_db):
    pipeline.run_all("prepare", FakeCLI(), lambda: NOW)
    morning, afternoon = FakeCLI(), FakeCLI()
    pipeline.run_all("send", morning, lambda: NOW.replace(hour=6, minute=5))
    pipeline.run_all("send", afternoon, lambda: AFTERNOON)
    assert "report" not in morning.calls
    assert afternoon.calls == ["check-replies", "followup", "send", "report"]


class ArgsCLI(FakeCLI):
    def __call__(self, argv):
        self.calls.append(" ".join(argv))
        return 0


def test_report_is_the_daily_one_and_failing_report_never_blocks(fake_db):
    pipeline.run_all("prepare", FakeCLI(), lambda: NOW)
    cli = ArgsCLI()
    pipeline.run_all("send", cli, lambda: AFTERNOON)
    assert cli.calls[-1] == "report --daily"
    cli = FakeCLI(raise_on={"report"})
    assert pipeline.run_all("send", cli, lambda: AFTERNOON) == 0           # report crash = not a failed stage


def test_report_after_prepare_on_non_sending_days(fake_db):
    cli = FakeCLI()
    assert pipeline.run_all("prepare", cli, lambda: SATURDAY) == 0
    assert cli.calls == pipeline.PREPARE + ["report"]
    cli = FakeCLI()
    pipeline.run_all("prepare", cli, lambda: NOW)                         # Monday: the send run reports
    assert "report" not in cli.calls
    cli = FakeCLI(raise_on={"report"})
    assert pipeline.run_all("prepare", cli, lambda: SATURDAY) == 0
    assert "report failed" in _kv(fake_db, "last_prepare")["warnings"]

from argparse import ArgumentParser
import io
import json

import pytest

from roll.v3 import research, review
from roll.v3.cli import run
from roll.v3.storage import instant


TWENTY_SESSIONS = (
    "2026-10-08", "2026-10-09", "2026-10-12", "2026-10-13", "2026-10-14",
    "2026-10-15", "2026-10-16", "2026-10-19", "2026-10-20", "2026-10-21",
    "2026-10-22", "2026-10-23", "2026-10-26", "2026-10-27", "2026-10-28",
    "2026-10-29", "2026-10-30", "2026-11-02", "2026-11-03", "2026-11-04",
)


def window(data_dir, *argv):
    from roll.v3.forward_window_cli import register_forward_window_commands

    cli = ArgumentParser()
    register_forward_window_commands(cli.add_subparsers(required=True))
    args = cli.parse_args(("forward-window", *argv))
    return args.handler(args, data_dir)


@pytest.fixture
def trading_clock(tmp_path, monkeypatch):
    from roll.v3 import forward_window

    current = None

    def clock(value=None):
        return instant(value or current)

    def set_time(day, time="16:00"):
        nonlocal current
        current = f"{day}T{time}:00+08:00"

    monkeypatch.setattr(review, "instant", clock)
    monkeypatch.setattr(research, "instant", clock)
    monkeypatch.setattr(forward_window, "instant", clock)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
        "cash": "2200", "available_cash": "2200",
        "effective_at": "2026-08-31T15:00:00+08:00", "known_at": "2026-08-31T15:00:00+08:00",
    })))
    run(("account", "init"), data_dir=tmp_path)
    return set_time


def test_audit_counts_live_observations_and_keeps_gaps_across_exchange_holidays(tmp_path, trading_clock):
    trading_clock("2026-09-24")
    first = run(("review", "register"), data_dir=tmp_path)
    trading_clock("2026-09-28")
    run(("review", "register"), data_dir=tmp_path)
    before_gap = window(tmp_path, "audit")
    assert before_gap["consecutive_live_sessions"] == 2
    assert [day["decision_date"] for day in before_gap["sessions"]] == ["2026-09-24", "2026-09-28"]
    observation, = before_gap["sessions"][0]["plans"]
    assert before_gap["sessions"][0]["registered_at"] == "2026-09-24T08:00:00.000000+00:00"
    assert observation["real_plan"]["plan_id"] == first["plans"][0]["real_plan"]["plan_id"]
    assert observation["real_plan"]["revision"] == 1
    assert observation["real_plan"]["action"] == "WATCH"
    assert observation["actual"]["status"] == "OBSERVED"
    assert observation["shadow"]["status"] == "OBSERVED"

    run(("review", "register", "--mode", "rehearsal", "--now", "2026-09-29T16:00:00+08:00"),
        data_dir=tmp_path)
    trading_clock("2026-09-30")
    run(("review", "register", "--mode", "reconstructed", "--as-of", "2026-09-29T16:00:00+08:00"),
        data_dir=tmp_path)
    run(("review", "register"), data_dir=tmp_path)
    after_gap = window(tmp_path, "audit")
    assert after_gap["status"] == "pending"
    assert after_gap["consecutive_live_sessions"] == 1
    assert after_gap["missing_live_dates"] == ["2026-09-29"]
    missed = after_gap["sessions"][2]
    assert missed["registration_id"] is None
    assert {record["mode"] for record in missed["excluded_registrations"]} == {"reconstructed", "rehearsal"}
    with pytest.raises(ValueError, match="连续 20"):
        window(tmp_path, "signoff")


def test_m0b_signoff_freezes_twenty_sessions_and_keeps_the_last_pending_target(tmp_path, trading_clock):
    version = run(("strategy", "freeze", "--at", "2026-10-08T15:00:00+08:00"), data_dir=tmp_path)["strategy"]["version"]
    for day in TWENTY_SESSIONS:
        trading_clock(day)
        last = run(("review", "register", "--strategy-version", version), data_dir=tmp_path)

    audit = window(tmp_path, "audit")
    assert audit["status"] == "ready"
    assert audit["consecutive_live_sessions"] == 20
    assert audit["window"]["start"] == "2026-10-08"
    assert audit["window"]["end"] == "2026-11-04"
    assert audit["window"]["pending_target_session"] == "2026-11-05"
    assert audit["sessions"][-1]["plans"][0]["shadow"]["status"] == "PENDING"

    signed = window(tmp_path, "signoff")
    assert signed["status"] == "signed_off"
    assert signed["sessions"] == audit["sessions"]
    assert [entry["decision_date"] for entry in signed["sessions"]] == list(TWENTY_SESSIONS)
    assert not run(("strategy", "show", version), data_dir=tmp_path)["production_eligible"]

    trading_clock("2026-11-05", "09:30")
    overdue = window(tmp_path, "audit", "--end", "2026-11-04")
    assert overdue["status"] == "pending"
    assert overdue["window"]["blocking_issues"] == [{
        "decision_date": "2026-11-04", "reason": "SHADOW_OPENING_MISSING", "symbol": "600362.SH",
    }]

    trading_clock("2026-11-05")
    run(("review", "settle", last["registration_id"]), data_dir=tmp_path)
    updated = window(tmp_path, "audit", "--end", "2026-11-04")
    assert updated["status"] == "ready"
    assert updated["window"]["pending_target_session"] is None
    assert updated["sessions"][-1]["plans"][0]["shadow"]["status"] == "OBSERVED"
    assert updated["sessions"][-1]["shadow_closing"]["status"] == "SETTLED"
    assert window(tmp_path, "show", signed["signoff_id"]) == signed
    assert window(tmp_path, "signoff", "--end", "2026-11-04") == signed


def test_audit_reports_unconfirmed_real_execution_and_unverified_shadow_opening(
    tmp_path, trading_clock, monkeypatch,
):
    symbol = "600362.SH"
    decision_day = "2026-11-02"
    target = "2026-11-03"
    trading_clock(decision_day)
    shares = {
        "event_id": "confirmed-existing-shares", "effective_at": "2026-10-30T15:00:00+08:00",
        "known_at": "2026-10-30T15:00:00+08:00",
        "lot": {"lot_id": "current", "symbol": symbol, "quantity": 100, "known_sellable": 100},
    }
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(shares)))
    run(("account", "shares"), data_dir=tmp_path)

    dossier = tmp_path / "broken.md"
    dossier.write_text('---\nvalid_until: "2026-11-10T00:00:00+08:00"\n'
                       'fundamental_gate: fail\nthesis_status: broken\n---\n# 原假设已失效\n', encoding="utf-8")
    run(("research", "draft", symbol, str(dossier)), data_dir=tmp_path)
    run(("research", "publish", symbol, "broken", "--reviewer", "测试"), data_dir=tmp_path)
    quotes = tmp_path / "closing-quotes.json"
    quotes.write_text(json.dumps([{
        "series": "daily_bar", "symbol": symbol, "trade_date": day, "source": "fixture",
        "available_at": f"{day}T15:05:00+08:00", "received_at": f"{day}T15:05:00+08:00",
        "payload": {"close": "10", "prior_close": "10", "pre_close": "10", "trading_status": "trading"},
    } for day in (decision_day, target)]), encoding="utf-8")
    run(("market", "import", str(quotes)), data_dir=tmp_path)

    result = run(("review", "register"), data_dir=tmp_path)
    key = result["registration_id"]
    run(("review", "outcome", key, symbol, "confirmed"), data_dir=tmp_path)
    trading_clock(target)
    run(("review", "settle", key), data_dir=tmp_path)
    day, = window(tmp_path, "audit", "--end", decision_day)["sessions"]
    plan, = day["plans"]
    assert plan["real_plan"]["action"] == "SELL"
    assert plan["actual"]["status"] == "UNREPORTED"
    assert plan["actual"]["reason"] == "RESULT_NOT_REPORTED"
    assert plan["shadow"]["status"] == "UNFILLED"
    assert {issue["reason"] for issue in day["blocking_issues"]} == {"ACTUAL_OUTCOME_MISSING", "MISSING_OPENING"}

    run(("review", "outcome", key, symbol, "not_executed", "--reason", "未提交券商委托"), data_dir=tmp_path)
    settled, = window(tmp_path, "audit", "--end", decision_day)["sessions"]
    assert settled["plans"][0]["actual"]["reason"] == "未提交券商委托"
    assert [issue["reason"] for issue in settled["blocking_issues"]] == ["MISSING_OPENING"]


def test_audit_reports_missing_exchange_calendar_without_guessing_weekdays(tmp_path, trading_clock):
    trading_clock("2027-01-05")
    audit = window(tmp_path, "audit", "--start", "2026-12-31")
    assert audit["calendar_known_through"] == "2026-12-31"
    assert audit["calendar_coverage_complete"] is False
    assert audit["missing_live_dates"] == ["2026-12-31"]
    with pytest.raises(ValueError, match="交易所日历"):
        window(tmp_path, "signoff", "--start", "2026-12-31")


@pytest.mark.parametrize("version_matched", [True, False])
def test_strategy_forward_result_requires_the_signed_version_and_due_shadow_results(
    tmp_path, trading_clock, version_matched,
):
    from roll.v3.strategy import StrategyRegistry

    symbol = "600362.SH"
    accepted_at = "2026-10-07T16:00:00+08:00"
    strategy = run(("strategy", "freeze", "--fast", "1", "--slow", "2", "--at", accepted_at,
                    "--acceptance-end", "2026-09-30"), data_dir=tmp_path)
    version = strategy["strategy"]["version"]
    other_version = run(("strategy", "freeze", "--fast", "1", "--slow", "3", "--at", accepted_at,
                         "--acceptance-end", "2026-09-30"), data_dir=tmp_path)["strategy"]["version"]
    snapshot = run(("market", "freeze", symbol, "--start", "2020-01-02", "--end", "2026-09-30",
                    "--series", "daily_bar", "--series", "adjustment_factor", "--as-of", accepted_at),
                   data_dir=tmp_path)
    run(("strategy", "open-acceptance", version, snapshot["snapshot_id"], "history", "--at", accepted_at),
        data_dir=tmp_path)
    StrategyRegistry(tmp_path).record_historical_result(
        version, run_id="history", verdict="pass", evidence_ref="historical-test", recorded_at=accepted_at,
    )
    quotes = tmp_path / "forward-quotes.json"
    quotes.write_text(json.dumps([{
        "series": "daily_bar", "symbol": symbol, "trade_date": day, "source": "fixture",
        "available_at": f"{day}T15:05:00+08:00", "received_at": f"{day}T15:05:00+08:00",
        "payload": {"close": "10", "prior_close": "10", "pre_close": "10", "trading_status": "trading"},
    } for day in ("2026-09-29", "2026-09-30", *TWENTY_SESSIONS)]), encoding="utf-8")
    run(("market", "import", str(quotes)), data_dir=tmp_path)

    for day in TWENTY_SESSIONS:
        trading_clock(day)
        requested = other_version if not version_matched and day == TWENTY_SESSIONS[-1] else version
        last = run(("review", "register", "--strategy-version", requested, "--price-only"), data_dir=tmp_path)
    args = ("forward-window", "audit", "--strategy-version", version, "--end", TWENTY_SESSIONS[-1])
    unsigned = run(args, data_dir=tmp_path)
    assert unsigned["status"] == "ready"
    assert unsigned["next_action"] == "forward-window signoff"
    assert unsigned["strategy_review"]["status"] == "pending"
    signoff = window(tmp_path, "signoff")
    waiting = run(args, data_dir=tmp_path)
    assert waiting["signoff_id"] == signoff["signoff_id"]
    assert waiting["strategy_review"]["status"] == "pending"
    verdict = ("strategy", "forward-result", version, signoff["signoff_id"], "pass")

    if version_matched:
        with pytest.raises(ValueError, match="尚未结算"):
            run((*verdict, "--at", "2026-11-04T17:00:00+08:00"), data_dir=tmp_path)
    trading_clock("2026-11-05")
    run(("review", "settle", last["registration_id"]), data_dir=tmp_path)
    recorded_at = "2026-11-05T16:00:00+08:00"

    matured = run(args, data_dir=tmp_path)
    assert matured == run(args, data_dir=tmp_path)
    assert matured["strategy_review"]["forward_review"] is None
    if not version_matched:
        assert "策略版本" in matured["strategy_review"]["blocking_reasons"][0]
        with pytest.raises(ValueError, match="策略版本"):
            run((*verdict, "--at", recorded_at), data_dir=tmp_path)
        return

    assert matured["strategy_review"]["status"] == "ready"
    assert matured["next_action"] == "strategy forward-result"
    evaluated = run((*verdict, "--at", recorded_at), data_dir=tmp_path)
    assert evaluated["status"] == "accepted"
    assert evaluated["production_eligible"] is False
    assert evaluated["forward_review"]["session_dates"] == list(TWENTY_SESSIONS)
    assert evaluated["forward_review"]["registration_ids"] == signoff["window"]["registration_ids"]
    assert evaluated["forward_review"]["signoff_id"] == signoff["signoff_id"]
    assert evaluated == run((*verdict, "--at", recorded_at), data_dir=tmp_path)
    assert run(("strategy", "admit", version, "--at", recorded_at), data_dir=tmp_path)["production_eligible"]

    bank = "600036.SH"
    bank_version = run(("strategy", "freeze", "--symbol", bank, "--at", accepted_at,
                        "--acceptance-end", "2026-09-30"), data_dir=tmp_path)["strategy"]["version"]
    bank_snapshot = run(("market", "freeze", bank, "--start", "2020-01-02", "--end", "2026-09-30",
                         "--series", "daily_bar", "--series", "adjustment_factor", "--as-of", accepted_at),
                        data_dir=tmp_path)
    run(("strategy", "open-acceptance", bank_version, bank_snapshot["snapshot_id"], "bank-history",
         "--at", accepted_at), data_dir=tmp_path)
    StrategyRegistry(tmp_path).record_historical_result(
        bank_version, run_id="bank-history", verdict="pass", evidence_ref="bank-report", recorded_at=accepted_at,
    )
    mismatch = run(("forward-window", "audit", "--strategy-version", bank_version), data_dir=tmp_path)
    assert bank in mismatch["strategy_review"]["blocking_reasons"][0]
    with pytest.raises(ValueError, match="未登记该策略版本"):
        run(("strategy", "forward-result", bank_version, signoff["signoff_id"], "pass", "--at", recorded_at),
            data_dir=tmp_path)
    with pytest.raises(ValueError, match="前向"):
        run(("strategy", "admit", bank_version, "--at", recorded_at), data_dir=tmp_path)


def test_audit_guides_first_registration_and_surfaces_due_results(tmp_path, trading_clock):
    trading_clock("2026-11-02")
    first = run(("forward-window", "audit"), data_dir=tmp_path)
    assert first["next_action"] == "review register"
    assert first["consecutive_live_sessions"] == 0
    assert first["required_sessions"] == 20
    assert first["missing_live_dates"] == ["2026-11-02"]
    assert first["blocking_issues"] == first["pending_results"] == []
    run(("review", "register"), data_dir=tmp_path)
    observed = run(("forward-window", "audit"), data_dir=tmp_path)
    assert observed["next_action"] == "wait_for_next_session"
    assert {item["reason"] for item in observed["pending_results"]} == {
        "ACTUAL_OUTCOME_PENDING", "SHADOW_OPENING_PENDING", "SHADOW_CLOSING_PENDING",
    }
    trading_clock("2026-11-03", "10:00")
    due = run(("forward-window", "audit"), data_dir=tmp_path)
    assert due["next_action"] == "review settle"
    assert due["blocking_issues"][0]["reason"] == "SHADOW_OPENING_MISSING"
    assert due["consecutive_live_sessions"] == 1
    assert run(("forward-window", "audit"), data_dir=tmp_path) == due


def test_audit_identifies_due_mark_for_the_held_symbol(tmp_path, trading_clock, monkeypatch):
    trading_clock("2026-11-02")
    shares = {
        "event_id": "held-shares", "effective_at": "2026-11-02T15:00:00+08:00",
        "known_at": "2026-11-02T15:00:00+08:00",
        "lot": {"lot_id": "holding", "symbol": "600362.SH", "quantity": 100, "known_sellable": 100},
    }
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(shares)))
    run(("account", "shares"), data_dir=tmp_path)
    registered = run(("review", "register"), data_dir=tmp_path)
    trading_clock("2026-11-03")
    run(("review", "settle", registered["registration_id"]), data_dir=tmp_path)
    report = run(("forward-window", "audit", "--end", "2026-11-02"), data_dir=tmp_path)
    assert report["next_action"] == "sync_market_data"
    assert {"decision_date": "2026-11-02", "reason": "SHADOW_CLOSE_MARK_MISSING",
            "symbol": "600362.SH"} in report["blocking_issues"]


def test_audit_requires_a_baseline_visible_today(tmp_path, trading_clock):
    trading_clock("2026-08-28")
    report = window(tmp_path, "audit")
    assert report["next_action"] == "confirm_real_account_baseline"
    with pytest.raises(ValueError) as exc:
        run(("review", "register"), data_dir=tmp_path)
    assert report["blocking_issues"][0]["reason"] == str(exc.value)


def test_import_opening_evidence_uses_registered_session_and_rejects_late_data(tmp_path, trading_clock):
    from fastapi.testclient import TestClient
    from roll.v3.web import create_app

    trading_clock("2026-10-08")
    registered = run(("review", "register"), data_dir=tmp_path)
    opening = "2026-10-09T09:30:00+08:00"
    with TestClient(create_app(tmp_path, clock=lambda: opening)) as client:
        url = f"/api/reviews/{registered['registration_id']}/opening-evidence"
        evidence = dict(symbol="600362.SH", trading_status="trading", open="10", pre_close="9.9",
                        received_at=opening, available_at=opening, available_evidence="开盘报文时间",
                        source="exchange", source_ref="fixture#open")
        assert client.post(url, json={**evidence, "pre_close": None}).status_code == 400
        assert client.post(url, json={**evidence, "received_at": "2026-10-09T15:05:00+08:00"}).status_code == 400
        added = client.post(url, json=evidence)
        assert added.is_success, added.text
        assert added.json()["appended"] == 1
        assert client.post(url, json=evidence).json()["appended"] == 0
        suspended = client.post(url, json={**evidence, "trading_status": "suspended", "open": None,
                                           "pre_close": None, "source_ref": "fixture#suspended"})
        assert suspended.is_success, suspended.text
    trading_clock("2026-10-09")
    settled = run(("review", "settle", registered["registration_id"]), data_dir=tmp_path)
    assert settled["plans"][0]["shadow"]["opening_evidence_status"] == "AVAILABLE"


def test_verified_calendar_extension_drives_registration_settlement_and_audit(tmp_path, trading_clock):
    from roll.v3.market import append_observations
    from roll.v3.storage import sessions

    append_observations(tmp_path, [dict(
        series="calendar", symbol="CN", trade_date=day, source="exchange-fixture",
        source_ref="fixture#calendar", available_evidence="固定测试交易日历",
        received_at="2026-12-30T15:00:00+08:00", available_at="2026-12-30T15:00:00+08:00",
    ) for day in ("2027-01-04", "2027-01-05")])
    for day in list(sessions("2026-12-01", "2026-12-31"))[-19:]:
        trading_clock(day)
        first = run(("review", "register"), data_dir=tmp_path)
    assert first["session"] == "2027-01-04"
    trading_clock("2027-01-04")
    second = run(("review", "register"), data_dir=tmp_path)
    assert second["session"] == "2027-01-05"
    settled = run(("review", "show", first["registration_id"]), data_dir=tmp_path)
    assert settled["plans"][0]["shadow"]["session"] == "2027-01-04"
    audit = window(tmp_path, "audit")
    assert audit["consecutive_live_sessions"] == 20
    assert audit["calendar_coverage_complete"]
    assert window(tmp_path, "signoff")["window"]["pending_target_session"] == "2027-01-05"
    trading_clock("2027-01-06")
    assert not window(tmp_path, "audit")["calendar_coverage_complete"]


def test_workbench_readiness_is_cutoff_aware_and_does_not_register(tmp_path, trading_clock):
    from fastapi.testclient import TestClient
    from roll.v3.account import AccountLedger
    from roll.v3.web import create_app

    ledger = AccountLedger(tmp_path)
    future = "2026-10-09T15:00:00+08:00"
    ledger.initialize("future", cash=1000, effective_at=future, known_at=future)
    ledger.initialize("simulation", cash=1000, effective_at=future, known_at=future, simulated=True)
    clock = ["2026-10-08T16:00:00+08:00"]
    with TestClient(create_app(tmp_path, clock=lambda: clock[0])) as client:
        for book in ("missing", "future"):
            readiness = client.get("/api/forward-window", params={"book_id": book}).json()
            assert readiness["book_id"] == book and readiness["account"] is None
            assert readiness["next_action"] == "confirm_real_account_baseline"
        clock[0] = "2026-10-09T16:00:00+08:00"
        readiness = client.get("/api/forward-window", params={"book_id": "future"}).json()
        assert readiness["account"]["cash"] == "1000"
        assert readiness["next_action"] == "review register"
        rehearsal = client.get("/api/forward-window", params={"book_id": "simulation"}).json()
        assert rehearsal["account"] is None
        assert client.get("/api/reviews", params={"book_id": "future"}).json() == []

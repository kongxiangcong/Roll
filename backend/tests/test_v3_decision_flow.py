"""Account controls across research attempts, trading sessions and watchlist changes."""
from datetime import datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from roll.v3 import storage
from roll.v3.account import AccountLedger, PositionLot
from roll.v3.decision_controls import conditions, exit_targets, open_condition, resolve_condition
from roll.v3.market import append_observations
from roll.v3.plan import PlanLedger, generate_plans
from roll.v3.research import ResearchDossiers
from roll.v3.web import create_app
from test_v3_plan import CUTOFF, SYMBOL, _seed_trend


@pytest.fixture
def clock(monkeypatch):
    value = [CUTOFF]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(value[0]).astimezone(tz)

    monkeypatch.setattr(storage, "datetime", Clock)
    return value


def publish(path, version, thesis, gate="pass", extra="", valid_until="2026-12-20T00:00:00+08:00"):
    dossiers = ResearchDossiers(path)
    dossiers.import_draft(SYMBOL, f"""---
valid_until: "{valid_until}"
fundamental_gate: {gate}
thesis_status: {thesis}
evidence:
  - id: notice
    title: 模拟公告
    source: 演练
    document_id: A
    locator: 第一段
constraint_basis:
  fundamental_gate:
    evidence_refs: [notice]
  thesis_status:
    evidence_refs: [notice]
  strategy_whitelist:
    evidence_refs: [notice]
{extra}
---
# 情景演练
""", version=version)
    return dossiers.publish(SYMBOL, version, "演练研究者")


def test_research_recheck_permissions_and_cutoffs(tmp_path, clock):
    version = _seed_trend(tmp_path, "paper")
    args = dict(book_id="paper", simulated=True, strategy_versions=[version], allow_price_only=True, publish=False)

    def preview():
        return generate_plans(tmp_path, **args, compare=True)["plans"][0]

    open_condition(tmp_path, "paper", SYMBOL, "question", "等待补充公告")
    assert preview()["action"] == "BUY"
    key = open_condition(tmp_path, "paper", SYMBOL, "entry_condition", "现金流待核实")
    pause = open_condition(tmp_path, "paper", SYMBOL, "user_pause", "本人暂停")
    blocked = preview()["comparison"]
    assert not blocked["confirmable"] and blocked["terms"]["strategy_version"] == version
    assert blocked["terms"]["entry_rule"] and blocked["terms"]["exit"]
    with pytest.raises(ValueError, match="未全部满足"):
        generate_plans(tmp_path, **args, confirm_symbols=[SYMBOL])
    resolve_condition(tmp_path, "paper", SYMBOL, pause)
    assert preview()["comparison"]["blocking_reasons"].count("现金流待核实") == 1
    assert not conditions(tmp_path, "real", SYMBOL)
    clock[0] = "2026-11-27T17:00:00+08:00"
    publish(tmp_path, "insufficient", "unknown", "unknown")
    with pytest.raises(ValueError, match="新发布"):
        resolve_condition(tmp_path, "paper", SYMBOL, key, evidence_version="insufficient")
    old = generate_plans(tmp_path, **args, recheck=True, trigger_reason="公告重核")["plans"][0]
    publish(tmp_path, "verified", "intact", extra="stop_price: 9")
    resolve_condition(tmp_path, "paper", SYMBOL, key, evidence_version="verified")
    new = generate_plans(tmp_path, **args, recheck=True, trigger_reason="公告重核", market_as_of=CUTOFF)["plans"][0]
    assert new["replaces_plan_id"] == old["plan_id"] and old["action"] == "WATCH"
    assert new["action"] == "BUY"
    assert new["account_known_at"] > new["market_as_of"]
    assert Decimal(new["comparison"]["risk"]["loss"]) == new["quantity"] * 2
    assert PlanLedger(tmp_path).read(old["plan_id"]) == old
    clock[0] = "2026-11-28T11:00:00+08:00"
    assert preview()["session"] == new["session"]


@pytest.mark.parametrize("finish", ["cancel", "sell"])
def test_account_exit_survives_partial_sale_suspension_and_removal(tmp_path, clock, finish):
    ledger = AccountLedger(tmp_path)
    ledger.initialize("real", effective_at=CUTOFF, known_at=CUTOFF, cash="100", available_cash="100",
                      lots=[PositionLot("original", SYMBOL, 1000, known_sellable=400)])
    ledger.set_risk_budget("real", budget_id="limits", effective_at=CUTOFF, known_at=CUTOFF, cash_reserve=0,
                           max_total_exposure=1, max_symbol_exposure=1, max_industry_exposure=1)
    publish(tmp_path, "invalidated", "broken")
    def bar(day, status):
        append_observations(tmp_path, [dict(series="daily_bar", symbol=SYMBOL, trade_date=day, source="fixture",
                                            received_at=f"{day}T15:05:00+08:00",
                                            payload={"close": "10", "trading_status": status})])
    bar("2026-11-27", "trading")
    open_condition(tmp_path, "real", SYMBOL, "user_pause", "暂停新买入")
    plan = generate_plans(tmp_path)["plans"][0]
    assert plan["action"] == "SELL" and plan["quantity"] == 400
    assert len(plan["comparison"]["holding_exits"]) == 3
    assert Decimal(plan["account_constraints"]["cash_available_to_allocate"]) == 100
    with TestClient(create_app(tmp_path)) as client:
        assert client.get("/api/overview").json()["risk_exits"][0]["remaining_quantity"] == 1000
        clock[0] = "2026-11-30T09:40:00+08:00"
        response = client.post("/api/account/real/fills", json=dict(
            event_id="partial", symbol=SYMBOL, side="SELL", quantity=400, price=10, plan_id=plan["plan_id"],
            effective_at=clock[0], known_at=clock[0], broker_available_after=4100))
        assert response.is_success, response.text
        assert client.delete(f"/api/watchlist/{SYMBOL}").is_success
        clock[0] = "2026-11-30T16:00:00+08:00"
        bar("2026-11-30", "suspended")
        revised = generate_plans(tmp_path)["plans"][0]
        assert revised["action"] == "RISK_EXIT_PENDING"
        clock[0] = "2026-12-01T09:45:00+08:00"
        overview = client.get("/api/overview").json()
        target, = overview["risk_exits"]
        assert target["remaining_quantity"] == 600
        lot, = overview["account_summary"]["lots"]
        assert lot["tracking_status"] == "非跟踪持仓" and lot["market_value"] == 6000
        if finish == "sell":
            response = client.post("/api/account/real/fills", json=dict(
                event_id="manual-liquidation", symbol=SYMBOL, side="SELL", quantity=600, price=9,
                effective_at=clock[0], known_at=clock[0], broker_available_after=9500))
            assert response.is_success, response.text
        else:
            assert client.post(f"/api/account/real/risk-exits/{target['plan_id']}/cancel").is_success
        assert not client.get("/api/overview").json()["risk_exits"]
        assert exit_targets(tmp_path, "real")[0]["status"] == ("completed" if finish == "sell" else "cancelled")
        assert not exit_targets(tmp_path, "shadow")


def test_unfilled_sale_does_not_finance_other_symbol(tmp_path, clock):
    from roll.v3.decision import DecisionData, DecisionRules, SecurityInput, decide
    other = "600150.SH"
    ledger = AccountLedger(tmp_path)
    ledger.initialize("paper", cash=100, available_cash=100, effective_at=CUTOFF, known_at=CUTOFF,
                      simulated=True, lots=[PositionLot("held", SYMBOL, 1000, known_sellable=1000)])
    ledger.set_risk_budget("paper", budget_id="limits", effective_at=CUTOFF, known_at=CUTOFF, cash_reserve=0,
                           max_total_exposure=1, max_symbol_exposure=1, max_industry_exposure=1)
    security = SecurityInput(close=10, trading_status="trading", signals={
        "trend": {"status": "ready", "signal": "long", "target_fraction": "1"}})
    data = DecisionData(CUTOFF, "2026-11-30", "fixture", {SYMBOL: security, other: security})
    research = {SYMBOL: {"version": "broken", "review_status": "published", "thesis_status": "broken"}}
    entry = {"strategy": {"version": "trend", "scope": {"symbols": [other]}},
             "simulation_eligible": True, "status": "frozen"}
    def trial():
        snapshot = ledger.snapshot("paper", as_of=CUTOFF)
        return {p.symbol: p for p in decide(data, snapshot, snapshot.risk_budget, research, {other: [entry]},
            DecisionRules(simulated=True, strategy_versions=("trend",), allow_price_only=True), allocate_shared=False)}
    before = trial()
    assert before[SYMBOL].action == "SELL" and before[other].action == "WATCH"
    ledger.record_fill("paper", event_id="actual", symbol=SYMBOL, side="SELL", quantity=200, price=10,
                       effective_at=CUTOFF, known_at=CUTOFF, broker_available_after=2100)
    assert trial()[other].action == "BUY"


def test_failed_cancelled_retried_research_does_not_release_permission(tmp_path, clock):
    from roll.v3.research_tasks import (cancel_attempt, enqueue_retry, enqueue_task, execute_attempt,
                                        freeze_manifest, _default_snapshot_for_symbol)
    version = _seed_trend(tmp_path, "paper")
    manifest = freeze_manifest(tmp_path, SYMBOL, question="现金流证据充分吗", basis="announcement",
                               snapshot_id=_default_snapshot_for_symbol(tmp_path, SYMBOL, CUTOFF), as_of=CUTOFF)
    first = enqueue_task(tmp_path, manifest, control_book="paper", followup_kind="entry_condition", user_pause=True)
    def blocked():
        p, = generate_plans(tmp_path, book_id="paper", compare=True, publish=False, simulated=True,
                            allow_price_only=True, strategy_versions=[version])["plans"]
        assert "现金流证据充分吗" in p["comparison"]["blocking_reasons"] and p["action"] != "BUY"
    cancel_attempt(tmp_path, first["attempt_id"])
    blocked()
    retry = enqueue_retry(tmp_path, first["task_id"])
    def fail(_):
        raise ValueError("模拟研究尝试失败")
    failed = execute_attempt(tmp_path, retry["attempt_id"], executor=fail)
    assert failed["status"] == "failed"
    blocked()
    insufficient = enqueue_retry(tmp_path, first["task_id"])
    result = execute_attempt(tmp_path, insufficient["attempt_id"], executor=lambda _: {"gaps": []})
    assert result["status"] == "blocked"
    blocked()


def test_overview_counts_broker_frozen_once_and_shows_cancellation(tmp_path, clock):
    from roll.v3.overview import build_overview
    version = _seed_trend(tmp_path, "paper")
    ledger = AccountLedger(tmp_path)
    ledger.record_cash("paper", event_id="deposit", delta=77800, broker_available_after=80000,
                       effective_at=CUTOFF, known_at=CUTOFF)
    plan, = generate_plans(tmp_path, publish=False, book_id="paper", simulated=True,
                           strategy_versions=[version], allow_price_only=True, confirm_symbols=[SYMBOL])["confirmed"]
    plans = PlanLedger(tmp_path)
    clock[0] = "2026-11-30T09:40:00+08:00"
    facts = dict(book_id="paper", plan_id=plan["plan_id"], order_id="broker")
    plans.record_order(**facts, event_id="sent", status="pending", effective_at=clock[0], max_amount="20000",
                       broker_frozen="20000", broker_available_cash="60000")
    plans.release_plan("paper", plan_id=plan["plan_id"], event_id="end-local", effective_at=clock[0])
    account = build_overview(tmp_path, book_id="paper")["account_summary"]
    assert account["cash_available_to_allocate"] == "60000" and account["broker_frozen_offset"] == "20000"
    clock[0] = "2026-11-30T09:58:00+08:00"
    plans.record_order(**facts, event_id="cancel", status="cancelled", effective_at=clock[0],
                       broker_available_cash="80000")
    account = build_overview(tmp_path, book_id="paper")["account_summary"]
    assert account["cash_available_to_allocate"] == "80000" and account["broker_frozen_offset"] == "0"


def test_distant_last_mark_survives_removal_and_counts_in_limits(tmp_path, clock):
    from roll.v3.watchlist import remove_watchlist
    account = AccountLedger(tmp_path)
    account.initialize("real", cash=1000, available_cash=1000, effective_at=CUTOFF, known_at=CUTOFF,
                       lots=[PositionLot("held", SYMBOL, 100, known_sellable=100)])
    account.set_risk_budget("real", budget_id="budget", effective_at=CUTOFF, known_at=CUTOFF, cash_reserve=0,
                            max_total_exposure="0.5", max_symbol_exposure="0.5", max_industry_exposure="0.5")
    old = "2026-01-07"
    append_observations(tmp_path, [
        dict(series="daily_bar", symbol=SYMBOL, trade_date=old, source="fixture", received_at=old+"T16:00:00+08:00",
             payload={"close": 10, "trading_status": "trading"}),
        dict(series="industry_membership", symbol=SYMBOL, trade_date=old, source="fixture",
             received_at=old+"T16:00:00+08:00", payload=dict(index_symbol="801050.SI", level=1, effective_start=old,
                                                             effective_end="2027-01-01"))])
    remove_watchlist(tmp_path, SYMBOL)
    trial, = generate_plans(tmp_path, compare=True, publish=False)["plans"]
    facts = trial["comparison"]
    assert facts["evidence"]["data_date"] == old
    assert facts["evidence"]["market_gap"]
    assert Decimal(trial["account_constraints"]["total_reserved_and_position_value"]) == 1000
    assert Decimal(facts["account"]["symbol_weight_after"]) == Decimal("0.5")
    assert Decimal(facts["account"]["industry_headroom"]) == 0


def test_expired_dossier_can_route_holding_to_an_account_exit(tmp_path, clock):
    from roll.v3.decision_controls import request_exit
    account = AccountLedger(tmp_path)
    account.initialize("real", cash=0, available_cash=0, effective_at=CUTOFF, known_at=CUTOFF,
                       lots=[PositionLot("old", SYMBOL, 100, known_sellable=100)])
    publish(tmp_path, "previous", "intact")
    clock[0] = "2026-12-21T10:00:00+08:00"
    old, = generate_plans(tmp_path)["plans"]
    assert old["research"]["status"] == "expired"
    assert old["comparison"]["holding_exits"] == ["预设风险退出", "紧急研究跟进", "手动退出规划"]
    from roll.v3.overview import build_overview
    issue, = build_overview(tmp_path)["invalidated_holdings"]
    assert issue["choices"] == old["comparison"]["holding_exits"]
    target = request_exit(tmp_path, "real", old["plan_id"])
    assert request_exit(tmp_path, "real", old["plan_id"]) == target
    revised, = generate_plans(tmp_path, recheck=True, publish=False)["plans"]
    assert revised["action"] == "RISK_EXIT_PENDING"
    assert revised["replaces_plan_id"] == old["plan_id"]


def test_existing_exit_plan_is_adopted_without_rewriting_old_revision(tmp_path, clock):
    import json
    from roll.v3.storage import database

    account = AccountLedger(tmp_path)
    account.initialize("real", cash=0, available_cash=0, effective_at=CUTOFF, known_at=CUTOFF,
                       lots=[PositionLot("old", SYMBOL, 100, known_sellable=0)])
    publish(tmp_path, "old", "broken")
    generated, = generate_plans(tmp_path)["plans"]
    legacy = {k: v for k, v in generated.items() if k not in {"comparison", "market_as_of", "trigger_reason"}}
    with database(tmp_path, write=True) as db:
        # Construct the pre-upgrade database layout in this temporary fixture.
        db.execute("UPDATE plan_revision SET payload=? WHERE plan_id=?", (json.dumps(legacy), legacy["plan_id"]))
        db.execute("DROP TABLE risk_exit_target")
        db.execute("DROP TABLE risk_exit_import")
    for _ in range(2):
        target, = exit_targets(tmp_path, "real")
        assert target["plan_id"] == legacy["plan_id"] and target["remaining_quantity"] == 100
    assert PlanLedger(tmp_path).read(legacy["plan_id"]) == legacy


def test_tracking_and_production_plans_require_the_symbols_own_admission(tmp_path, clock):
    from roll.v3.market import utc_timestamp
    from roll.v3.strategy import StrategyRegistry, _append_event

    bank = "600036.SH"
    copper_version = _seed_trend(tmp_path, "real", "paper")
    bank_version = StrategyRegistry(tmp_path).freeze_default(symbol=bank, fast=1, slow=2, frozen_at=CUTOFF)["strategy"]["version"]
    with storage.database(tmp_path, write=True) as db:
        _append_event(db, copper_version, "admitted", utc_timestamp(CUTOFF), {"forward_signoff_id": "fixture"})

    published = publish(tmp_path, "copper", "intact", extra="strategy_whitelist: [daily-trend]")
    dossiers = ResearchDossiers(tmp_path)
    dossiers.import_draft(bank, published["markdown"], version="bank")
    dossiers.publish(bank, "bank", "演练研究者")

    append_observations(tmp_path, [
        dict(series="daily_bar", symbol=bank, trade_date=day, source="fixture", received_at=f"{day}T15:05:00+08:00",
             payload={"close": close, "prior_close": "10", "pre_close": "10", "trading_status": "trading"})
        for day, close in (("2026-11-26", "10"), ("2026-11-27", "11"))
    ])
    with TestClient(create_app(tmp_path)) as api:
        api.post("/api/watchlist", json={"symbol": bank}).raise_for_status()
        copper = {"mode": "plan", "strategy_version": copper_version}
        api.put(f"/api/watchlist/{SYMBOL}/tracking", json=copper).raise_for_status()
        for version in (copper_version, bank_version):
            denied = api.put(f"/api/watchlist/{bank}/tracking", json={**copper, "strategy_version": version})
            assert denied.is_client_error and "已准入" in denied.json()["detail"]
        tracked = {item["symbol"]: item for item in api.get("/api/watchlist").json()}
        assert tracked[SYMBOL]["strategy_version"] == copper_version
        assert tracked[bank]["tracking_mode"] == "observe"
        frozen, = api.get(f"/api/strategies/{bank}").json()
        assert frozen["strategy"]["version"] == bank_version
        assert frozen["simulation_eligible"] and not frozen["production_eligible"]
        plan = api.post("/api/plans/preview", json={"symbols": [SYMBOL, bank]}).json()
        plans = {p["symbol"]: p for p in plan["plans"]}
        assert plans[SYMBOL]["action"] == "BUY" and plans[SYMBOL]["strategy_version"] == copper_version
        assert plans[bank]["action"] == "WATCH"
        candidate, = plans[bank]["candidates"]
        assert candidate["strategy_version"] == bank_version
        assert "STRATEGY_NOT_ADMITTED" in candidate["selection_reasons"]
        simulated, = api.post("/api/plans/preview", json={
            "symbols": [bank], "book_id": "paper", "simulated": True, "strategy_versions": [bank_version],
        }).json()["plans"]
        assert simulated["action"] == "BUY" and simulated["strategy_version"] == bank_version

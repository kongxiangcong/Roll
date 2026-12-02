from argparse import ArgumentParser

from roll.v3.account import AccountLedger
from roll.v3.plan_cli import register_plan_commands


CUTOFF = "2026-11-27T16:00:00+08:00"
SYMBOL = "600362.SH"


def plan_cli(data_dir, *argv):
    parser = ArgumentParser()
    register_plan_commands(parser.add_subparsers(required=True))
    args = parser.parse_args(("plan", *argv))
    return args.handler(args, data_dir)


def test_offline_plan_is_a_repeatable_watch_with_a_frozen_next_session(tmp_path):
    ledger = AccountLedger(tmp_path)
    ledger.initialize("real", cash="20000", available_cash="20000", effective_at=CUTOFF, known_at=CUTOFF)

    result = plan_cli(tmp_path, "--as-of", CUTOFF, "--symbol", SYMBOL)
    plan, = result["plans"]

    assert plan["action"] == "WATCH"
    assert plan["session"] == "2026-11-30"
    assert plan["execution_window"] == {
        "start": "2026-11-30T01:30:00.000000+00:00",
        "end": "2026-11-30T01:30:00.000000+00:00",
    }
    assert list(plan["reasons"]) == ["P0", "P1", "P2", "P3", "P4"]
    assert plan["market_state"] == plan["industry_state"] == plan["stock_state"] == "unknown"
    assert plan_cli(tmp_path, "--as-of", CUTOFF, "--symbol", SYMBOL) == result
    assert plan_cli(tmp_path, "--plan-id", plan["plan_id"]) == plan


def _seed_trend(data_dir, *books):
    from roll.v3.market import append_observations
    from roll.v3.strategy import StrategyRegistry

    ledger = AccountLedger(data_dir)
    for book in books:
        ledger.initialize(book, cash="2200", available_cash="2200", effective_at=CUTOFF, known_at=CUTOFF,
                          simulated=book != "real")
        ledger.set_risk_budget(
            book, budget_id="fixture-budget", effective_at=CUTOFF, known_at=CUTOFF, cash_reserve="0",
            max_total_exposure="1", max_symbol_exposure="1", max_industry_exposure="1",
        )
    rows = []
    for day, close in (("2026-11-26", "10"), ("2026-11-27", "11")):
        rows.append({
            "series": "daily_bar", "symbol": SYMBOL, "trade_date": day, "source": "fixture",
            "available_at": f"{day}T15:05:00+08:00", "received_at": f"{day}T15:05:00+08:00",
            "payload": {"close": close, "prior_close": "10", "pre_close": "10", "trading_status": "trading"},
        })
    append_observations(data_dir, rows)
    version = StrategyRegistry(data_dir).freeze_default(
        fast=1, slow=2, frozen_at="2026-11-26T15:05:00+08:00",
    )["strategy"]["version"]
    return version


def test_frozen_trend_remains_observation_in_real_book_and_can_buy_in_shadow(tmp_path):
    version = _seed_trend(tmp_path, "real", "shadow-trend")

    formal, = plan_cli(tmp_path, "--as-of", CUTOFF)["plans"]
    simulated, = plan_cli(
        tmp_path, "--as-of", CUTOFF, "--book-id", "shadow-trend", "--simulate",
        "--strategy-version", version, "--price-only",
    )["plans"]

    assert formal["action"] == "WATCH"
    assert formal["candidates"][0]["strategy_version"] == version
    assert "STRATEGY_NOT_ADMITTED" in formal["candidates"][0]["selection_reasons"]
    assert formal["candidates"][0]["target_fraction"] is None
    assert simulated["action"] == "BUY"
    assert simulated["quantity"] == 100
    assert simulated["cash_reserved"] == "1105.01"
    assert simulated["strategy_version"] == version
    assert "PRICE_ONLY_SIMULATION" in simulated["reasons"]["P2"]


def test_two_buys_allocate_one_account_in_registered_order(tmp_path):
    from roll.v3.decision import DecisionData, DecisionRules, SecurityInput, decide

    first, second = "600111.SH", "600362.SH"
    version = "trend-fixture"
    ledger = AccountLedger(tmp_path)
    ledger.initialize("shadow", cash="1100", available_cash="1100", effective_at=CUTOFF, known_at=CUTOFF)
    ledger.set_risk_budget(
        "shadow", budget_id="one-lot", effective_at=CUTOFF, known_at=CUTOFF, cash_reserve="0",
        max_total_exposure="1", max_symbol_exposure="1", max_industry_exposure="1",
    )
    account = ledger.snapshot("shadow", as_of=CUTOFF)
    security = SecurityInput(
        close="10", trading_status="trading", industry="industrial-metals",
        signals={version: {"status": "ready", "signal": "long", "target_fraction": "1"}},
    )
    entry = {
        "strategy": {"version": version, "scope": {"symbols": [first, second]}},
        "simulation_eligible": True, "status": "frozen",
    }
    rules = DecisionRules(simulated=True, strategy_versions=(version,), allow_price_only=True)
    dossier = {
        "version": "published-fixture", "review_status": "published",
        "fundamental_gate": "unknown", "thesis_status": "watch",
        "invalidation_triggers": [{"id": "financial-flag", "effect": "block_new_risk"}],
    }

    def plans(symbols):
        data = DecisionData(CUTOFF, "2026-11-30", "fixture", {symbol: security for symbol in symbols})
        return decide(data, account, account.risk_budget, {symbol: dossier for symbol in symbols},
                      {symbol: [entry] for symbol in symbols}, rules)

    direct = plans((first, second))
    assert [plan.as_dict() for plan in direct] == [plan.as_dict() for plan in plans((second, first))]
    assert [(plan.symbol, plan.action, plan.quantity) for plan in direct] == [
        (first, "BUY", 100), (second, "WATCH", 0),
    ]
    assert str(sum(plan.cash_reserved for plan in direct)) == "1005.01"
    assert direct[1].reasons["P4"] == ["SHARED_CASH_OR_RISK_BELOW_MINIMUM_ORDER"]
    assert "TRIGGER_UNKNOWN:financial-flag" in direct[0].reasons["P2"]


def test_expired_research_and_suspended_risk_exit_are_explicit(tmp_path):
    from roll.v3.account import PositionLot
    from roll.v3.decision import DecisionData, SecurityInput, decide

    ledger = AccountLedger(tmp_path)
    ledger.initialize(
        "real", cash="0", available_cash="0", effective_at=CUTOFF, known_at=CUTOFF,
        lots=(PositionLot("initial", SYMBOL, 100, known_sellable=100),),
    )
    account = ledger.snapshot("real", as_of=CUTOFF)
    data = DecisionData(CUTOFF, "2026-11-30", "fixture", {
        SYMBOL: SecurityInput(close="10", trading_status="suspended"),
    })
    published = {"version": "risk-fixture", "review_status": "published",
                 "fundamental_gate": "fail", "thesis_status": "broken"}
    expired, = decide(data, account, None, {SYMBOL: {
        **published, "valid_until": CUTOFF,
    }}, {})
    assert expired.action == "WATCH"
    assert expired.reasons["P2"] == ["DOSSIER_EXPIRED"]
    active, = decide(data, account, None, {SYMBOL: {
        **published, "valid_until": "2026-11-30T16:00:00+08:00",
    }}, {})
    assert active.action == "RISK_EXIT_PENDING"
    assert active.quantity == 0
    assert "SUSPENDED_AT_CUTOFF" in active.reasons["P0"]


def test_simulated_plan_requires_a_book_initialized_for_simulation(tmp_path, monkeypatch):
    import io
    import json

    import pytest

    from roll.v3.cli import run

    def call(*args, payload=None):
        if payload is not None:
            monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        return run(args, data_dir=tmp_path)

    baseline = {"cash": "2200", "effective_at": CUTOFF, "known_at": CUTOFF}
    call("account", "init", "--book-id", "broker1", payload=baseline)
    with pytest.raises(ValueError, match="独立.*账本"):
        call("plan", "--book-id", "broker1", "--as-of", CUTOFF, "--simulate")

    call("account", "init", "--book-id", "exercise", payload={**baseline, "simulated": True})
    simulated, = call("plan", "--book-id", "exercise", "--as-of", CUTOFF, "--simulate")["plans"]
    assert simulated["simulated"] is True
    with pytest.raises(ValueError, match="真实.*账本"):
        call("plan", "--book-id", "exercise", "--as-of", CUTOFF)


def test_drawdown_limits_two_candidates_once_for_each_held_or_reserved_share(tmp_path):
    from dataclasses import replace
    from decimal import Decimal
    from roll.v3.account import PositionLot
    from roll.v3.decision import DecisionData, DecisionRules, PlanReservation, SecurityInput, decide

    copper, bank = SYMBOL, "600036.SH"
    ledger = AccountLedger(tmp_path)
    ledger.initialize("real", cash=95000, available_cash=95000, effective_at=CUTOFF, known_at=CUTOFF,
                      lots=[PositionLot("held", copper, 300, known_sellable=300)])
    ledger.set_risk_budget("real", budget_id="drawdown", cash_reserve=0, max_total_exposure=1,
                           max_symbol_exposure=1, max_industry_exposure=1, effective_at=CUTOFF, known_at=CUTOFF,
                           max_drawdown_amount=5000, max_drawdown_fraction="0.04")
    account = ledger.snapshot("real", as_of=CUTOFF)
    terms = {"version": "v1", "review_status": "published", "fundamental_gate": "pass",
             "thesis_status": "intact", "stop_price": "6", "strategy_whitelist": ["entry"]}
    entry = {"strategy": {"version": "entry", "scope": {"symbols": [copper, bank]}},
             "status": "admitted", "production_eligible": True}
    data = DecisionData(CUTOFF, "2026-11-30", "fixture", {symbol: SecurityInput(
        close=10, industry=industry, trading_status="trading", signals={"entry": {"status": "ready",
        "target_fraction": fraction}}) for symbol, industry, fraction in [(copper, "有色", ".041"), (bank, "银行", ".011")]})
    rules = DecisionRules(drawdown_basis={"peak": Decimal(100000), "baseline_at": CUTOFF, "used": Decimal(2000)})
    docs = {copper: terms, bank: {**terms, "stop_price": 4.1}}
    def plans(shared, limits=rules, dossiers=docs, snapshot=account):
        return {p.symbol: p for p in decide(data, snapshot, snapshot.risk_budget, dossiers,
                {copper: [entry], bank: [entry]}, limits, allocate_shared=shared)}
    independent = plans(False)
    assert [p.quantity for p in independent.values()] == [100, 100]
    risk = independent[bank].comparison["drawdown"]
    assert risk["limit"] == 4000 and risk["remaining"] == 800
    assert risk["holding_losses"] == {copper: 1200}
    assert risk["candidate_loss"] == 590 and risk["estimated_fees"] == Decimal("5.01")
    combined = plans(True)
    assert combined[bank].quantity == 100 and combined[copper].quantity == 0
    assert "回撤" in "".join(combined[copper].reasons["P1"])
    pending = replace(rules, reservations=(PlanReservation(bank, Decimal("1005.01"), 100),))
    assert plans(False, pending)[copper].comparison["drawdown"]["pending_loss"] == Decimal("595.01")
    assert plans(False, pending)[copper].action == "WATCH"
    for budget, expected in [(replace(account.risk_budget, max_drawdown_fraction=None), 5000),
                             (replace(account.risk_budget, max_drawdown_amount=None), 4000)]:
        assert plans(False, snapshot=replace(account, risk_budget=budget))[bank].comparison["drawdown"]["limit"] == expected
    exhausted = plans(False, replace(rules, drawdown_basis={"peak": 100000, "used": 5000}))[bank]
    assert exhausted.action == "WATCH" and "回撤额度已用尽" in "".join(exhausted.reasons["P1"])
    missing = plans(False, replace(rules, drawdown_basis={}))[bank]
    assert missing.action == "WATCH" and "估值" in "".join(missing.reasons["P1"])
    exit_docs = {**docs, copper: {**terms, "thesis_status": "broken", "stop_price": None}}
    blocked = plans(False, dossiers=exit_docs)
    assert blocked[copper].action == "SELL" and blocked[copper].quantity == 300
    assert blocked[bank].action == "WATCH" and "止损" in "".join(blocked[bank].reasons["P1"])


def test_subjective_entry_endpoints_share_budget_and_include_existing_shares(tmp_path):
    from decimal import Decimal
    from roll.v3.account import PositionLot
    from roll.v3.decision import DecisionData, DecisionRules, SecurityInput, decide

    ledger = AccountLedger(tmp_path)
    ledger.initialize("real", cash=99000, available_cash=99000, effective_at=CUTOFF, known_at=CUTOFF,
                      lots=[PositionLot("held", SYMBOL, 100, known_sellable=100)])
    ledger.set_risk_budget("real", budget_id="limits", effective_at=CUTOFF, known_at=CUTOFF, cash_reserve=0,
                           max_total_exposure=1, max_symbol_exposure=".5", max_industry_exposure=1)
    account = ledger.snapshot("real", as_of=CUTOFF)
    dossier = {"version": "v1", "review_status": "published", "fundamental_gate": "pass", "thesis_status": "intact"}
    terms = {"entry_low": 9, "entry_high": 10, "target_fraction": ".04", "max_shares": 300, "stop_loss": 7,
             "take_profit": 12, "valid_until": "2026-12-15T15:00:00+08:00",
             "invalidation": {"field": "thesis_status", "operator": "==", "value": "broken", "action": "exit"}}
    def plan(price, **changes):
        version = {"version": "manual-v1", "terms": {**terms, **changes}, "confirmed_by": "作者"}
        data = DecisionData(CUTOFF, "2026-11-30", "snapshot", {
            SYMBOL: SecurityInput(close=price, industry="有色", trading_status="trading")})
        result, = decide(data, account, account.risk_budget, {SYMBOL: dossier}, {},
                         DecisionRules(subjective_plans={SYMBOL: version}))
        return result

    for price in (9, 10):
        p = plan(price)
        assert (p.action, p.quantity, p.target_quantity) == ("BUY", 200, 300)
        assert p.limit_price == Decimal(price)
        assert p.subjective_plan["version"] == "manual-v1"
        assert p.candidates[0]["source"] == "主观预案" and p.candidates[0]["validation"] == "人工设定"
        assert p.strategy_version is None
    assert plan(10, max_shares=500).quantity == 300
    assert plan(10, max_shares=100).quantity == 0
    assert plan(11).action == "WATCH"


def test_subjective_price_exits_keep_restricted_shares_and_do_not_need_rule_admission(tmp_path):
    from roll.v3.account import PositionLot
    from roll.v3.decision import DecisionData, DecisionRules, SecurityInput, decide

    ledger = AccountLedger(tmp_path)
    ledger.initialize("real", cash=10000, available_cash=10000, effective_at=CUTOFF, known_at=CUTOFF,
                      lots=[PositionLot("held", SYMBOL, 300, known_sellable=100)])
    account = ledger.snapshot("real", as_of=CUTOFF)
    dossier = {"review_status": "published", "version": "d1", "fundamental_gate": "pass", "thesis_status": "intact"}
    def evaluate(close, **changes):
        plan = {"version": "v1", "terms": {"entry_low": 8, "entry_high": 11, "max_shares": 1000,
                "stop_loss": 7, "take_profit": 12, "valid_until": CUTOFF,
                "invalidation": {"field": "thesis_status", "operator": "==", "value": "broken", "action": "exit"},
                "strategy_version": "non-admitted", **changes}}
        data = DecisionData(CUTOFF, "2026-11-30", "snapshot", {
            SYMBOL: SecurityInput(close=close, industry="有色", trading_status="trading")})
        result, = decide(data, account, None, {SYMBOL: dossier}, {}, DecisionRules(subjective_plans={SYMBOL: plan}))
        return result

    for price, reason in [(7, "预案硬止损触发"), (12, "预案止盈触发")]:
        p = evaluate(price)
        assert (p.action, p.quantity, p.target_quantity) == ("SELL", 100, 0)
        assert p.reasons["P4"][:2] == ["PARTIAL_RISK_EXIT", reason]
        assert p.candidates[0]["strategy_version"] == "non-admitted"
        assert any("准入" in r for r in p.candidates[0]["selection_reasons"])
    assert evaluate(10).action == "WATCH" and evaluate(10).comparison["holding_exits"]
    unknown = evaluate(10, invalidation={"field": "unknown_feature", "operator": "==", "value": True, "action": "exit"})
    assert "预案失效条件待核：unknown_feature" in unknown.reasons["P2"]
    dossier["thesis_status"] = "broken"
    assert evaluate(10).reasons["P4"][0] == "PARTIAL_RISK_EXIT"


def test_subjective_http_compare_confirmation_and_linked_rule_exclusion(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from roll.v3.web import create_app
    from datetime import datetime
    from roll.v3 import storage
    from test_v3_decision_flow import publish

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(CUTOFF).astimezone(tz)

    monkeypatch.setattr(storage, "datetime", Clock)

    rule = _seed_trend(tmp_path, "real")
    # The dossier has independently published facts; the referenced rule remains frozen.
    publish(tmp_path, "manual-basis", "intact", extra=f"strategy_whitelist: [{rule}]")
    base = "/api/account/real/subjective-plans/" + SYMBOL
    terms = dict(entry_low=11, entry_high=11, max_shares=100, stop_loss=9, take_profit=15,
                 valid_until="2099-01-01", invalidation=dict(field="thesis_status", operator="==",
                 value="broken", action="exit"))
    with TestClient(create_app(tmp_path)) as client:
        body = dict(terms=terms, previous_version=None)
        response = client.post(base + "/preview", json=body)
        assert response.is_success, response.text
        preview = response.json()
        assert preview["before"]["action"] == "WATCH" and preview["after"]["quantity"] == 100
        assert preview["after"]["account_snapshot_id"] == preview["before"]["account_snapshot_id"]
        assert client.put(base + "/draft", json=body).is_success
        version = client.post(base + "/confirm", json={**body, "confirmed_by": "作者"}).json()["version"]
        assert client.put(base + "/association", json={"associated": True}).is_success
        plans = "/api/plans/compare"
        payload = {"symbols": [SYMBOL]}
        current, = client.post(plans, json=payload).json()["plans"]
        assert current["quantity"] == 100 and current["subjective_plan"]["version"] == version
        body.update(terms={**terms, "strategy_version": rule}, previous_version=version)
        assert client.put(base + "/draft", json=body).is_success
        assert client.post(base + "/confirm", json={**body, "confirmed_by": "作者"}).is_success
        linked, = client.post(plans, json=payload).json()["plans"]
        assert linked["action"] == "WATCH"
        assert "STRATEGY_NOT_ADMITTED" in linked["candidates"][0]["selection_reasons"]

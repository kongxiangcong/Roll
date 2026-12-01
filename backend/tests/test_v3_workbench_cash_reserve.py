from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import expect

from roll.v3 import development_replay, experiment, web
from roll.v3.account import AccountLedger, PositionLot
from roll.v3.market import append_observations
from roll.v3.research_pipeline import ResearchService
from roll.v3.web import create_app
from test_v3_decision_flow import clock, publish
from test_v3_workbench_decision_flow import SYMBOL, admit
from workbench_browser import workbench_browser


def test_cash_reserve_recheck_offline(tmp_path, clock, monkeypatch, offline_host):
    admit(tmp_path)
    calls = dict(research=0, executor=0, outbound=0, backtest=0)

    def forbidden(kind):
        def fail(*args, **kwargs):
            calls[kind] += 1
            raise AssertionError(f"预算重算调用了 {kind}")
        return fail

    monkeypatch.setattr(ResearchService, "run", forbidden("research"))
    monkeypatch.setattr(web, "prepare_development", forbidden("backtest"))
    monkeypatch.setattr(experiment, "run_experiment", forbidden("backtest"))
    monkeypatch.setattr(development_replay, "calculate_development", forbidden("backtest"))
    app = create_app(tmp_path, research_executor=forbidden("executor"), scenario_executor=forbidden("executor"),
                     transport=httpx.MockTransport(forbidden("outbound")))
    with workbench_browser(app) as (page, api):
        page.goto("http://roll.test/#decision/" + SYMBOL)
        page.get_by_role("button", name="研究发布后重核").click()
        expect(page.get_by_role("region", name="已落账修订")).to_contain_text("已落账首版")
        before, = api.get("/api/plans").json()
        assert before["quantity"] == 100 and before["comparison"]["confirmable"]
        original = api.get("/api/account").json()
        assert Decimal(original["cash"]) == 2200 and Decimal(original["risk_budget"]["cash_reserve"]) == 0

        clock[0] = "2026-11-27T16:02:00+08:00"
        other, = api.post("/api/plans/recheck", json={"symbols": ["600150.SH"]}).json()["plans"]
        assert other["snapshot_id"] != before["snapshot_id"]
        page.goto("http://roll.test/#overview")
        page.get_by_role("button", name="调整现金预留或风险预算").click()
        field = page.get_by_role("spinbutton", name="现金预留（元）")
        expect(field).to_have_value("0")
        clock[0] = "2026-11-27T16:05:00+08:00"
        page.route("**/*", lambda route: route.fallback() if route.request.url.startswith("http://roll.test/")
                   else forbidden("outbound")())
        field.fill("1500")
        with page.expect_response(lambda r: r.url.endswith("/cash-reserve")) as saved:
            page.get_by_role("button", name="保存预算并重算").click()
        changed = {p["symbol"]: p for p in saved.value.json()["decision"]["plans"]}
        assert set(changed) == {SYMBOL, other["symbol"]}
        other_card = page.get_by_role("region", name="已落账修订").filter(has_text=other["plan_id"])
        expect(other_card).to_contain_text(changed[other["symbol"]]["plan_id"])
        expect(other_card.get_by_role("row", name="股数").get_by_role("cell")).to_have_text(["0", "0"])
        revision = page.get_by_role("region", name="已落账修订").filter(has_text=before["plan_id"])
        expect(revision).to_contain_text("研究约束未变")
        after = next(p for p in api.get("/api/plans").json() if p["symbol"] == SYMBOL)
        assert after["replaces_plan_id"] == before["plan_id"]
        expect(revision).to_contain_text(before["plan_id"] + " → " + after["plan_id"])
        expect(revision).to_contain_text("现金预留 · 0 → 1500")
        expect(revision.get_by_role("row", name="股数").get_by_role("cell")).to_have_text(["100", "0"])
        expect(page.get_by_role("button", name="确认 " + SYMBOL)).to_be_disabled()
        new = api.get("/api/plans/" + after["plan_id"]).json()
        assert new["quantity"] == 0 and not new["comparison"]["confirmable"]
        assert new["revision_comparison"]["budget_changes"] == {"cash_reserve": {"previous": "0", "current": "1500"}}
        assert new["book_id"] == original["book_id"] and new["revision_comparison"]["research_changes"] == {}
        assert new["snapshot_id"] == before["snapshot_id"] and new["dossier_version"] == before["dossier_version"]
        assert api.get("/api/plans/" + before["plan_id"]).json()["quantity"] == 100
        account = api.get("/api/account").json()
        assert account["cash"] == original["cash"] and account["available_cash"] == original["available_cash"]
        assert account["lots"] == original["lots"] and Decimal(account["risk_budget"]["cash_reserve"]) == 1500
    assert calls == dict(research=0, executor=0, outbound=0, backtest=0)
    assert offline_host == []


def test_budget_revision_preserves_confirmed_plan_and_rechecks_other_candidates(tmp_path, clock):
    admit(tmp_path)
    with TestClient(create_app(tmp_path)) as api:
        comparison = {"symbols": [SYMBOL, "600150.SH"], "confirm_symbols": [SYMBOL]}
        confirmed = api.post("/api/plans/confirm", json=comparison).json()["confirmed"][0]
        prior = {p["symbol"]: p for p in api.get("/api/plans").json()}
        clock[0] = "2026-11-27T16:05:00+08:00"
        change = {"symbol": SYMBOL, "budget_id": "fixture-budget", "cash_reserve": "1500"}
        response = api.post("/api/account/real/cash-reserve", json=change)
        assert response.status_code == 200
        assert response.json()["decision"]["current_executable_versions"][SYMBOL] == confirmed["plan_id"]
        active = {p["symbol"]: p for p in api.get("/api/plans").json()}
        assert active[SYMBOL]["plan_id"] == confirmed["plan_id"]
        assert active["600150.SH"]["replaces_plan_id"] == prior["600150.SH"]["plan_id"]
        assert active["600150.SH"]["account_constraints"]["cash_reserve"] == "1500"
        stale = api.post("/api/account/real/cash-reserve", json={**change, "cash_reserve": "1700"})
        assert stale.is_client_error
        assert api.get("/api/account").json()["risk_budget"]["cash_reserve"] == "1500"

@pytest.mark.parametrize("terms", [
    {"max_drawdown_amount": "0"},
    {"scheduled_outflows": [{"outflow_id": "rent", "purpose": "房租", "due_date": "2026-12-01", "amount": "2150"}]},
])
def test_allocation_budget_rechecks_confirmed_unsubmitted_buy(tmp_path, clock, terms):
    admit(tmp_path)
    with TestClient(create_app(tmp_path)) as api:
        original, = api.post("/api/plans/confirm", json={"symbols": [SYMBOL], "confirm_symbols": [SYMBOL]}).json()["confirmed"]
        clock[0] = "2026-11-27T16:05:00+08:00"
        change = {"symbol": SYMBOL, "budget_id": "fixture-budget", "cash_reserve": "0", **terms}
        result = api.post("/api/account/real/cash-reserve", json=change)
        assert result.is_success, result.text
        decision = result.json()["decision"]
        revision, = decision["plans"]
        assert revision["replaces_plan_id"] == original["plan_id"]
        assert revision["quantity"] == 0 and SYMBOL not in decision["current_executable_versions"]


@pytest.mark.parametrize("ordered", [0, 100])
def test_budget_recheck_replaces_local_sell_reservation_and_keeps_broker_order(tmp_path, clock, ordered):
    now = clock[0]
    ledger = AccountLedger(tmp_path)
    ledger.initialize("real", cash="100", effective_at=now, known_at=now,
                      lots=[PositionLot("held", SYMBOL, 300, known_sellable=300)])
    ledger.set_risk_budget("real", budget_id="old", effective_at=now, known_at=now, cash_reserve=0,
                           max_total_exposure=1, max_symbol_exposure=1, max_industry_exposure=1)
    publish(tmp_path, "exit", "broken")
    append_observations(tmp_path, [dict(series="daily_bar", symbol=SYMBOL, trade_date="2026-11-27",
        source="fixture", received_at=now, payload={"close": "10", "trading_status": "trading"})])
    with TestClient(create_app(tmp_path)) as api:
        old, = api.post("/api/plans/recheck", json={"symbols": [SYMBOL]}).json()["plans"]
        assert (old["action"], old["quantity"]) == ("SELL", 300)
        if ordered:
            order = api.post("/api/account/real/orders", json={"plan_id": old["plan_id"], "order_id": "broker",
                "event_id": "pending", "effective_at": now, "status": "pending", "order_quantity": ordered})
            assert order.is_success, order.text
        response = api.post("/api/account/real/cash-reserve",
                            json={"symbol": SYMBOL, "budget_id": "old", "cash_reserve": "50"})
        revised, = response.json()["decision"]["plans"]
        assert (revised["action"], revised["quantity"]) == ("SELL", 300 - ordered)


def test_overview_drawer_without_receivables(tmp_path, clock):
    admit(tmp_path)
    with workbench_browser(create_app(tmp_path)) as (page, _):
        page.goto("http://roll.test/#overview")
        page.get_by_role("button", name="明细", exact=True).click()
        drawer = page.locator("#drawer-body")
        expect(drawer).to_contain_text("持仓批次")
        expect(drawer).not_to_contain_text("在途分红与送股")
        expect(drawer).not_to_contain_text("null", timeout=1000)


def test_personal_budget_can_be_reviewed_after_reopening(tmp_path, clock):
    admit(tmp_path)
    with workbench_browser(create_app(tmp_path)) as (page, api):
        page.goto("http://roll.test/#decision/" + SYMBOL + "/budget")
        page.get_by_role("button", name="添加刚性支出").click(timeout=2500)
        page.get_by_label("支出用途").fill("房租")
        page.get_by_label("到期日").fill("2026-12-01")
        page.get_by_label("支出金额（元）").fill("800")
        page.get_by_label("每月新增资金参考（元）").fill("500")
        page.get_by_label("回撤金额上限（元）").fill("200")
        with page.expect_response(lambda r: r.url.endswith("/cash-reserve")) as response:
            page.get_by_role("button", name="保存预算并重算").click()
        assert response.value.ok, response.value.text()
        page.reload()
        expect(page.get_by_label("支出用途")).to_have_value("房租")
        expect(page.get_by_label("每月新增资金参考（元）")).to_have_value("500")
        expect(page.get_by_label("回撤金额上限（元）")).to_have_value("200")
        expect(page.get_by_role("region", name="可分配现金明细")).to_contain_text("800")
        page.get_by_text("登记实际出入金", exact=True).click()
        page.get_by_label("出入金流水标识").fill("rent-partial")
        page.get_by_label("实际发生时间").fill(page.evaluate("""iso => {
            const date = new Date(iso);
            date.setMinutes(date.getMinutes() - date.getTimezoneOffset());
            return date.toISOString().slice(0, 16);
        }""", clock[0]))
        page.get_by_label("实际出入金额（出金填负数）").fill("-300")
        page.get_by_label("变动后券商可用现金").fill("1900")
        page.get_by_label("关联刚性支出").select_option(label="房租")
        with page.expect_response(lambda r: r.url.endswith("/cash")) as paid:
            page.get_by_role("button", name="确认实际出入金").click()
        assert paid.value.ok, paid.value.text()
        expect(page.get_by_role("region", name="可分配现金明细")).to_contain_text("未付 ¥500")


def test_scheduled_payment_keeps_allocatable_cash_and_corrections_reopen_balance(tmp_path, clock):
    from roll.v3.storage import database
    from roll.v3.strategy import _append_event
    from roll.v3.market import utc_timestamp
    from test_v3_plan import _seed_trend

    now = clock[0]
    version = _seed_trend(tmp_path)
    with database(tmp_path, write=True) as db:
        _append_event(db, version, "admitted", utc_timestamp(now), {"forward_signoff_id": "fixture"})
    publish(tmp_path, "entry", "intact", extra=f"strategy_whitelist: [{version}]")
    ledger = AccountLedger(tmp_path)
    ledger.initialize("real", cash=50000, available_cash=50000, effective_at=now, known_at=now)
    ledger.set_risk_budget("real", budget_id="base", cash_reserve=10000, max_total_exposure=1,
                           max_symbol_exposure=1, max_industry_exposure=1, effective_at=now, known_at=now)
    with TestClient(create_app(tmp_path)) as api:
        terms = {"symbol": SYMBOL, "budget_id": "base", "cash_reserve": "10000", "monthly_contribution": "12000",
                 "scheduled_outflows": [{"outflow_id": "rent", "purpose": "房租", "amount": "8000",
                                         "due_date": "2026-11-01"}]}
        saved = api.post("/api/account/real/cash-reserve", json=terms)
        assert saved.is_success, saved.text
        def summary():
            return api.get("/api/overview", params={"as_of": now, "include_watchlist": False}).json()["account_summary"]
        confirmed, = api.post("/api/plans/confirm", json={"symbols": [SYMBOL], "confirm_symbols": [SYMBOL]}).json()["confirmed"]
        pending = {"plan_id": confirmed["plan_id"], "event_id": "broker-pending", "order_id": "broker-order",
                   "status": "pending", "max_amount": "2000", "order_quantity": 100, "effective_at": now}
        assert api.post("/api/account/real/orders", json=pending).is_success
        assert api.post("/api/account/real/release", json={"plan_id": confirmed["plan_id"],
                        "event_id": "release-local", "effective_at": now}).is_success
        assert Decimal(summary()["net_commitment"]) == 2000
        assert Decimal(summary()["cash_available_to_allocate"]) == 30000
        payment = {"event_id": "paid", "effective_at": now, "outflow_id": "rent", "delta": "-3000"}
        for _ in range(2):
            assert api.post("/api/account/real/cash", json=payment).is_success
        partial = summary()
        assert Decimal(partial["cash_available_to_allocate"]) == 30000
        assert Decimal(partial["unpaid_outflows"]) == 5000
        assert Decimal(partial["reserve_total"]) == 15000
        correction = {"event_id": "amended", "target_event_id": "paid", "replacement": {"delta": "-8000"}, "known_at": now}
        response = api.post("/api/account/real/corrections", json=correction)
        assert response.is_success, response.text
        assert Decimal(summary()["unpaid_outflows"]) == 0
        assert Decimal(summary()["cash_available_to_allocate"]) == 30000
        deposit = {"event_id": "salary", "effective_at": now, "delta": "12000"}
        for _ in range(2):
            assert api.post("/api/account/real/cash", json=deposit).is_success
        assert Decimal(summary()["cash_available_to_allocate"]) == 42000
        assert [e["event_id"] for e in summary()["cash_contributions"]] == ["salary"]
        prior_snapshot = api.get("/api/account").json()["snapshot_id"]
        changed = {**terms, "budget_id": saved.json()["budget_id"], "monthly_contribution": "50000",
                   "scheduled_outflows": [{**terms["scheduled_outflows"][0], "due_date": "2027-01-01", "amount": "8500"}]}
        amended = api.post("/api/account/real/cash-reserve", json=changed)
        assert amended.is_success, amended.text
        assert Decimal(summary()["unpaid_outflows"]) == 500
        cancelled = api.post("/api/account/real/cash-reserve", json={**changed,
                             "budget_id": amended.json()["budget_id"], "scheduled_outflows": []})
        assert cancelled.is_success, cancelled.text
        assert Decimal(summary()["cash_available_to_allocate"]) == 42000
        assert api.get("/api/account", params={"snapshot_id": prior_snapshot}).json()["risk_budget"]["monthly_contribution"] == "12000"


def test_two_opportunities_spend_shared_drawdown_only_on_confirmation(tmp_path, clock):
    from roll.v3 import strategy
    from roll.v3.research import ResearchDossiers
    from roll.v3.storage import database
    from roll.v3.market import utc_timestamp
    from test_v3_plan import _seed_trend

    bank = "600036.SH"
    now = clock[0]
    ledger = AccountLedger(tmp_path)
    ledger.initialize("real", cash=50000, available_cash=50000, effective_at=now, known_at=now)
    ledger.set_risk_budget("real", budget_id="cap", cash_reserve=0, max_total_exposure=1,
                           max_symbol_exposure=1, max_industry_exposure=1, effective_at=now, known_at=now,
                           max_drawdown_amount=700)
    first = _seed_trend(tmp_path)
    second = strategy.StrategyRegistry(tmp_path).freeze_default(
        symbol=bank, fast=1, slow=2, frozen_at="2026-11-26T15:05:00+08:00",
    )["strategy"]["version"]
    with database(tmp_path, write=True) as db:
        for version in (first, second):
            strategy._append_event(db, version, "admitted", utc_timestamp(now), {"forward_signoff_id": "fixture"})
    template = publish(tmp_path, "copper", "intact", extra=f"strategy_whitelist: [{first}]\nstop_price: 5")
    dossiers = ResearchDossiers(tmp_path)
    dossiers.import_draft(bank, template["markdown"].replace(first, second), version="bank")
    dossiers.publish(bank, "bank", "演练研究者")
    append_observations(tmp_path, [{"series": "daily_bar", "symbol": bank, "trade_date": day, "source": "fixture",
        "available_at": day + "T15:05:00+08:00", "received_at": day + "T15:05:00+08:00",
        "payload": {"close": price, "pre_close": "10", "prior_close": "10", "trading_status": "trading"}}
        for day, price in [("2026-11-26", "10"), ("2026-11-27", "11")]])
    with TestClient(create_app(tmp_path)) as api:
        both = {"symbols": [SYMBOL, bank]}
        offered = api.post("/api/plans/compare", json=both).json()["plans"]
        assert [(p["quantity"], Decimal(p["comparison"]["drawdown"]["candidate_loss"])) for p in offered] == [(100, 600)] * 2
        refused = api.post("/api/plans/confirm", json={**both, "confirm_symbols": both["symbols"]})
        assert refused.is_client_error and "回撤" in refused.json()["detail"]
        assert api.get("/api/plans").json() == []
        confirmed = api.post("/api/plans/confirm", json={**both, "confirm_symbols": [bank]}).json()
        assert confirmed["confirmed"][0]["quantity"] == 100
        remaining, = confirmed["plans"]
        assert remaining["symbol"] == SYMBOL and remaining["quantity"] == 0
        assert Decimal(remaining["comparison"]["drawdown"]["pending_loss"]) == Decimal("605.01")


def test_home_reserve_before_first_plan(tmp_path, clock):
    ledger = AccountLedger(tmp_path)
    now = clock[0]
    ledger.initialize("real", cash="2200", available_cash="2200", effective_at=now, known_at=now)
    ledger.set_risk_budget("real", budget_id="first", effective_at=now, known_at=now, cash_reserve=0,
                           max_total_exposure=1, max_symbol_exposure="0.5", max_industry_exposure=1)
    with TestClient(create_app(tmp_path)) as api:
        change = {"cash_reserve": "500", "budget_id": "first"}
        saved = api.post("/api/account/real/cash-reserve", json=change)
        assert saved.is_success, saved.text
        assert saved.json()["decision"]["plans"] == []
        account = api.get("/api/overview").json()["account_summary"]
        assert Decimal(account["cash_available_to_allocate"]) == 1700
        assert Decimal(account["risk_budget"]["max_symbol_exposure"]) == Decimal("0.5")
        assert account["risk_budget"]["budget_id"] == saved.json()["budget_id"]
        assert api.post("/api/account/real/cash-reserve", json=change).is_client_error

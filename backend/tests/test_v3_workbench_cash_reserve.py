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

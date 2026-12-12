"""Keep evidence, candidate plans, actual commitments and stale revisions distinct."""
import pytest
from fastapi.testclient import TestClient

from roll.v3.overview import build_overview
from roll.v3.plan import PlanLedger, generate_plans
from roll.v3.plan_display import decision_display, display_plans
from roll.v3.web import create_app
from test_v3_commitments import BOOK, CLOSE, FILL_AT, _fill, _plan
from test_v3_decision_flow import clock
from test_v3_plan import CUTOFF, SYMBOL, _seed_trend


def test_statuses_come_from_exact_codes_and_never_guess_unknowns():
    reason = {"P0": ["CLOSE_UNAVAILABLE"], "P1": ["RISK_BUDGET_WITHIN_LIMITS"],
              "P2": ["TRIGGER_UNKNOWN:coverage"], "P3": ["candidate:v1:STRATEGY_NOT_ADMITTED"],
              "P4": ["SELL_BLOCKED_P0", "FUTURE_LIMIT_ABILITY"]}
    display = decision_display(dict(action="WATCH", reasons=reason))
    assert "收盘价" in display["summary"]
    gates = display["gates"]
    assert [(gate["status"], gate["direction"]) for row in gates.values() for gate in row] == [
        ("blocked", "both"), ("pass", "buy"), ("blocked", "buy"), ("blocked", "strategy"),
        ("blocked", "sell"), ("unknown", "unknown")]
    assert decision_display(dict(action="SELL", quantity=100, reasons=reason))["summary"] == "计划卖出 100 股"


def test_overview_uses_one_plan_per_book_and_target_session_and_preview_cannot_publish(tmp_path, clock):
    _seed_trend(tmp_path, "real")
    old, = generate_plans(tmp_path, symbols=[SYMBOL])["plans"]
    with TestClient(create_app(tmp_path)) as api:
        raw = api.get("/api/plans").json()
        decorated, = api.get("/api/plans", params={"display": True}).json()
        assert decorated["display"]["current"] and "display" not in raw[0]
        assert decorated["display"]["gates"]["P1"][0]["status"] == "pass"
        overview = api.get("/api/overview").json()
        row = next(row for row in overview["watchlist"] if row["symbol"] == SYMBOL)
        assert row["latest_plan"]["summary"] == decorated["display"]["summary"]
        assert "触及资金" not in row["latest_plan"]["summary"]
        assert overview["target_session"] == old["session"]
        preview = api.post("/api/plans/preview?display=true", json={"symbols": [SYMBOL]}).json()
        assert preview["plans"][0]["display"]["status"] == "preview"
        assert not preview["plans"][0]["display"]["current"]
        assert api.get("/api/plans").json() == raw
        clock[0] = CLOSE
        expired = api.get("/api/overview").json()
        assert expired["target_session"] == "2026-12-01"
        row = next(row for row in expired["watchlist"] if row["symbol"] == SYMBOL)
        assert row["latest_plan"] is None and row["plan_status"] == "expired"
        assert expired["last_account_fact_at"] == overview["last_account_fact_at"]
        assert api.get("/api/plans").json() == raw
        with pytest.raises(ValueError, match="账本"):
            display_plans(tmp_path, raw, book_id="other", as_of=CUTOFF)


def test_overview_and_screen_trial_do_not_store_snapshots(tmp_path, clock):
    from roll.v3.storage import database

    _seed_trend(tmp_path, "real")
    generate_plans(tmp_path, symbols=[SYMBOL])
    def state():
        with database(tmp_path) as db:
            return [db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0] for table in
                    ("account_snapshot", "data_snapshot", "plan_revision", "plan_reservation", "trade_log")]
    with TestClient(create_app(tmp_path)) as api:
        before = state()
        api.get("/api/overview", params={"as_of":CLOSE}).raise_for_status()
        trial = api.post("/api/plans/preview?display=true", json={"symbols":[SYMBOL], "as_of":str(CLOSE)})
        assert trial.json()["temporary_inputs"]
        assert state() == before


def test_expired_plan_does_not_hide_partial_pending_order(tmp_path, monkeypatch):
    plan = _plan(tmp_path, monkeypatch)
    ledger = PlanLedger(tmp_path)
    ledger.record_order(BOOK, plan_id=plan["plan_id"], event_id="submitted",
                        order_id="test-01", status="pending", effective_at=FILL_AT, known_at=FILL_AT)
    _fill(tmp_path, monkeypatch, plan["plan_id"], broker_order_id="test-01")
    view = build_overview(tmp_path, book_id=BOOK, as_of=CLOSE)
    pending, = view["pending_orders"]
    assert pending["plan_id"] == plan["plan_id"] and pending["remaining_quantity"] == 60
    row = next(row for row in view["watchlist"] if row["symbol"] == SYMBOL)
    assert row["latest_plan"] is None and "委托" in row["next_step"]
    assert build_overview(tmp_path, book_id="real", as_of=CLOSE)["pending_orders"] == []


def test_browser_switches_stock_and_separates_trial_from_registered_plan(tmp_path, clock):
    from playwright.sync_api import expect
    from workbench_browser import workbench_browser
    _seed_trend(tmp_path, "real")
    old, = generate_plans(tmp_path, symbols=[SYMBOL])["plans"]
    with workbench_browser(create_app(tmp_path)) as (page, api):
        api.post("/api/watchlist", json={"symbol": "600150.SH"}).raise_for_status()
        page.set_default_timeout(5000)
        page.goto("http://roll.test/#overview")
        page.get_by_role("region", name="我的票").get_by_role("button", name="中国船舶").click()
        expect(page.get_by_role("region", name="本期判断")).to_have_attribute("data-symbol", "600150.SH")
        page.get_by_role("navigation", name="主导航").get_by_text("研究与决策").click()
        expect(page.get_by_role("region", name="600150.SH 持仓研究")).to_be_visible()
        page.goto("http://roll.test/#decision/" + SYMBOL)
        current = page.locator('details[data-plan-id="' + old["plan_id"] + '"]')
        expect(current).to_be_visible()
        page.get_by_role("button", name="只读复核").click()
        expect(page.get_by_role("region", name="试算结果")).to_contain_text("试算 · 未生效")
        expect(current).to_be_visible()
        assert [p["plan_id"] for p in api.get("/api/plans").json()] == [old["plan_id"]]
        clock[0] = CLOSE
        page.reload()
        expect(page.get_by_text("本期无有效计划")).to_be_visible()
        expect(current).to_be_hidden()
        expect(page.locator(".prior-plans")).to_contain_text("已过期")


def test_mobile_review_buttons_preserve_plan_and_reopen_both_reports(tmp_path, clock):
    from playwright.sync_api import expect
    from workbench_browser import workbench_browser
    _seed_trend(tmp_path, "real")
    generate_plans(tmp_path, symbols=[SYMBOL])
    with workbench_browser(create_app(tmp_path)) as (page, api):
        original = api.get("/api/plans").json()
        page.set_default_timeout(5000)
        page.set_viewport_size(dict(width=390, height=790))
        page.goto("http://roll.test/#overview")
        card = page.get_by_role("region", name=SYMBOL + " 持仓研究")
        for label, period in (("收盘核对", "daily"), ("本周复盘", "weekly")):
            with page.expect_response(lambda r: "/review?book_id=" in r.url) as response:
                card.get_by_role("button", name=label).click()
            assert response.value.ok, response.value.text()
            assert response.value.json()["period"] == period
            expect(card.get_by_role("button", name=label)).to_be_enabled()
        page.reload()
        for title in ("日报", "周报"):
            card.locator("summary").filter(has_text=title + " · ").click()
        assert page.evaluate("document.body.scrollWidth <= innerWidth")
        assert api.get("/api/plans").json() == original

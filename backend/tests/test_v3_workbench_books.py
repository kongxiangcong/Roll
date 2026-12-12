from fastapi.testclient import TestClient

from roll.v3.account import AccountLedger
from roll.v3.web import create_app
from test_v3_decision_flow import clock
from test_v3_plan import _seed_trend
from test_v3_review import DECISION, SYMBOL


def test_books_list_returns_defaults_and_initialized_roles(tmp_path):
    ledger = AccountLedger(tmp_path)
    with TestClient(create_app(tmp_path)) as api:
        response = api.get("/api/books")
        assert response.status_code == 200
        assert response.json() == [
            {"book_id": "real", "simulated": False, "initialized": False},
            {"book_id": "m0a-example", "simulated": True, "initialized": False},
        ]
        for book, simulated in [("review:shadow:123", True), ("paper", True), ("m0a-example", False), ("alpha", False)]:
            ledger.initialize(book, cash="1000", effective_at=DECISION, known_at=DECISION, simulated=simulated)
        assert api.get("/api/books").json() == [
            {"book_id": "real", "simulated": False, "initialized": False},
            {"book_id": "m0a-example", "simulated": False, "initialized": True},
            {"book_id": "alpha", "simulated": False, "initialized": True},
            {"book_id": "paper", "simulated": True, "initialized": True},
        ]


def test_overview_reports_role_and_decision_checks_the_same_baseline(tmp_path, clock):
    _seed_trend(tmp_path, "paper")
    with TestClient(create_app(tmp_path)) as api:
        for book, simulated in [("paper", True), ("real", False), ("m0a-example", True)]:
            overview = api.get("/api/overview", params={"book_id": book}).json()
            assert overview["account_summary"]["simulated"] is simulated
        comparison = {"book_id": "paper", "symbols": [SYMBOL]}
        assert api.post("/api/plans/compare", json={**comparison, "simulated": False}).status_code == 400
        assert api.post("/api/plans/compare", json={**comparison, "simulated": True}).status_code == 200


def test_browser_restores_the_selected_book(tmp_path, clock):
    from playwright.sync_api import expect
    from workbench_browser import workbench_browser

    _seed_trend(tmp_path, "paper")
    with workbench_browser(create_app(tmp_path)) as (page, _):
        page.goto("http://roll.test/#overview")
        selector = page.get_by_role("combobox", name="账户账本")
        selector.select_option(label="paper（模拟）", timeout=3000)
        page.reload()
        expect(selector).to_have_value("paper")
        expect(page.get_by_text("paper（模拟）", exact=True).last).to_be_visible()
        page.evaluate("sessionStorage.setItem('roll:bookId', 'missing')")
        page.reload()
        expect(selector).to_have_value("real")


def test_rehearsal_plan_reserves_cash_until_released_in_browser(tmp_path, clock):
    from datetime import datetime
    from decimal import Decimal
    from playwright.sync_api import expect
    from roll.v3.market import append_observations
    from test_v3_workbench_decision_flow import admit
    from workbench_browser import workbench_browser

    book = "m0a-example"
    admit(tmp_path)
    ledger = AccountLedger(tmp_path)
    ledger.initialize(book, cash="2200", available_cash="2200", effective_at=DECISION, known_at=DECISION, simulated=True)
    ledger.set_risk_budget(book, budget_id="rehearsal", cash_reserve=0, max_total_exposure=1,
                           max_symbol_exposure=1, max_industry_exposure=1, effective_at=DECISION, known_at=DECISION)
    append_observations(tmp_path, [dict(series="industry_membership", symbol=SYMBOL, trade_date=DECISION[:10],
        available_at=DECISION, received_at=DECISION, source="fixture",
        payload={"index_symbol": "801050.SI", "effective_start": DECISION[:10]})])
    with workbench_browser(create_app(tmp_path)) as (page, api):
        page.clock.set_fixed_time(datetime.fromisoformat(DECISION))
        page.goto("http://roll.test/#overview")
        selector = page.get_by_role("combobox", name="账户账本")
        selector.select_option(label="演练账本")
        funds = page.locator(".kpi").filter(has_text="可投入").locator(".kpi-value")
        expect(funds).to_have_text("¥2,200")
        page.reload()
        expect(selector).to_have_value(book)
        expect(funds).to_have_text("¥2,200")
        page.goto("http://roll.test/#decision/" + SYMBOL)
        with page.expect_response(lambda res: res.url.endswith("/plans/compare")) as comparison:
            page.get_by_role("button", name="独立试算").click()
        assert comparison.value.ok, comparison.value.text()
        page.get_by_role("button", name="确认 " + SYMBOL).click()
        expect(page.get_by_role("button", name="撤销计划", exact=True)).to_be_visible()
        page.get_by_role("link", name="今日").click()
        expect(funds).not_to_have_text("¥2,200")
        reserved = funds.inner_text()
        assert Decimal(reserved.removeprefix("¥").replace(",", "")) < 2200
        page.reload()
        expect(funds).to_have_text(reserved)
        comparisons = []
        page.on("request", lambda req: comparisons.append(req.url) if req.url.endswith("/plans/compare") else None)
        page.goto("http://roll.test/#decision/" + SYMBOL)
        expect(page.get_by_text(SYMBOL + " · 已确认", exact=True)).to_be_visible()
        with page.expect_response(lambda res: res.url.endswith("/account/m0a-example/release")) as release:
            page.get_by_role("button", name="撤销计划", exact=True).click()
        assert release.value.status == 200
        expect(page.get_by_role("status").filter(has_text="已撤销计划")).to_be_visible()
        expect(page.get_by_role("button", name="撤销计划", exact=True)).to_have_count(0)
        assert comparisons == []
        page.get_by_role("link", name="今日").click()
        expect(funds).to_have_text("¥2,200")
        assert api.get("/api/plans", params={"book_id": "real"}).json() == []


def test_overview_and_comparison_list_only_current_confirmed_buys(tmp_path, clock):
    from test_v3_workbench_decision_flow import admit

    admit(tmp_path)
    with TestClient(create_app(tmp_path)) as api:
        request = {"book_id": "real", "symbols": [SYMBOL]}
        confirmed = api.post("/api/plans/confirm", json={**request, "confirm_symbols": [SYMBOL]})
        confirmed.raise_for_status()
        plan_id = confirmed.json()["confirmed"][0]["plan_id"]

        def check(expected):
            overview = api.get("/api/overview", params={"include_watchlist": False})
            assert overview.json()["confirmed_buys"] == expected
            assert api.post("/api/plans/compare", json=request).json()["confirmed_buys"] == expected

        check({SYMBOL: plan_id})
        assert api.get("/api/overview", params={"book_id": "m0a-example"}).json()["confirmed_buys"] == {}
        clock[0] = "2026-11-30T16:00:00+08:00"
        check({})
        clock[0] = DECISION
        api.post("/api/account/real/orders", json={"plan_id": plan_id, "order_id": "broker-order",
                 "event_id": "pending", "status": "pending", "effective_at": DECISION}).raise_for_status()
        api.post("/api/account/real/release", json={"plan_id": plan_id, "event_id": "undo",
                                                    "effective_at": DECISION}).raise_for_status()
        check({})


def test_overview_after_calendar_coverage(tmp_path):
    AccountLedger(tmp_path).initialize("real", cash="5000", effective_at=DECISION, known_at=DECISION)
    with TestClient(create_app(tmp_path)) as api:
        overview = api.get("/api/overview", params={"as_of": "2027-01-05T16:00:00+08:00"})
        overview.raise_for_status()
        assert overview.json()["account_summary"]["cash"] == 5000
        assert overview.json()["confirmed_buys"] == {}


def test_overview_keeps_the_confirmation_visible_at_the_requested_time(tmp_path, clock):
    from test_v3_workbench_decision_flow import admit

    admit(tmp_path)
    with TestClient(create_app(tmp_path)) as api:
        request = {"symbols": [SYMBOL], "confirm_symbols": [SYMBOL]}
        first, = api.post("/api/plans/confirm", json=request).json()["confirmed"]
        clock[0] = "2026-11-27T16:02:00+08:00"
        api.post("/api/account/real/release", json={"plan_id": first["plan_id"], "event_id": "undo",
                                                     "effective_at": clock[0]}).raise_for_status()
        clock[0] = "2026-11-27T16:03:00+08:00"
        second, = api.post("/api/plans/confirm", json=request).json()["confirmed"]
        assert second["plan_id"] != first["plan_id"]
        for cutoff, expected in [(DECISION, {SYMBOL: first["plan_id"]}), ("2026-11-27T16:02:00+08:00", {}),
                                 (clock[0], {SYMBOL: second["plan_id"]})]:
            assert api.get("/api/overview", params={"as_of": cutoff}).json()["confirmed_buys"] == expected


def test_first_budget_adjustment_rechecks_the_simulated_book(tmp_path, clock):
    _seed_trend(tmp_path, "paper")
    with TestClient(create_app(tmp_path)) as api:
        response = api.post("/api/account/paper/cash-reserve",
                            json={"symbol": SYMBOL, "budget_id": "fixture-budget", "cash_reserve": "500"})
        assert response.is_success, response.text
        plan, = response.json()["decision"]["plans"]
        assert plan["book_id"] == "paper" and plan["simulated"]


def test_switching_books_retires_the_previous_confirmation_while_loading(tmp_path, clock):
    from datetime import datetime
    from playwright.sync_api import expect
    from test_v3_workbench_decision_flow import admit
    from workbench_browser import workbench_browser

    admit(tmp_path)
    with workbench_browser(create_app(tmp_path)) as (page, api):
        page.clock.set_fixed_time(datetime.fromisoformat(DECISION))
        plan, = api.post("/api/plans/confirm", json={"symbols": [SYMBOL], "confirm_symbols": [SYMBOL]}).json()["confirmed"]
        page.goto("http://roll.test/#decision/" + SYMBOL)
        release = page.get_by_role("button", name="撤销计划", exact=True)
        expect(release).to_be_visible()
        pending = []
        page.route("**/api/overview?book_id=m0a-example*", lambda route: pending.append(route))
        page.locator("#book-select").select_option("m0a-example")
        try:
            # Attempt the old action while the newly selected account is still loading.
            if release.is_visible():
                release.click()
                expect(page.get_by_role("status").filter(has_text="已撤销计划")).to_be_visible()
            expect(release).to_have_count(0)
            assert api.get("/api/overview").json()["confirmed_buys"] == {SYMBOL: plan["plan_id"]}
        finally:
            for route in pending:
                route.fallback()


def test_real_baseline_drives_followups_and_forward_mode_for_named_book(tmp_path, clock):
    from playwright.sync_api import expect
    from workbench_browser import workbench_browser

    book = "m0a-example"
    AccountLedger(tmp_path).initialize(book, cash="5000", effective_at=DECISION, known_at=DECISION, simulated=False)
    with workbench_browser(create_app(tmp_path)) as (page, _):
        page.goto("http://roll.test/#decision/" + SYMBOL)
        selector = page.locator("#book-select")
        expect(page.get_by_role("button", name="盘后登记")).to_be_visible()
        with page.expect_request(lambda req: "/followups?" in req.url) as followups:
            selector.select_option(book)
        assert "mode=live" in followups.value.url
        expect(selector.locator("option:checked")).to_have_text("m0a-example（实盘）")
        page.get_by_role("button", name="盘后登记").click()
        expect(page.get_by_label("登记模式", exact=True)).to_have_value("live")

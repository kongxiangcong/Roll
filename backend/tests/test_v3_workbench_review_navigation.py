"""Browser regression for the two decision entry points. Requires Playwright Chromium."""
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

playwright = pytest.importorskip("playwright.sync_api")
ASSETS = Path(__file__).parents[1] / "src/roll/v3/workbench"


def test_registered_and_current_plan_navigation():
    symbol = "600362.SH"
    book = "m0a-example"
    old = dict(symbol=symbol, book_id=book, action="WATCH", session="2026-11-27", quantity=0,
               cash_reserved="0", plan_id="old-version", reasons={"P2": ["登记时的判断"]})
    current = dict(old, plan_id="current-version", reasons={"P2": ["后续活动计划的判断"]})
    registration = dict(book_id=book, decision_date="2026-11-26", plans=[dict(symbol=symbol, real_plan=old)])
    overview = dict(trade_date="2026-11-26", account_summary={"available_cash": 1000}, review_todos=[
        dict(name="江西铜业", symbol=symbol, registration_id="record", label="待结算影子", kind="settle")
    ])
    responses = {
        "/api/books": [{"book_id": "real", "simulated": False, "initialized": False},
                       {"book_id": book, "simulated": True, "initialized": True}],
        "/api/research/results": {"layers": {}, "followups": [], "followup_attempts": [], "history": []},
        "/api/overview": overview, "/api/reviews/record": registration, "/api/plans": [current],
        "/api/reviews": [], f"/api/announcements/{symbol}": [], "/api/watchlist": [], f"/api/strategies/{symbol}": [],
        f"/api/research/{symbol}/followups": [], "/api/market/sync/status": {},
        "/api/market/etf/sync/status": {"status": "idle"},
    }
    requests = []

    def serve(route):
        path = urlsplit(route.request.url).path
        if path.startswith("/api/"):
            requests.append((route.request.method, path))
            if path == "/api/overview" and parse_qs(urlsplit(route.request.url).query)["book_id"] == ["real"]:
                return route.fulfill(json={**overview, "review_todos": []})
            if path == "/api/reviews/missing":
                return route.fulfill(status=400, json={"detail": "复盘登记不存在：missing"})
            return route.fulfill(json=responses[path])
        route.fulfill(path=ASSETS / (path.rsplit("/", 1)[-1] or "index.html"))

    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 420, "height": 320})
        page.route("**/*", serve)
        page.goto("http://roll.test/")
        page.locator("#book-select").select_option(book)
        todo = page.get_by_role("button", name="江西铜业 待结算影子")
        todo.scroll_into_view_if_needed()
        scroll = page.evaluate("window.scrollY")
        todo.click()
        app = page.locator("#app")
        playwright.expect(app).to_contain_text("登记时的判断")
        page.get_by_text("计划条件", exact=True).click()
        assert app.locator("details[data-plan-id]").get_attribute("data-plan-id") == "old-version"
        assert "资金预留\n¥0" in app.inner_text()
        assert "目标交易日 2026-11-27" in app.inner_text()
        assert "复盘日期 2026-11-26" in app.inner_text()
        assert ("GET", "/api/plans") not in requests
        overview["trade_date"] = "2026-11-27"
        page.get_by_role("button", name="返回盘后待办").click()
        playwright.expect(todo).to_be_focused()
        assert page.evaluate("window.scrollY") == scroll
        assert page.locator("#book-select").input_value() == book
        assert page.locator("#trade-date-pill").inner_text() == "2026-11-26"
        assert "¥1,000" in app.inner_text()
        page.goto("http://roll.test/#decision/" + symbol)
        playwright.expect(app).to_contain_text("后续活动计划的判断")
        page.get_by_text("计划条件", exact=True).click()
        assert app.locator("details[data-plan-id]").get_attribute("data-plan-id") == "current-version"
        assert "登记时的判断" not in app.inner_text()
        for route, message in [("missing", "复盘登记不存在"), ("record", "该复盘登记没有标的")]:
            page.goto(f"http://roll.test/#decision/000001.SZ/review/{route}")
            playwright.expect(app).to_contain_text(message)
            assert "current-version" not in app.inner_text()
        assert all(method == "GET" for method, path in requests)
        browser.close()

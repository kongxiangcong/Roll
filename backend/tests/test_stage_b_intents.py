"""Start with a stock symbol and end the workflow at its read-only result."""
from playwright.sync_api import expect

from roll.v3.web import create_app
from test_pipeline_stock import AS_OF, observation
from test_v3_decision_flow import clock
from workbench_browser import workbench_browser


def test_overview_opens_stock_initial_without_account_or_tracking(tmp_path):
    symbol = "000001.SZ"
    row = observation("daily_bar", AS_OF[:10], {"close": 10}, symbol=symbol)
    app = create_app(tmp_path, research_provider=lambda _: {"observations": [row]}, clock=lambda: AS_OF)
    with workbench_browser(app) as (page, client):
        page.goto("http://roll.test/")
        intent = page.get_by_role("region", name="我的票")
        intent.get_by_label("标的代码").fill(symbol, timeout=3500)
        intent.get_by_role("button", name="打开研究").click()
        page.get_by_text("研究档案、历史与交易预案", exact=True).click()
        page.get_by_text("单次研究与独立问答", exact=True).click()
        card = page.get_by_role("region", name="个股研究结果")
        card.get_by_role("button", name="了解这只股票").click()
        expect(card).to_contain_text("依据所属期")
        expect(card).to_contain_text("研究缺口")
        expect(page.get_by_role("button", name="预览并关联方案跟踪")).to_have_count(0)
        assert symbol not in [i["symbol"] for i in client.get("/api/watchlist").json()]
        assert client.get("/api/plans").json() == []


def test_stock_reader_can_decline_an_eligible_plan_preview(tmp_path, clock):
    from test_v3_workbench_decision_flow import admit, SYMBOL

    version = admit(tmp_path)
    app = create_app(tmp_path)
    with workbench_browser(app) as (page, client):
        client.put(f"/api/watchlist/{SYMBOL}/tracking", json={"mode": "observe"}).raise_for_status()
        page.goto(f"http://roll.test/#lab/{SYMBOL}/stock")
        prompts = []
        def decline(dialog):
            prompts.append(dialog.message)
            dialog.dismiss()
        page.on("dialog", decline)
        preview = page.get_by_role("button", name="预览并关联方案跟踪")
        with page.expect_event("dialog", timeout=3500):
            preview.click(timeout=3500)
        selected = page.get_by_label("关联规则策略版本").locator("option:checked")
        expect(selected).to_have_attribute("value", version)
        assert selected.inner_text() in prompts[0]
        assert client.get("/api/watchlist").json()[0]["tracking_mode"] == "observe"
        page.remove_listener("dialog", decline)
        page.on("dialog", lambda dialog: dialog.accept())
        preview.click()
        expect(page.get_by_role("button", name="退回观察")).to_be_visible()
        tracked = client.get("/api/watchlist").json()[0]
        assert (tracked["tracking_mode"], tracked["strategy_version"]) == ("plan", version)

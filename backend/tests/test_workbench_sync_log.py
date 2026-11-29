import re

from playwright.sync_api import expect

from roll.v3.web import create_app
from test_v3_research_pipeline import CUTOFF, index_observation
from workbench_browser import workbench_browser


def test_topbar_can_reopen_individual_sync_checks_after_reload(tmp_path):
    app = create_app(tmp_path, research_provider=lambda _: {"observations": [index_observation()]}, clock=lambda: CUTOFF)
    with workbench_browser(app) as (page, _):
        page.goto("http://roll.test/")
        ids = []
        for _ in range(2):
            with page.expect_response(lambda r: r.url.endswith("/api/research/sync")) as response:
                page.get_by_role("button", name="同步数据", exact=True).click()
            ids.append(response.value.json()["request_id"])
            expect(page.locator('[data-scenario="market_short"]')).to_have_attribute("data-result-id", re.compile("result-"))
        page.reload()
        page.get_by_text("同步记录", exact=True).click(timeout=2500)
        selector = page.get_by_label("选择同步记录")
        expect(selector).to_have_value(ids[1])
        log = page.get_by_role("region", name="逐层检查记录")
        expect(log).to_contain_text("沿用")
        expect(log).to_contain_text("2026-11-20")
        selector.select_option(ids[0])
        expect(log).to_contain_text("首次研究")
        expect(log).to_contain_text("核心依据不足")

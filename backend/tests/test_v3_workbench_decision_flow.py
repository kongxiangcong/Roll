"""Walk the packaged workbench in Chromium against a real isolated FastAPI/SQLite application."""
import json
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from roll.v3.account import AccountLedger, PositionLot
from roll.v3.market import append_observations, utc_timestamp
from roll.v3.plan import generate_plans
from roll.v3.storage import database
from roll.v3.strategy import _append_event
from roll.v3.web import create_app
from test_v3_decision_flow import clock, publish
from test_v3_review import DECISION, SYMBOL, seed_trend
from test_v3_workbench_industry import CAPTURE

pw = pytest.importorskip("playwright.sync_api")


@pytest.fixture
def workbench(tmp_path, clock):
    from roll.v3.research_tasks import offline_executor
    app = create_app(tmp_path, research_executor=offline_executor)
    with TestClient(app) as api, pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        def serve(route):
            url = urlsplit(route.request.url)
            response = api.request(route.request.method, url.path + ("?" + url.query if url.query else ""),
                                   content=route.request.post_data, headers={"content-type": "application/json"})
            route.fulfill(status=response.status_code, body=response.content,
                          content_type=response.headers.get("content-type", "application/json"))
        page.route("http://roll.test/**", serve)
        yield page, api
        browser.close()


def admit(path):
    version = seed_trend(path)
    with database(path, write=True) as db:
        _append_event(db, version, "admitted", utc_timestamp(DECISION), {"forward_signoff_id": "fixture"})
    publish(path, "entry", "intact", extra=f"strategy_whitelist: [{version}]")
    return version


def test_discover_research_preview_upgrade(workbench, tmp_path):
    page, api = workbench
    admit(tmp_path)
    api.delete("/api/watchlist/" + SYMBOL)
    append_observations(tmp_path, [*json.loads(CAPTURE.read_text()), dict(
        series="industry_membership", symbol=SYMBOL, trade_date="2026-11-26", source="fixture",
        available_at=DECISION, received_at=DECISION, payload=dict(index_symbol="801050.SI",
        effective_start="2026-11-26", effective_end="2026-12-01"))])
    page.goto("http://roll.test/#market/industry")
    page.get_by_role("button", name="加入观察池并了解这只股票").click()
    page.get_by_role("button", name="了解这只股票", exact=True).click()
    pw.expect(page.locator(".task-q").first).to_contain_text("初步了解")
    page.get_by_placeholder("研究问题（初研可留空）").fill("深研行业相对表现")
    page.get_by_role("button", name="发起深研", exact=True).click()
    pw.expect(page.locator(".task-q").first).to_contain_text("深研")
    page.goto("http://roll.test/#decision/" + SYMBOL)
    page.on("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="预览并关联方案跟踪").click()
    pw.expect(page.get_by_role("button", name="退回观察")).to_be_visible()
    assert api.get("/api/watchlist").json()[0]["tracking_mode"] == "plan"


def test_followup_levels_persist_after_attempts(workbench, tmp_path):
    page, api = workbench
    admit(tmp_path)
    page.goto("http://roll.test/#decision/" + SYMBOL)
    def follow(question):
        page.get_by_placeholder("公告线索或跟进问题").fill(question)
        page.get_by_role("button", name="发起公告跟进").click()
        pw.expect(page.get_by_text(question, exact=False).last).to_be_visible()
    follow("普通公告待查")
    page.get_by_role("button", name="独立试算").click()
    pw.expect(page.get_by_role("button", name="确认 " + SYMBOL)).to_be_enabled()
    page.get_by_label("待核实权限").select_option("entry_condition")
    page.get_by_label("暂停新增风险").check()
    follow("经营现金流未核实")
    page.reload()
    page.get_by_role("button", name="查看待核实事项").click()
    page.get_by_role("button", name="撤回个人暂停").click()
    page.get_by_role("button", name="独立试算").click()
    pw.expect(page.get_by_role("button", name="确认 " + SYMBOL)).to_be_disabled()
    assert [i["kind"] for i in api.get("/api/conditions/" + SYMBOL).json()].count("entry_condition") == 1
    page.get_by_role("button", name="研究发布后重核").click()
    pw.expect(page.get_by_text("修订 ", exact=False).first).to_contain_text("行情截止")


def test_compare_wait_confirm_and_record_partial_fill(workbench, tmp_path):
    page, api = workbench
    admit(tmp_path)
    page.goto("http://roll.test/#decision/" + SYMBOL)
    page.get_by_label("比较标的").fill(SYMBOL + " 600150.SH")
    page.get_by_role("button", name="独立试算").click()
    for heading in ["账户与仓位", "风险代价", "证据与验证", "预案条款"]:
        pw.expect(page.get_by_text(heading + " ·", exact=False).first).to_be_visible()
    pw.expect(page.get_by_role("button", name="确认 600150.SH")).to_be_disabled()
    page.get_by_role("button", name="今日都不动").click()
    assert not api.get("/api/plans").json()
    page.get_by_role("button", name="独立试算").click()
    page.get_by_role("button", name="确认 " + SYMBOL).click()
    pw.expect(page.get_by_role("status").filter(has_text="已确认").first).to_be_visible()
    confirmed = next(p for p in api.get("/api/plans").json() if p["symbol"] == SYMBOL)
    page.get_by_text("录入委托、成交或撤销确认").click()
    page.get_by_label("录入类型").select_option("BUY")
    page.get_by_label("下单计划版本").fill(confirmed["plan_id"])
    page.get_by_label("券商流水标识").fill("partial")
    page.get_by_label("发生时间").fill(DECISION)
    page.get_by_label("实际股数").fill("40")
    page.get_by_label("成交价", exact=True).fill("11")
    page.get_by_role("button", name="保存账户事实").click()
    pw.expect(page.locator("#toast")).to_contain_text("已登记")
    other = next(p for p in api.get("/api/plans").json() if p["symbol"] != SYMBOL)
    assert "partial" in other["trigger_reason"]


def test_risk_exit_remains_first_after_removal(workbench, tmp_path, clock):
    page, api = workbench
    AccountLedger(tmp_path).initialize("real", cash="0", available_cash="0", effective_at=DECISION,
        known_at=DECISION, lots=[PositionLot("held", SYMBOL, 100, known_sellable=100)])
    publish(tmp_path, "risk", "broken")
    append_observations(tmp_path, [dict(series="daily_bar", symbol=SYMBOL, trade_date="2026-11-27",
        source="fixture", received_at=DECISION, payload={"close": "10", "trading_status": "suspended"})])
    generate_plans(tmp_path)
    api.delete("/api/watchlist/" + SYMBOL)
    clock[0] = "2026-11-30T09:45:00+08:00"
    page.goto("http://roll.test/")
    pw.expect(page.locator("#app > section").first).to_contain_text("待执行风险退出 100 股")
    page.on("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="单独撤销退出目标").click()
    pw.expect(page.get_by_text("暂无待执行风险退出")).to_be_visible()

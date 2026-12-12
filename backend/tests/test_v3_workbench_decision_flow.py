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
    page.get_by_text("研究档案、历史与交易预案", exact=True).click()
    page.get_by_role("link", name="档案与跟踪设置").click()
    summary = page.get_by_text("高级 · 旧版档案任务与原始 Markdown 草稿", exact=True)
    pw.expect(summary).to_be_visible()
    create = page.get_by_role("button", name="新建档案任务", exact=True)
    pw.expect(create).to_be_hidden()
    summary.click()
    create.click()
    pw.expect(page.locator(".task-q").first).to_contain_text("初步了解")
    page.get_by_placeholder("研究问题（初研可留空）").fill("深研行业相对表现")
    page.get_by_role("button", name="发起深研", exact=True).click()
    pw.expect(page.locator(".task-q").first).to_contain_text("深研")
    page.goto("http://roll.test/#decision/" + SYMBOL)
    page.on("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="预览并关联方案跟踪").click()
    pw.expect(page.get_by_role("button", name="退回观察")).to_be_visible()
    assert api.get("/api/watchlist").json()[0]["tracking_mode"] == "plan"


def test_legacy_draft_opens_until_published(workbench, tmp_path):
    page, api = workbench
    admit(tmp_path)
    api.post("/api/research/tasks", json={"symbol": SYMBOL, "basis": "stock-close"}).raise_for_status()
    url = "http://roll.test/#lab/" + SYMBOL + "/research"
    page.goto(url)
    page.get_by_placeholder("确认人").fill("档案研究员", timeout=10000)
    page.get_by_role("button", name="确认发布", exact=True).click()
    pw.expect(page).to_have_url("http://roll.test/#decision/" + SYMBOL)
    page.goto(url)
    pw.expect(page.get_by_text("高级 · 旧版档案任务与原始 Markdown 草稿", exact=True)).to_be_visible()
    pw.expect(page.get_by_role("button", name="新建档案任务")).to_be_hidden()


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
    with page.expect_response(lambda response: response.url.endswith("/plans/recheck")) as rechecked:
        page.get_by_role("button", name="研究发布后重核").click()
    revised, = rechecked.value.json()["plans"]
    receipt = page.locator(f'[data-plan-id="{revised["plan_id"]}"][aria-label="已落账修订"]')
    pw.expect(receipt).to_contain_text("行情截止")


def test_compare_wait_confirm_and_record_partial_fill(workbench, tmp_path):
    page, api = workbench
    admit(tmp_path)
    page.goto("http://roll.test/#decision/" + SYMBOL)
    page.get_by_label("比较标的").fill(SYMBOL + " 600150.SH")
    page.get_by_role("button", name="独立试算").click()
    for heading in ["账户与仓位", "风险代价", "研究状态", "预案条款"]:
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
    page.get_by_label("下单时的计划").select_option(confirmed["plan_id"])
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
    pw.expect(page.locator(".home-todos")).to_contain_text("待执行风险退出 · 100 股")
    page.on("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="单独撤销退出目标").click()
    pw.expect(page.get_by_text("暂无待执行风险退出")).to_be_visible()


def test_strategy_tracking_shows_each_symbols_own_admission(workbench, tmp_path):
    from roll.v3.strategy import StrategyRegistry
    page, api = workbench
    copper = admit(tmp_path)
    bank = "600036.SH"
    page.goto("http://roll.test/#decision/" + SYMBOL)
    eligibility = page.get_by_role("region", name="本票规则策略资格")
    pw.expect(eligibility.locator("[data-strategy]")).to_have_attribute("data-strategy", copper, timeout=2500)
    pw.expect(eligibility).to_contain_text("本票已准入")
    page.on("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="预览并关联方案跟踪").click()
    pw.expect(page.get_by_role("button", name="退回观察")).to_be_visible()
    page.reload()
    pw.expect(eligibility.locator("[data-associated]")).to_have_attribute("data-associated", copper)
    other = StrategyRegistry(tmp_path).freeze_default(symbol=bank, frozen_at=DECISION)["strategy"]["version"]
    api.post("/api/watchlist", json={"symbol": bank})
    page.goto("http://roll.test/#decision/" + bank)
    pw.expect(eligibility.locator("[data-strategy]")).to_have_attribute("data-strategy", other)
    pw.expect(eligibility).to_contain_text("本票未准入")
    pw.expect(eligibility).not_to_contain_text(copper)
    page.get_by_role("button", name="独立试算").click()
    pw.expect(page.get_by_role("region", name=bank + " 规则候选")).to_contain_text("策略未获主动决策准入")
    page.reload()
    pw.expect(eligibility.locator("[data-strategy]")).to_have_attribute("data-strategy", other)


def test_author_reopens_confirms_and_links_subjective_terms(workbench, tmp_path, clock):
    from decimal import Decimal
    from roll.v3.account import AccountLedger
    from roll.v3.market import append_observations

    page, api = workbench
    ledger = AccountLedger(tmp_path)
    ledger.initialize("real", cash=50000, available_cash=50000, effective_at=clock[0], known_at=clock[0])
    ledger.set_risk_budget("real", budget_id="budget", cash_reserve=0, max_total_exposure=1,
                           max_symbol_exposure=1, max_industry_exposure=1,
                           effective_at=clock[0], known_at=clock[0])
    publish(tmp_path, "manual", "intact")
    append_observations(tmp_path, [dict(series="daily_bar", symbol=SYMBOL, trade_date=clock[0][:10],
        received_at=clock[0], source="fixture", payload={"close": "10", "trading_status": "trading"})])
    api.put("/api/watchlist/" + SYMBOL + "/tracking", json={"mode": "observe"}).raise_for_status()
    page.goto("http://roll.test/#decision/" + SYMBOL)
    panel = page.get_by_role("region", name="主观交易预案")
    panel.get_by_text("编辑预案条款", exact=True).click(timeout=2500)
    panel.get_by_label("入场价下限").fill("9")
    panel.get_by_label("入场价上限").fill("10")
    panel.get_by_label("总股数上限").fill("300")
    panel.get_by_label("硬止损价").fill("8")
    panel.get_by_label("止盈价").fill("13")
    panel.get_by_label("失效条件字段").fill("close")
    panel.get_by_label("失效条件阈值").fill("7")
    panel.get_by_label("失效处置").select_option("exit")
    panel.get_by_label("预案有效期截止").fill("2026-12-10T16:00")
    panel.get_by_role("button", name="保存预案草稿").click()
    pw.expect(panel).to_contain_text("草稿已保存")
    page.reload()
    panel.get_by_text("编辑预案条款", exact=True).click()
    pw.expect(panel.get_by_label("总股数上限")).to_have_value("300")
    panel.get_by_role("button", name="预览预案").click()
    pw.expect(panel).to_contain_text("300 股")
    panel.get_by_label("预案确认人").fill("账户持有人")
    panel.get_by_role("button", name="确认预案生效").click()
    pw.expect(panel).to_contain_text("已确认")
    assert api.get("/api/watchlist").json()[0]["tracking_mode"] == "observe"
    assert api.get("/api/plans").json() == []
    panel.get_by_role("button", name="关联此预案并跟踪").click()
    pw.expect(panel).to_contain_text("已关联")
    page.reload()
    panel.get_by_text("编辑预案条款", exact=True).click()
    panel.get_by_label("总股数上限").fill("100")
    panel.get_by_role("button", name="保存预案草稿").click()
    pw.expect(panel).to_contain_text("草稿已保存")
    panel.get_by_role("button", name="预览预案").click()
    pw.expect(panel).to_contain_text("100 股")
    page.get_by_role("button", name="独立试算").click()
    pw.expect(page.get_by_role("button", name="确认 " + SYMBOL)).to_be_enabled()
    with page.expect_response(lambda r: r.url.endswith("/plans/confirm")) as response:
        page.get_by_role("button", name="确认 " + SYMBOL).click()
    plan, = response.value.json()["confirmed"]
    assert plan["quantity"] == 300 and Decimal(plan["limit_price"]) == 10


def test_confirm_then_release_restores_home_allocation(workbench, tmp_path):
    from decimal import Decimal
    from datetime import datetime
    page, api = workbench
    admit(tmp_path)
    page.clock.set_fixed_time(datetime.fromisoformat(DECISION))
    def available():
        return Decimal(api.get("/api/overview").json()["account_summary"]["cash_available_to_allocate"])
    initial = available()
    page.goto("http://roll.test/#decision/" + SYMBOL)
    page.get_by_role("button", name="独立试算").click()
    page.get_by_role("button", name="确认 " + SYMBOL).click()
    undo = page.get_by_role("button", name="撤销计划", exact=True)
    pw.expect(undo).to_be_visible()
    assert available() < initial
    undo.click()
    pw.expect(undo).to_have_count(0)
    assert available() == initial

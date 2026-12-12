"""The fill and the late announcement keep their own immutable references."""
from threading import Event

from playwright.sync_api import expect

from roll.v3.research_scenarios import OfflineExecutor
from roll.v3.web import create_app
from test_v3_decision_flow import clock
from test_v3_review import SYMBOL
from test_v3_workbench_decision_flow import admit
from workbench_browser import workbench_browser


def test_fill_opens_order_time_terms_after_late_publication(tmp_path, clock):
    admit(tmp_path)
    entered, release = Event(), Event()

    def execute(request):
        entered.set()
        assert release.wait(40), "test did not release the announcement"
        return OfflineExecutor()(request)

    app = create_app(tmp_path, scenario_executor=execute, clock=lambda: clock[0])
    with workbench_browser(app) as (page, client):
        page.set_default_timeout(5000)
        page.goto(f"http://roll.test/#decision/{SYMBOL}")
        page.get_by_role("button", name="盘后登记").click()
        page.get_by_role("button", name="预览整本账登记").click()
        page.get_by_role("button", name="确认整本账登记").click()
        expect(page.locator("#toast")).to_contain_text("已登记盘后计划")
        page.locator(".stages a").filter(has_text="复盘").click()
        expect(page.get_by_role("button", name="结算影子")).to_be_visible()
        page.locator(".stages a").filter(has_text="决策与执行").click()
        registration, = client.get("/api/reviews").json()
        review_url = f"/api/reviews/{registration['registration_id']}"
        question = "存货公告是否影响成本核算？"
        page.get_by_placeholder("公告线索或跟进问题").fill(question)
        page.get_by_text("附公开公告材料").click()
        for placeholder, value in [("公告标题", "存货说明"), ("发布来源", "江西铜业"),
                                   ("公开网址或文号", "JX-01"), ("页码或段落", "第2页"),
                                   ("公告原文摘录", "成本核算口径保持一致。")]:
            page.get_by_placeholder(placeholder).fill(value)
        page.get_by_role("button", name="发起公告跟进").click()
        try:
            confirm = page.get_by_role("button", name="确认 " + SYMBOL)
            expect(confirm).to_be_enabled()
            assert entered.wait(3)
            confirm.click()
            expect(page.get_by_role("status").filter(has_text="已确认").first).to_be_visible()
            original, = client.get("/api/plans").json()
            assert (original["action"], original["quantity"], original["confirmation_status"]) == ("BUY", 100, "CONFIRMED")
            clock[0] = "2026-11-30T09:40:00+08:00"
            page.get_by_text("录入委托、成交或撤销确认").click()
            page.get_by_label("录入类型").select_option("BUY")
            page.get_by_label("下单时的计划").select_option(original["plan_id"])
            for label, value in [ ("券商流水标识", "JX-FILL"),
                                 ("发生时间", clock[0]), ("实际股数", str(original["quantity"])),
                                 ("成交价", "11")]:
                page.get_by_label(label, exact=True).fill(value)
            with page.expect_response(lambda reply: reply.request.method == "POST" and reply.url.endswith("/fills")) as saved:
                page.get_by_role("button", name="保存账户事实").click()
            assert saved.value.ok, saved.value.text()
            fill, = client.get(review_url).json()["plans"][0]["actual"]["fills"]
            assert fill["plan_id"] == original["plan_id"]
            assert not client.get(f"/api/announcements/{SYMBOL}").json()[0]["result_id"]
        finally:
            release.set()

        page.locator(".stages a").filter(has_text="复盘").click()
        page.get_by_role("link", name="打开原复盘登记").click()
        item = page.get_by_role("region", name=question)
        item.get_by_role("button", name="打开本次研究结果").click()
        result_id = client.get(f"/api/announcements/{SYMBOL}").json()[0]["result_id"]
        expect(item).to_contain_text(result_id)
        item.get_by_role("button", name="据此起草/更新交易档案约束").click()
        item.get_by_label("草稿名称", exact=True).fill("post-fill")
        item.get_by_label("有效期截止", exact=True).fill("2027-01-15T15:00")
        item.get_by_role("button", name="保存草稿").click()
        expect(item).to_contain_text("草稿已保存")
        assert client.get(f"/api/research/{SYMBOL}/dossiers").json()["version"] == "entry"
        item.get_by_label("确认人", exact=True).fill("值班研究员")
        item.get_by_role("button", name="确认发布").click()
        expect(item).to_contain_text("已发布新版本")
        page.get_by_role("button", name="研究发布后重核").click()
        revision = page.get_by_role("region", name="已落账修订")
        expect(revision).to_have_attribute("data-plan-id", original["plan_id"])
        linked = page.get_by_role("region", name="成交后关联研究")
        expect(linked).to_contain_text("研究已关联")
        new, = client.get("/api/plans").json()
        assert new["plan_id"] == original["plan_id"]
        assert new["revision_comparison"] == original["revision_comparison"]
        page.reload()
        trade = page.get_by_role("region", name="成交 JX-FILL")
        trade.get_by_role("button", name="查看下单时的计划").click()
        historical = trade.get_by_role("region", name="已落账修订")
        expect(historical).to_have_attribute("data-plan-id", original["plan_id"])
        assert client.get("/api/plans/"+original["plan_id"]).json()["dossier_version"] == "entry"
        expect(historical).to_contain_text("2026-12-19T16:00:00.000000+00:00")
        expect(historical.get_by_role("row", name="股数").get_by_role("cell").last).to_have_text("100")
        expect(historical).not_to_contain_text("post-fill")
        ledger = client.get(f"/api/plans/{fill['plan_id']}").json()
        followup, = ledger.pop("followup_research")
        assert followup["source_result_id"] == result_id and followup["dossier_version"] == "post-fill"
        assert ledger == original
        assert client.get(review_url).json()["plans"][0]["actual"]["fills"] == [fill]

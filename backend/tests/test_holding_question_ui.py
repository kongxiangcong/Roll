"""Exercise the actual browser, FastAPI, SQLite and a deterministic research executor."""
import pytest

from test_holding_research import application, STOCK


def test_question_can_be_rechecked_without_retyping_or_writing_a_plan(application):
    pw = pytest.importorskip("playwright.sync_api")
    from workbench_browser import workbench_browser

    with workbench_browser(application) as (page, client):
        page.set_default_timeout(7000)
        page.set_viewport_size({"width": 390, "height": 790})
        client.post("/api/watchlist", json={"symbol": STOCK}).raise_for_status()
        before = client.get("/api/plans").json()
        page.goto(f"http://roll.test/#lab/{STOCK}/question")
        card = page.get_by_role("region", name=STOCK + " 持仓研究")
        field = card.get_by_label("研究问题", exact=True)
        field.fill("船舶订单是否生效")
        card.get_by_role("button", name="研究这只股票").click()
        answer = card.locator(".hq-judgment")
        for text in ["未改变交易计划", "比较持有与留现金", "付款滞后", "等待审批"]:
            pw.expect(answer).to_contain_text(text)
        assert not card.locator("details[open]").count()
        assert page.evaluate("document.body.scrollWidth <= innerWidth")
        pw.expect(field).to_have_value("")
        page.reload()
        with page.expect_request(lambda req: req.url.endswith("/research/ask")) as request:
            card.get_by_role("button", name="复核这次判断").click()
        assert request.value.post_data_json == {"symbol": STOCK, "question": "船舶订单是否生效", "track": True}
        pw.expect(card.get_by_role("button", name="复核这次判断")).to_be_enabled()
        field.fill("只看现金流")
        pw.expect(card.locator(".hq-answer")).to_have_attribute("data-previous", "")
        card.get_by_role("checkbox").check()
        with page.expect_request(lambda req: req.url.endswith("/research/ask")) as followup:
            card.get_by_role("button", name="提交追问").click()
        assert followup.value.post_data_json["track"] is False
        pw.expect(answer).to_contain_text("仅本次")
        assert client.get("/api/research/holdings/" + STOCK).json()["answer"]["question"] == "船舶订单是否生效"
        assert client.get("/api/plans").json() == before


def test_web_leads_are_separate_from_citations_and_hidden_by_default(application):
    pw = pytest.importorskip("playwright.sync_api")
    from workbench_browser import workbench_browser

    payload = dict(track=True, question="交付是什么时候", result_id="fixture", as_of="2026-12-11T16:00:00+08:00",
                   headline="交付节奏待验证", effectiveness={"summary":"观察未到期"},
                   assessment=dict(stance="hold", horizon="两个季度", alternatives="与留现金比较",
                       counterargument="预付款可能延迟", decision_change="尚无新增正式订单",
                       thesis_breaker="合同生效条件撤回", next_check="下次经营公告", evidence_refs=["doc"]),
                   findings=[], hypotheses=[], gaps=[],
                   citations={"doc":dict(title="来源原文", locator="https://example.org/test.pdf")},
                   web_leads=[dict(title="传闻线索", url="https://example.org/story", status="unverified"),
                              dict(title="来源原文", url="https://example.org/test.pdf", status="verified")])
    with workbench_browser(application) as (page, _):
        page.route("**/api/research/holdings/*", lambda route: route.fulfill(json={"answer":payload}))
        page.goto(f"http://roll.test/#lab/{STOCK}/question")
        card = page.get_by_role("region", name=STOCK + " 持仓研究")
        for text in ("合同生效条件撤回", "尚无新增正式订单", "观察未到期"):
            pw.expect(card.get_by_text(text, exact=False).first).to_be_visible()
        pw.expect(card.get_by_text("传闻线索")).to_be_hidden()
        card.get_by_text("估值、计算与原始依据", exact=True).click()
        pw.expect(card.get_by_role("link", name="来源原文")).to_be_visible()
        unverified = card.get_by_role("region", name="待核网页线索")
        pw.expect(unverified).to_contain_text("传闻线索")
        pw.expect(unverified).not_to_contain_text("来源原文")

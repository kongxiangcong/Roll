"""New investor path with real UI and local services, deterministic research."""
import pytest

from test_holding_research import STOCK, application


def test_name_to_adopted_and_retry_without_duplicate_research(application):
    expect = pytest.importorskip("playwright.sync_api").expect
    from workbench_browser import workbench_browser
    with workbench_browser(application) as (page, api):
        page.set_default_timeout(9000)
        page.set_viewport_size(dict(width=375,height=790))
        submitted = []
        page.on("request", lambda req: submitted.append(req) if req.url.endswith("/research/ask") else None)
        page.route("**/api/research/inquiries/*",lambda r:r.fulfill(status=503,json={"detail":"暂不可用"}),times=1)
        page.goto("http://roll.test/")
        page.get_by_label("标的代码或名称").fill("中国船舶")
        page.get_by_role("button", name="加入并研究").click()
        expect(page).to_have_url("http://roll.test/#lab/"+STOCK+"/question")
        card=page.locator(".holding-question")
        expect(card).to_contain_text("连接中断")
        card.get_by_role("button", name="采纳并跟踪").click()
        expect(card.locator(".journey-path [aria-current]")).to_contain_text("跟踪与复核")
        page.get_by_text("← 今日",exact=True).click()
        expect(page.locator(".journey-board")).to_contain_text("1 跟踪中")
        page.get_by_label("标的代码或名称").fill("600150")
        page.get_by_role("button",name="加入并研究").click()
        expect(card.get_by_role("button", name="停止跟踪")).to_be_enabled()
        assert len(submitted)==1
        card.get_by_label("研究问题").fill("仅追问回款")
        card.get_by_role("checkbox").check()
        card.get_by_role("button",name="提交追问").click()
        expect(card.locator(".hq-judgment")).to_contain_text("仅本次")
        expect(card.get_by_role("button",name="停止跟踪")).to_be_enabled()
        card.get_by_role("checkbox").uncheck()
        expect(card.locator(".hq-judgment")).to_contain_text("主线研究")
        card.get_by_role("button",name="停止跟踪").click()
        expect(card.get_by_role("button",name="采纳并跟踪")).to_be_enabled()
        assert page.evaluate("document.body.scrollWidth<=innerWidth")
        assert api.get("/api/plans").json()==[]
        assert len(submitted)==2
        page.get_by_text("← 今日",exact=True).click()
        expect(page.locator('[data-journey-symbol="600150.SH"]')).to_have_text("已停用")
        expect(page.locator(".journey-board")).to_be_hidden()


def test_observe_only_does_not_run_research_or_overwrite_name(application):
    expect = pytest.importorskip("playwright.sync_api").expect
    from workbench_browser import workbench_browser
    with workbench_browser(application) as (page, api):
        page.set_default_timeout(7000)
        page.goto("http://roll.test/#market/watchlist")
        page.get_by_label("新增自选股").fill("船舶")
        page.get_by_role("button",name="仅观察").click()
        candidate=page.locator(".journey-options button").first
        expect(candidate).to_contain_text(STOCK)
        assert STOCK not in [w["symbol"] for w in api.get("/api/watchlist").json()]
        candidate.click()
        expect(page.get_by_label("标的详情").locator(".holding-question")).to_have_attribute("aria-label", STOCK+" 持仓研究")
        assert not api.get("/api/research/holdings/"+STOCK).json()["answer"]
        api.post("/api/watchlist",json=dict(symbol=STOCK,name="自定义名称")).raise_for_status()
        page.get_by_label("新增自选股").fill(STOCK)
        page.get_by_role("button",name="仅观察").click()
        expect(page.get_by_label("标的详情")).to_contain_text("自定义名称")
        assert api.get("/api/research/journey").json()["items"]==[]


def test_new_workbench_question_uses_codex_but_preserves_saved_offline(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from roll.v3.research_pipeline import ResearchService
    from roll.v3.web import create_app

    monkeypatch.setenv("ROLL_ENV","production")
    calls=[]
    def capture(service, symbol, question, **kwargs):
        bound=service._bound_service("LIVE_RUN")
        calls.append(bound.executor.model_id)
        return {"attempt_id":"probe","status":"pending"}
    monkeypatch.setattr(ResearchService,"ask",capture)
    settings="/api/settings/research-harness"
    with TestClient(create_app(tmp_path)) as api:
        assert api.get(settings).json()["selected"]=="offline"
        assert api.post("/api/research/ask",json={"symbol":STOCK}).is_success
        assert calls==["gpt-6.3-astra"]
        assert api.post(settings,json={"name":"offline"}).json()["stock_question"]=="offline"
        assert api.post("/api/research/ask",json={"symbol":STOCK}).status_code==400
        assert len(calls)==1
        api.post(settings,json={"name":None}).raise_for_status()
        (tmp_path/"research-harnesses.toml").write_text('default = "deepseek"')
        assert api.get(settings).json()["stock_question"]=="deepseek"


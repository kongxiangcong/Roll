"""Isolated browser checks of research, explicit adoption and resuming an inquiry."""
import pytest

from test_holding_research import STOCK, application

path = "/api/research/holdings/" + STOCK


def test_opt_in_recheck_and_stop_are_bound_to_the_research_result(application):
    expect = pytest.importorskip("playwright.sync_api").expect
    from workbench_browser import workbench_browser

    with workbench_browser(application) as (page, client):
        page.set_default_timeout(9000)
        page.set_viewport_size({"width": 390, "height": 790})
        client.post("/api/watchlist", json={"symbol": STOCK}).raise_for_status()
        plans = client.get("/api/plans").json()
        page.goto(f"http://roll.test/#lab/{STOCK}/question")
        page.evaluate("""() => {
          window.changes = [];
          window.addEventListener("journey-changed", e => window.changes.push(e.detail));
        }""")
        card = page.get_by_role("region", name=STOCK + " 持仓研究")

        def button(name):
            return card.get_by_role("button", name=name, exact=True)

        with page.expect_request("**/api/research/ask") as request:
            button("研究这只股票").click()
        question = request.value.post_data_json["question"]
        assert all(word in question for word in ("值得占用资金", "估值", "反证", "信号"))
        expect(button("采纳并跟踪")).to_be_enabled()
        assert client.get(path).json()["adoption"] is None
        for text in ("服务运行", "15:30", "16:00", "不会发布交易计划"):
            expect(card.locator(".hq-schedule")).to_contain_text(text)
        button("采纳并跟踪").click()
        expect(button("停止跟踪")).to_be_enabled()
        first = client.get(path).json()
        assert first["adoption"]["result_id"] == first["answer"]["result_id"]
        assert first["adoption"]["active"]
        button("复核这次判断").click()
        expect(button("采纳新判断并跟踪")).to_be_enabled()
        expect(card.locator(".hq-schedule")).to_contain_text("自动复盘已暂停")
        assert client.get(path).json()["adoption"] == first["adoption"]
        button("采纳新判断并跟踪").click()
        expect(card.locator(".hq-schedule")).to_contain_text("已采纳")
        updated = client.get(path).json()
        assert updated["answer"]["result_id"] != first["answer"]["result_id"]
        assert updated["adoption"]["result_id"] == updated["answer"]["result_id"]
        button("停止跟踪").click()
        expect(button("采纳并跟踪")).to_be_enabled()
        assert not client.get(path).json()["adoption"]["active"]
        assert client.get("/api/plans").json() == plans
        assert page.evaluate("changes.filter(x => x.symbol === '600150.SH' && x.book === 'real').length") == 3
        assert page.evaluate("document.body.scrollWidth <= innerWidth")


def test_auto_start_resumes_pending_receipt_and_never_overwrites_saved_answer(application):
    expect = pytest.importorskip("playwright.sync_api").expect
    from workbench_browser import workbench_browser

    with workbench_browser(application) as (page, client):
        page.set_default_timeout(9000)
        client.post("/api/watchlist", json={"symbol": STOCK}).raise_for_status()
        # Explicitly mount with the launch flag, independently of navigation intent.
        page.route("http://roll.test/card", lambda r: r.fulfill(content_type="text/html", body="""
          <!doctype html><meta charset="utf-8"><link rel="stylesheet" href="/assets/workbench.css">
          <link rel="stylesheet" href="/assets/holding-question.css">
          <body><script type="module">
            import {holdingQuestion} from "/assets/holding-question.js";
            async function api(path, {method,body}={}) {
              const response = await fetch(path,{method,body:JSON.stringify(body),
                headers:{"Content-Type":"application/json"}});
              return response.json();
            }
            document.body.append(holdingQuestion({api,symbol:"600150.SH",book:"real",autoStart:true}));
          </script></body>"""))
        requests = []
        page.on("request", lambda req: requests.append(req) if req.url.endswith("/research/ask") else None)
        page.route("**/api/research/inquiries/*", lambda r: r.fulfill(json={"status": "running"}))
        page.goto("http://roll.test/card")
        expect(page.locator(".holding-question")).to_contain_text("正在核对资料")
        assert len(requests) == 1
        page.unroute("**/api/research/inquiries/*")
        with page.expect_request("**/api/research/inquiries/*"):
            page.reload()
        button = page.get_by_role("button", name="采纳并跟踪")
        expect(button).to_be_enabled()
        page.reload()
        expect(button).to_be_enabled()
        assert len(requests) == 1
        assert client.get(path).json()["adoption"] is None
        current = client.get(path).json()
        current["answer"]["adoptable"] = False
        page.route("**/api/research/holdings/*", lambda r: r.fulfill(json=current))
        page.reload()
        expect(page.locator(".hq-schedule")).to_contain_text("仅供参考")
        expect(button).to_be_hidden()
        page.unroute("**/api/research/holdings/*")
        assert len(requests) == 1
        field = page.get_by_label("研究问题")
        field.fill("只看现金流")
        page.get_by_role("checkbox").check()
        page.get_by_role("button", name="提交追问").click()
        expect(page.locator(".hq-judgment")).to_contain_text("仅本次")
        expect(button).to_be_hidden()

        # A pre-question research report can be read in the archive. It cannot
        # block a user's explicit first request for a capital decision.
        legacy = {"answer": {"track": True, "result_id": "legacy", "headline": "旧版研究摘要"}}
        page.route("**/api/research/holdings/*", lambda r: r.fulfill(json=legacy), times=2)
        page.goto(f"http://roll.test/#lab/{STOCK}/question")
        expect(page.locator(".hq-intro")).to_contain_text("旧研究未给出资金取舍")
        expect(page.locator(".hq-judgment")).to_have_count(0)
        expect(button).to_be_hidden()
        assert len(requests) == 2
        with page.expect_request("**/api/research/ask") as first:
            page.goto("http://roll.test/card")
        assert "值得占用资金" in first.value.post_data_json["question"]
        expect(button).to_be_enabled()
        assert len(requests) == 3

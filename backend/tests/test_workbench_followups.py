"""Independent questions and resumable attempts through the workbench."""
import re
from threading import Event

from fastapi.testclient import TestClient
from playwright.sync_api import expect

from roll.v3.research_scenarios import OfflineExecutor
from roll.v3.web import create_app
from test_pipeline_stock import AS_OF, STOCK, observation
from test_v3_workbench_stock_card import read, submit
from workbench_browser import workbench_browser


def test_stock_question_persists_with_citations_and_leaves_canonical_chain_intact(tmp_path):
    price = [100]
    engine = OfflineExecutor()
    contexts = []

    def execute(request):
        public = request["public_input"]
        reply = engine(request)
        if public["thread_kind"] == "adhoc":
            contexts.append(public["canonical_context"])
            reply["headline"] = "截至本期，只有收盘价可以核对。"
        return reply

    now = [AS_OF]
    app = create_app(tmp_path, clock=lambda: now[0], scenario_executor=execute, research_provider=lambda _:
                     {"observations": [observation("daily_bar", AS_OF[:10], {"close": price[0]})]})
    with TestClient(app) as client:
        original = submit(client)
        active = read(client)["active_hypotheses"]
        answer = submit(client, question="有哪些读数？")
        question, = read(client)["followups"]
        assert question["public_input"]["question"] == "有哪些读数？"
        assert question["result_id"] == answer and question["parent_result_id"] is None
        assert question["payload"]["headline"] == "离线模板 · 截至本期，只有收盘价可以核对。"
        cite = question["payload"]["findings"][0]["evidence_refs"][0]
        assert question["citations"][cite]["date"] == AS_OF[:10]
        assert contexts[0][0]["result_id"] == original
        assert read(client)["active_hypotheses"] == active
        assert read(client)["layers"]["stock_initial"]["current"]["result_id"] == original
        assert read(client, target_id="000001.SZ")["followups"] == []
        assert read(client, purpose="RECONSTRUCTED_RESEARCH")["followups"] == []
        now[0] = "2026-12-01T21:00:00+08:00"
        price[0] = 102
        submit(client)
        assert read(client)["layers"]["stock_initial"]["current"]["parent_result_id"] == original


def test_market_and_stock_answers_remain_on_their_own_pages(tmp_path):
    from test_v3_research_pipeline import index_observation

    engine = OfflineExecutor()
    release = Event()
    started = Event()

    def execute(request):
        public = request["public_input"]
        if public["target_id"] == STOCK:
            started.set()
            assert release.wait(15)
        reply = engine(request)
        reply["headline"] = "本次核对了" + public["target_id"] + "的行情"
        return reply

    def provide(request):
        row = index_observation() if request["target_type"] == "market" else observation(
            "daily_bar", AS_OF[:10], {"close": 21})
        return {"observations": [row]}

    app = create_app(tmp_path, research_provider=provide, scenario_executor=execute, clock=lambda: AS_OF)
    with workbench_browser(app) as (page, client):
        page.goto("http://roll.test/#overview")
        question = page.get_by_label("可选追问")
        answers = page.get_by_role("region", name="独立问答")
        question.fill("当日指数表现？", timeout=2000)
        page.get_by_role("button", name="提交追问").click()
        expect(answers).to_contain_text("本次核对了CN的行情")
        expect(answers).to_contain_text("当日指数表现？")
        expect(answers).to_contain_text("index file#300")
        expect(answers).to_contain_text("2026-11-20")
        page.goto("http://roll.test/#market/etf")
        page.get_by_text("市场研判与追问", exact=True).click()
        expect(answers).to_contain_text("本次核对了CN的行情")

        other = "000001.SZ"
        for symbol in (STOCK, other):
            client.post("/api/watchlist", json={"symbol": symbol}).raise_for_status()
        other_head = submit(client, target_id=other)
        base = "http://roll.test/#market/watchlist/"
        page.goto(base + STOCK)
        page.get_by_text("研究档案、历史与交易预案", exact=True).click()
        expect(page.get_by_role("region", name="个股研究结果")).to_be_visible()
        card = page.get_by_role("region", name="个股研究结果")
        answers = card.get_by_role("region", name="独立问答")
        card.get_by_label("可选追问").fill("收盘读数？")
        try:
            card.get_by_role("button", name="提交追问").click()
            assert started.wait(2)
            held = []
            page.route("**/api/research/attempts/*", lambda route: held.append(route))
            with page.expect_request(lambda req: "/api/research/attempts/" in req.url):
                page.reload()
                page.get_by_text("研究档案、历史与交易预案", exact=True).click()
                expect(answers).to_contain_text("收盘读数？")
            page.goto(base + other)
            expect(page.locator(".stock-card")).to_have_attribute("data-symbol", other)
            page.get_by_text("研究档案、历史与交易预案", exact=True).click()
            expect(card).to_have_attribute("data-result-id", other_head)
            release.set()
            route, = held
            path = route.request.url.removeprefix("http://roll.test")
            from test_workbench_research_recovery import delivery
            delivery(client, path.rsplit("/", 1)[-1])
            route.fulfill(json=client.get(path).json())
            page.wait_for_timeout(1700)
            assert len(held) == 1
            expect(card).to_have_attribute("data-result-id", other_head)
            expect(answers).not_to_contain_text(STOCK)
            expect(answers).not_to_contain_text("收盘读数？")
        finally:
            release.set()
        page.goto(base + STOCK)
        expect(page.locator(".stock-card")).to_have_attribute("data-symbol", STOCK)
        page.get_by_text("研究档案、历史与交易预案", exact=True).click()
        expect(page.get_by_role("region", name="个股研究结果")).to_be_visible()
        expect(answers).to_contain_text("本次核对了" + STOCK + "的行情")
        expect(answers).to_contain_text("公开记录 daily_bar")
        expect(answers).not_to_contain_text("当日指数表现？")


def test_sync_and_both_market_entries_share_cancellable_work_and_restore_queued_questions(tmp_path):
    from threading import Thread
    from time import monotonic, sleep

    from test_v3_research_pipeline import CUTOFF, index_observation

    release = Event()
    started = Event()
    engine = OfflineExecutor()
    close = [100]

    def execute(request):
        if close[0] == 101:
            started.set()
            assert release.wait(25)
        return engine(request)

    app = create_app(tmp_path, clock=lambda: CUTOFF, scenario_executor=execute,
                     market_sync_fn=lambda *a, **kw: {},
                     research_provider=lambda _: {"observations": [index_observation(close[0])]})
    with workbench_browser(app) as (page, client):
        page.goto("http://roll.test/#overview")
        action = page.get_by_role("button", name="生成 / 更新市场研判")
        column = page.locator('[data-scenario="market_short"]')
        action.click()
        expect(column).to_have_attribute("data-result-id", re.compile("result-"))
        before = column.get_attribute("data-result-id")
        close[0] = 101
        try:
            with page.expect_response(lambda r: r.url.endswith("/api/research/sync")) as synced:
                page.get_by_role("button", name="同步数据").click()
            attempt = synced.value.json()["layers"]["market_short"]["attempt_id"]
            assert started.wait(2)
            for route in ("overview", "market/etf"):
                page.goto("http://roll.test/#" + route)
                if route.startswith("market"):
                    page.get_by_text("市场研判与追问", exact=True).click()
                with page.expect_response(lambda r: r.url.endswith("/api/research/run")) as response:
                    action.click()
                assert response.value.json()["layers"]["market_short"]["attempt_id"] == attempt
            page.reload()
            page.get_by_text("市场研判与追问", exact=True).click()
            cancel = column.get_by_role("button", name="取消研究")
            expect(cancel).to_be_visible()
            expect(column).to_have_attribute("data-result-id", before)
            page.get_by_label("可选追问").fill("指数的依据？")
            with page.expect_response(lambda r: r.url.endswith("/api/research/run")) as response:
                page.get_by_role("button", name="提交追问").click()
            queued = response.value.json()["layers"]["market_short"]["attempt_id"]
            path = "/api/research/attempts/"
            assert client.get(path + queued).json()["status"] == "pending"
            answers = page.get_by_role("region", name="独立问答")
            with page.expect_response(lambda r: r.url.endswith(queued + "/cancel")) as cancelled:
                answers.get_by_role("button", name="取消研究").click()
            assert cancelled.value.json()["status"] == client.get(path + queued).json()["status"] == "cancelled"
            expect(answers).to_contain_text("用户取消了研究尝试")

            def finish_cancel():
                deadline = monotonic() + 4
                while monotonic() < deadline and client.get(path + attempt).json()["status"] == "running":
                    sleep(.03)
                release.set()
            thread = Thread(target=finish_cancel)
            thread.start()
            with page.expect_response(lambda r: r.url.endswith(attempt + "/cancel")) as cancelled:
                cancel.click()
            thread.join()
            assert cancelled.value.json()["status"] == client.get(path + attempt).json()["status"] == "cancelled"
            expect(column).to_contain_text("用户取消了研究尝试")
            polled = []
            page.on("request", lambda req: polled.append(req.url) if path in req.url else None)
            page.wait_for_timeout(1700)
            assert not polled
            assert engine.calls == 2
            action.click()
            expect(column).not_to_have_attribute("data-result-id", before)
            answers.get_by_role("button", name="重试追问").click()
            expect(answers.locator("[data-answer-id]")).to_contain_text("指数的依据？")
        finally:
            release.set()


def test_review_question_failure_and_frozen_retry_preserve_open_stock_card(tmp_path, monkeypatch):
    from test_v3_workbench_stage04 import _seed_review_with_private_finding

    seeded = _seed_review_with_private_finding(tmp_path, monkeypatch, "PRIVATE_ACCOUNT_NOTE")
    captured = []
    engine = OfflineExecutor()

    def execute(request):
        public = request["public_input"]
        if public["thread_kind"] == "adhoc":
            captured.append(public)
            if len(captured) == 1:
                raise RuntimeError("离线样本暂不可用")
        return engine(request)

    app = create_app(tmp_path, scenario_executor=execute, clock=lambda: seeded["as_of"])
    with workbench_browser(app) as (page, client):
        submit(client)
        page.goto("http://roll.test/#decision/" + STOCK + "/forward")
        page.locator("#book-select").select_option("m0a-example")
        card = page.get_by_role("region", name="个股研究结果")
        expect(card).to_have_attribute("data-book", "m0a-example")
        selected = card.get_by_role("checkbox").first
        selected.check()
        card.get_by_label("可选追问").fill("这条复盘线索的依据？")
        card.get_by_role("button", name="提交追问").click()
        answers = card.get_by_role("region", name="独立问答")
        expect(answers).to_contain_text("离线样本暂不可用")
        expect(selected).to_be_checked(timeout=1000)
        answers.get_by_role("button", name="重试追问").click()
        expect(answers.locator("[data-answer-id]")).to_contain_text("这条复盘线索的依据？")
        expect(selected).to_be_checked()
        assert captured[0] == captured[1]
        assert captured[0]["followup"]["evidence_refs"] == seeded["followup"]["evidence_refs"]
        assert "PRIVATE_ACCOUNT_NOTE" not in str(captured[0])


def test_older_active_attempt_can_be_found_and_cancelled_after_a_new_check(tmp_path):
    from test_v3_research_pipeline import CUTOFF, index_observation

    release = Event()
    started = Event()
    engine = OfflineExecutor()
    price = [100]

    def execute(request):
        started.set()
        assert release.wait(12)
        return engine(request)

    app = create_app(tmp_path, clock=lambda: CUTOFF, scenario_executor=execute,
                     research_provider=lambda _: {"observations": [index_observation(price[0])]})
    with TestClient(app) as client:
        try:
            def run():
                return client.post("/api/research/run", json={"target_type": "market", "target_id": "CN"}).json()[
                    "layers"]["market_short"]["attempt_id"]
            first = run()
            assert started.wait(2)
            price[0] = 101
            second = run()
            assert first != second
            def active():
                return {a["attempt_id"] for a in client.get("/api/research/results").json()[
                    "layers"]["market_short"]["attempts"]}
            assert active() == {first, second}
            client.post(f"/api/research/attempts/{second}/cancel").raise_for_status()
            assert active() == {first}
        finally:
            release.set()


def test_earlier_cutoff_gap_does_not_cover_a_later_delivered_brief(tmp_path):
    from test_v3_research_pipeline import CUTOFF, index_observation
    from test_workbench_research_recovery import delivery

    app = create_app(tmp_path, clock=lambda: CUTOFF,
                     research_provider=lambda _: {"observations": [index_observation()]})
    market = {"target_type": "market", "target_id": "CN"}
    with TestClient(app) as client:
        first = client.post("/api/research/run", json=market).json()["layers"]["market_short"]
        result_id = delivery(client, first["attempt_id"])
        earlier = client.post("/api/research/run", json={**market, "as_of": "2025-01-01T10:00:00+08:00"})
        earlier.raise_for_status()
        gap = earlier.json()["layers"]["market_short"]
        assert gap["status"] == "insufficient_evidence"
        view = client.get("/api/research/results", params={"include_history": True}).json()
        short = view["layers"]["market_short"]
        assert short["current"]["result_id"] == result_id
        assert short["insufficient_result"] is None
        assert short["latest_check"]["check_id"] == first["check_id"]
        assert gap["result_id"] in {r["result_id"] for r in view["history"]}

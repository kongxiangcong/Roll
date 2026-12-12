"""Stock research through the same HTTP resources used by the workbench."""
from time import monotonic, sleep

from fastapi.testclient import TestClient

from roll.v3.research_scenarios import OfflineExecutor
from roll.v3.web import create_app
from test_pipeline_stock import AS_OF, STOCK, observation

TARGET = dict(target_type="stock", target_id=STOCK, purpose="LIVE_RUN")


def read(client, **params):
    response = client.get("/api/research/results", params={**TARGET, **params})
    assert response.status_code == 200, response.text
    return response.json()


def submit(client, **params):
    reply = client.post("/api/research/run", json={**TARGET, **params})
    assert reply.status_code == 200, reply.text
    layer, = reply.json()["layers"].values()
    if layer["attempt_id"]:
        until = monotonic() + 5
        while monotonic() < until:
            attempt = client.get("/api/research/attempts/" + layer["attempt_id"]).json()
            if attempt["status"] not in ("pending", "running"):
                assert attempt["status"] == "delivered", attempt
                return attempt["result_id"]
            sleep(.03)
        raise AssertionError("research did not finish")
    return layer["result_id"]


def test_first_display_archives_only_selected_or_falsified_after_reading(tmp_path):
    engine = OfflineExecutor()
    rows = [observation("daily_bar", AS_OF[:10], {"close": 100})]

    def execute(request):
        reply = engine(request)
        reply["hypotheses"] = [dict(id=key, proposition=key, status=status, expected_signal="毛利上升",
            counter_evidence_condition="毛利下降", depends_on=[], next_check_event="半年报")
            for key, status in [("closed", "falsified"), ("fulfilled", "supported"), ("tracking", "supported")]]
        observation = request["public_input"]["observations"][0]
        reply["findings"].append(dict(dimension="收盘价", kind="fact", statement="当日收盘价为 100，未超过命题设定的 100。",
                                      evidence_refs=[observation["id"]], hypothesis_ids=["closed"]))
        reply["hypotheses"][0]["proposition"] = "收盘价突破 100？"
        return reply

    app = create_app(tmp_path, research_provider=lambda _: {"observations": rows},
                     scenario_executor=execute, clock=lambda: AS_OF)
    with TestClient(app) as client:
        first = submit(client)
        for _ in range(2):
            view = read(client)
            assert [h["id"] for h in view["active_hypotheses"]] == ["closed", "fulfilled", "tracking"]
            assert view["hypothesis_history"] == [] and view["display_receipt"] is None
            assert view["stock_status"]["target_id"] == STOCK
        url = f"/api/research/results/{first}/confirm-display"
        assert client.post(url, json={"fulfilled_ids": ["fulfilled"]}).status_code == 400
        receipt = client.post(url, json={"fulfilled_ids": ["fulfilled"], "displayed_hypothesis_ids": ["closed"]}).json()
        assert receipt["archived_ids"] == ["closed", "fulfilled"] and receipt["result_id"] == first
        assert client.post(url, json={}).json() == receipt
        assert client.post(url).json() == receipt
        view = read(client)
        assert view["display_receipt"] == receipt
        assert [h["id"] for h in view["active_hypotheses"]] == ["tracking"]
        assert [(r["reason"], r["result_id"], r["confirmed_at"]) for r in view["hypothesis_history"]] == [
            ("falsified", first, receipt["confirmed_at"]), ("fulfilled", first, receipt["confirmed_at"])]


def test_stale_stock_view_cannot_close_the_replacement_versions_hypotheses(tmp_path):
    rows = [observation("daily_bar", AS_OF[:10], {"close": 100})]
    app = create_app(tmp_path, research_provider=lambda _: {"observations": rows}, clock=lambda: AS_OF)
    with TestClient(app) as client:
        first = submit(client)
        rows[0]["value"]["close"] = 101
        second = submit(client)
        assert first != second
        stale = client.post(f"/api/research/results/{first}/confirm-display", json={
            "fulfilled_ids": ["relative-performance"]})
        assert stale.status_code == 400
        view = read(client)
        assert len(view["active_hypotheses"]) == 1 and view["hypothesis_history"] == []


def test_review_recheck_uses_only_selected_public_references(tmp_path, monkeypatch):
    import json

    from test_v3_workbench_stage04 import _seed_review_with_private_finding

    seeded = _seed_review_with_private_finding(tmp_path, monkeypatch, "PRIVATE_STOCK_REVIEW",
                                               extra_refs=["trade:private-fill", "account:risk_budget", "quarterly-report"])
    followup = seeded["followup"]
    captured = []
    engine = OfflineExecutor()

    def execute(request):
        captured.append(request["public_input"])
        return engine(request)

    app = create_app(tmp_path, scenario_executor=execute, clock=lambda: seeded["as_of"])
    with TestClient(app) as client:
        submit(client, followup_id=followup["followup_id"])
        public, = captured
        assert public["target_id"] == STOCK
        assert set(public["followup"]["evidence_refs"]) == {ref for ref in followup["evidence_refs"]
                                                         if ref.startswith("market:") or ref == "quarterly-report"}
        serialized = json.dumps(public, ensure_ascii=False)
        for private in (followup["followup_id"], seeded["plan_id"], seeded["registration_id"],
                        "PRIVATE_STOCK_REVIEW", "risk_budget", "holding_shares"):
            assert private not in serialized
        wrong = client.post("/api/research/run", json={**TARGET, "target_id": "000001.SZ",
                                                       "followup_id": followup["followup_id"]})
        assert wrong.status_code == 400
        future = client.post("/api/research/run", json={**TARGET, "as_of": AS_OF, "followup_id": followup["followup_id"]})
        assert future.status_code == 400


def test_jiangxi_copper_detail_then_review_shows_two_versions_and_closure_evidence(tmp_path, monkeypatch):
    from playwright.sync_api import expect
    from test_pipeline_stock import market_fixture
    from test_v3_workbench_stage04 import _seed_review_with_private_finding
    from workbench_browser import workbench_browser

    seeded = _seed_review_with_private_finding(tmp_path, monkeypatch, "PRIVATE_BROWSER")
    materials = []
    _, rows = market_fixture()
    now = [AS_OF]
    engine = OfflineExecutor()
    frozen = []

    def execute(request):
        public = request["public_input"]
        frozen.append(public)
        reply = engine(request)
        if public["scenario_id"] == "stock_initial":
            template = reply["hypotheses"][0]
            reply["hypotheses"] = [
                {**template, "id": key, "proposition": proposition, "next_check_event": "下期半年报分部表"}
                for key, proposition in [("mine-margin", "自产矿是否受益铜价？"),
                    ("smelting-margin", "外购精矿能否抵御 TC/RC 压力？"),
                    ("exit", "旧产线仍在运行？"), ("tracking", "新产线产量增加？")]]
        elif public["scenario_id"] == "stock_recheck":
            for hypothesis in reply["hypotheses"]:
                if hypothesis["id"] in ("exit", "tracking"):
                    hypothesis["status"] = "falsified" if hypothesis["id"] == "exit" else "supported"
            ref = public["materials"][0]["id"]
            reply["findings"].append(dict(dimension="经营披露", statement="第33页：旧产线已停止，新产线产量增加。",
                                          kind="fact", evidence_refs=[ref], hypothesis_ids=[h["id"] for h in reply["hypotheses"]
                                                                             if h["id"] in ("exit", "tracking")]))
        return reply

    offline = False

    def provide(request):
        assert not offline
        return {"observations": rows, "materials": materials} if request["target_type"] == "stock" else {}

    app = create_app(tmp_path, research_provider=provide, scenario_executor=execute, clock=lambda: now[0])
    with workbench_browser(app) as (page, client):
        client.post("/api/watchlist", json={"symbol": STOCK})
        page.goto("http://roll.test/#market/watchlist/" + STOCK)
        page.get_by_text("研究档案、历史与交易预案", exact=True).click()
        card = page.get_by_role("region", name="个股研究结果")
        card.get_by_role("button", name="了解这只股票").click(timeout=3000)
        expect(card).to_contain_text("自产矿是否受益铜价")
        expect(card).to_contain_text("TC/RC")
        expect(card).to_contain_text("下期半年报分部表")
        expect(card).to_contain_text("801055.SI")
        expect(card).to_contain_text("20.00%")
        card.get_by_text("研究缺口", exact=True).click()
        expect(card.get_by_text("导入公开财报", exact=False)).to_be_visible()
        first = card.get_attribute("data-result-id")
        assert frozen[0]["question"] is None and frozen[0]["thread_kind"] == "canonical"

        materials.append(dict(title="半年报", source="江西铜业", locator="经营讨论", document_id="H1", received_at=AS_OF,
            sections=[dict(kind="segment", title="主营分产品", locator="第31页表2",
                           markdown="| 产品 | 毛利变化 |\n| --- | --- |\n| 自产铜精矿 | 铜价上行带动毛利增长 |"),
                      dict(kind="operations", title="加工费压力", locator="第32页第3段",
                           markdown="外购精矿 TC/RC 加工费下降，冶炼利润受到挤压。第33页：旧产线已停止，新产线产量增加。")]))
        now[0] = seeded["as_of"]
        page.get_by_role("link", name="研究与决策", exact=True).click()
        page.locator(".journey-breadcrumb a").filter(has_text="复盘").click()
        page.locator("#book-select").select_option("m0a-example")
        expect(card).to_have_attribute("data-result-id", first)
        card.get_by_role("button", name="基于新材料重核").click()
        expect(card).not_to_have_attribute("data-result-id", first)
        expect(card).to_contain_text("第31页表2")
        expect(card).to_contain_text("第32页第3段")
        mine = card.locator(".stock-hypotheses li").filter(has_text="自产矿是否受益铜价？")
        expect(mine).to_contain_text("第31页表2")
        expect(mine).not_to_contain_text("第32页第3段")
        expect(card).to_contain_text("受到削弱")
        expect(card).to_contain_text("已证伪")
        expect(card).to_contain_text("旧产线已停止")
        assert frozen[-1]["followup"]["evidence_refs"] == seeded["followup"]["evidence_refs"]
        layer = read(client)["layers"]["stock_initial"]
        assert layer["current"]["parent_result_id"] == first
        assert "stock:financial_disclosure" not in {g["series"] for g in layer["current"]["gaps"]}
        assert read(client)["hypothesis_history"] == []
        card.get_by_label("确认已兑现：自产矿是否受益铜价？").check()
        card.get_by_role("button", name="确认已读依据").click()
        expect(card.get_by_text("已确认展示", exact=False)).to_be_visible()
        card.get_by_text("归档台账", exact=False).click()
        expect(card).to_contain_text("已兑现")
        view = read(client)
        assert {r["hypothesis"]["id"] for r in view["hypothesis_history"]} == {"exit", "mine-margin"}
        second = view["display_receipt"]["result_id"]
        assert client.post(f"/api/research/results/{second}/confirm-display", json={}).json() == view["display_receipt"]
        offline = True
        calls_before_replay = len(frozen)
        card.get_by_label("历史版本").select_option(first)
        archive = card.locator(".research-replay")
        expect(archive).to_contain_text("自产矿是否受益铜价")
        expect(archive).to_contain_text("外购精矿能否抵御 TC/RC 压力")
        archive.get_by_text("研究缺口", exact=True).click()
        expect(archive.get_by_text("导入公开财报", exact=False).first).to_be_visible()
        old = client.get("/api/research/results", params={"result_id": first}).json()
        assert old["public_input"]["materials"] == frozen[0]["materials"]
        assert old["public_input"]["snapshot"] == frozen[0]["snapshot"]
        assert old["raw_reply"]["hypotheses"][0]["id"] == "mine-margin"
        assert read(client) == view and len(frozen) == calls_before_replay
        draft = card.get_by_role("button", name="据此起草/更新交易档案约束")
        draft.click()
        expect(card.locator("[data-source-result]")).to_have_attribute("data-source-result", first)
        draft_version = card.locator(".source-draft").get_attribute("data-draft-version")
        card.get_by_label("有效期截止", exact=True).fill("2027-01-01T12:00")
        card.get_by_role("button", name="保存草稿").click()
        expect(card.get_by_text("草稿已保存", exact=False)).to_be_visible()
        saved = client.get(f"/api/research/{STOCK}/drafts", params={"version": draft_version}).json()
        assert saved["source_result_id"] == first and first != second
        wrong_target = client.post("/api/research/000001.SZ/drafts", json={
            "version": "foreign", "markdown": saved["markdown"]})
        assert wrong_target.status_code == 400
        card.get_by_role("button", name="退出草稿").click()
        draft.click()
        expect(card.locator(".source-draft")).to_have_attribute("data-draft-version", draft_version)
        card.get_by_role("button", name="退出草稿").click()
        card.get_by_label("历史版本").select_option("")
        expect(card.get_by_text("已确认展示", exact=False)).to_be_visible()
        expect(card).to_contain_text("新产线产量增加")
        offline = False
        materials.append(dict(title="年度报告", source="江西铜业", locator="第18页", document_id="FY", received_at=now[0],
                              excerpt="主营分部表待补充"))
        card.get_by_role("button", name="基于新材料重核").click()
        expect(card).not_to_have_attribute("data-result-id", second)
        assert {h["id"] for h in frozen[-1]["active_hypotheses"]} == {"tracking", "smelting-margin"}


def test_financial_disclosure_resolves_only_its_stocks_operating_gap(tmp_path):
    from test_v3_research_pipeline import index_observation

    materials = []
    other = "000001.SZ"
    market = {"target_type": "market", "target_id": "CN"}

    def provide(request):
        if request["target_type"] == "market":
            return {"observations": [index_observation()]}
        return {"observations": [observation("daily_bar", AS_OF[:10], {"close": 21})],
                "materials": materials if request["target_id"] == STOCK else []}

    app = create_app(tmp_path, research_provider=provide, clock=lambda: AS_OF)
    with TestClient(app) as client:
        submit(client, target_id=other)
        other_id = read(client, target_id=other)["layers"]["stock_initial"]["current"]["result_id"]
        client.post("/api/research/run", json=market).raise_for_status()
        until = monotonic() + 5
        while monotonic() < until:
            short = read(client, **market)["layers"]["market_short"]["current"]
            if short:
                break
            sleep(.03)
        assert short
        submit(client)
        def operating_gaps(symbol):
            current = read(client, target_id=symbol)["layers"]["stock_initial"]["current"]
            return [g for g in current["gaps"] if g["series"] == "stock:financial_disclosure"]
        gap, = operating_gaps(STOCK)
        assert gap["question"] == "主营及分部经营" and "分部表" in gap["required_evidence"]
        materials.append(dict(title="半年报", source="江西铜业", locator="第31页", document_id="H1",
                              received_at=AS_OF, excerpt="分部经营讨论：本期产品构成与上期一致。"))
        submit(client)
        assert operating_gaps(STOCK) == [] and operating_gaps(other) == [gap]
        assert read(client, target_id=other)["layers"]["stock_initial"]["current"]["result_id"] == other_id
        assert read(client, **market)["layers"]["market_short"]["current"]["result_id"] == short["result_id"]


def test_unknown_followup_in_an_empty_workspace_returns_readable_error(tmp_path):
    with TestClient(create_app(tmp_path, clock=lambda: AS_OF)) as client:
        reply = client.post("/api/research/run", json={**TARGET, "followup_id": "unknown"})
        assert reply.status_code == 400 and "无此复盘跟进线索" in reply.json()["detail"]


def test_review_can_show_immediate_stock_gaps_without_any_prior_clue(tmp_path):
    from playwright.sync_api import expect
    from workbench_browser import workbench_browser

    engine = OfflineExecutor()
    with workbench_browser(create_app(tmp_path, scenario_executor=engine, clock=lambda: AS_OF)) as (page, _):
        page.goto("http://roll.test/#decision/" + STOCK)
        page.get_by_role("link", name="打开个股研究").click()
        page.get_by_text("研究档案、历史与交易预案", exact=True).click()
        page.get_by_text("单次研究与独立问答", exact=True).click()
        card = page.get_by_role("region", name="个股研究结果")
        card.get_by_role("button", name="了解这只股票").click(timeout=3500)
        expect(card).to_contain_text("核心依据不足")
        card.get_by_text("研究缺口", exact=True).click()
        expect(card.get_by_text("导入公开财报", exact=False)).to_be_visible()
        assert engine.calls == 0


def test_workbench_requires_evidence_for_the_specific_falsified_hypothesis(tmp_path):
    from playwright.sync_api import expect
    from workbench_browser import workbench_browser

    rows = [observation("daily_bar", AS_OF[:10], {"close": 100})]
    engine = OfflineExecutor()

    def execute(request):
        reply = engine(request)
        reply["hypotheses"][0]["status"] = "falsified"
        return reply

    app = create_app(tmp_path, research_provider=lambda _: {"observations": rows},
                     scenario_executor=execute, clock=lambda: AS_OF)
    with workbench_browser(app) as (page, client):
        first = submit(client)
        url = f"/api/research/results/{first}/confirm-display"
        assert client.post(url).status_code == 400
        assert client.post(url, json={"displayed_hypothesis_ids": ["relative-performance"]}).status_code == 400
        page.goto("http://roll.test/#market/watchlist/" + STOCK)
        page.get_by_text("研究档案、历史与交易预案", exact=True).click()
        card = page.get_by_role("region", name="个股研究结果")
        expect(card.get_by_role("button", name="确认已读依据")).to_be_disabled()
        expect(card).to_contain_text("缺少已证伪假设的结案依据")
        assert read(client)["hypothesis_history"] == []


def test_default_executor_displays_jiangxi_copper_pending_questions(tmp_path):
    from playwright.sync_api import expect
    from test_pipeline_stock import market_fixture
    from workbench_browser import workbench_browser

    _, rows = market_fixture()
    app = create_app(tmp_path, research_provider=lambda _: {"observations": rows}, clock=lambda: AS_OF)
    with workbench_browser(app) as (page, _):
        page.goto("http://roll.test/#market/watchlist/" + STOCK)
        page.get_by_text("研究档案、历史与交易预案", exact=True).click()
        card = page.get_by_role("region", name="个股研究结果")
        card.get_by_role("button", name="了解这只股票").click(timeout=3500)
        for topic in ("自产矿是否受益铜价", "外购精矿冶炼毛利能否抵御 TC/RC"):
            row = card.locator(".stock-hypotheses li").filter(has_text=topic)
            expect(row).to_contain_text("待披露核实")
            expect(row).to_contain_text("下期公开财报")

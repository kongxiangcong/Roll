"""Question-driven stock research contracts, using an isolated evidence client."""
import json

import pytest

from roll.v3.research_pipeline import ResearchService
from roll.v3.research_proposal_fields import _dossier
from roll.v3.storage import instant

NOW = instant("2026-12-11T16:00:00+08:00")
STOCK = "600150.SH"


def evidence(_path, *, symbol, **args):
    item = "cninfo:" + symbol[:6]
    doc = dict(symbol=symbol, title="订单与合同", document_id=item,
               url="https://static.cninfo.com.cn/test.pdf", disclosed_at="2026-12-10",
               received_at=NOW.isoformat(), available_at=NOW.isoformat())
    body = dict(**doc, source="巨潮资讯", id="doc-" + symbol, content="合同分为五期付款。",
                sections=[dict(kind="excerpt", title="付款", locator="第2页", markdown="按进度支付")],
                sha256="f" * 64, locator=doc["url"] + "#page=2")
    return dict(status="obtained", documents=[doc], materials=[] if args.get("catalog_only") else [body],
                gaps=[], source_receipts=[])


class Analyst:
    model_id = "test-analyst"

    def __init__(self):
        self.calls = []

    def __call__(self, manifest):
        x = manifest["public_input"]
        self.calls.append(x)
        assert "800股" not in json.dumps(x, ensure_ascii=False)
        stage = manifest.get("stage")
        if stage == "explore":
            return dict(dispute="生效需要哪些审批", requests=[
                dict(kind="contract", symbol="601866.SH", keyword="原油轮", document_id="", page=None,
                     reason="查询交易对手")], calculations=[])
        if stage == "challenge":
            return dict(counterargument="节点收款不能外推", missing="缺审批决议", evidence_refs=["doc-601866.SH"])
        ref = ["doc-601866.SH"]
        return dict(scenario_id=x["scenario_id"], prompt_version=x["prompt_version"],
            headline="订单确定性需要核对", findings=[dict(kind="fact", dimension="订单", statement="分期付款",
                hypothesis_ids=["cash"], evidence_refs=ref)],
            hypotheses=[dict(id="cash", role="core", proposition="现金改善", status="pending_evidence",
                expected_signal="节点回款增加", counter_evidence_condition="延期", depends_on=["disclosure:contract"],
                next_check_event="审批结果")],
            assessment=dict(horizon="两个季度", valuation="未取得", counterargument="付款滞后",
                alternatives="比较持有与留现金", next_check="等待审批", evidence_refs=ref),
            diff_from_previous=dict(previous_result_id=x["parent_result_id"], change_type="research",
                                   changed_points=[], unchanged_points=[]), gaps=[])


def test_private_clauses_never_reach_any_research_round(tmp_path):
    agent = Analyst()
    service = ResearchService(tmp_path, executor=agent, clock=lambda: NOW)
    for raw, expected in (
        ("我持仓三千股，买入均价33.8，仓位80%，回本卖吗？", "回本卖吗"),
        ("券商账号1234567，当前浮亏18%，怎么看", "怎么看"),
    ):
        agent.calls.clear()
        answer = service.ask(STOCK, raw, acquire=evidence)
        assert answer["status"] == "delivered", answer.get("error")
        assert answer["public_input"]["question"] == expected
        assert agent.calls and all(call["question"] == expected for call in agent.calls)
        for marker in ("三千股", "33.8", "80%", "1234567", "18%"):
            assert marker not in json.dumps(agent.calls, ensure_ascii=False)
    assert all(call["prior_question"] == "回本卖吗" for call in agent.calls)


def test_recheck_scrubs_historical_question_before_reusing_it(tmp_path, monkeypatch):
    agent = Analyst()
    service = ResearchService(tmp_path, executor=agent, clock=lambda: NOW)
    assert service.ask(STOCK, "订单", acquire=evidence)["status"] == "delivered"
    current = ResearchService.current

    def legacy_current(self, *args, **kwargs):
        result = current(self, *args, **kwargs)
        if result:
            result["public_input"]["question"] = "券商账号1234567，审批有进展吗"
        return result

    monkeypatch.setattr(ResearchService, "current", legacy_current)
    agent.calls.clear()
    assert service.ask(STOCK, "", acquire=evidence)["status"] == "delivered"
    assert agent.calls and all(c["prior_question"] == c["question"] == "审批有进展吗" for c in agent.calls)


@pytest.mark.parametrize("raw", [
    "我持有800股，成本价 32.6 元，仓位八成，订单到账了吗？",
    "持仓 3,000 股；我的成本35.7；当前浮盈百分之十；订单到账了吗？",
    "证券帐号 12 34567，买入均价为三十三元八角，订单到账了吗？",
    "可用资金50万元，我的邮箱 private@example.com，订单到账了吗？",
    "股价33.8元但我持有800股，订单到账了吗？",
    "我占了总资金的百分之八十，亏了两成，订单到账了吗？",
])
def test_public_question_keeps_only_the_safe_clause(raw):
    from roll.v3.holding_research import public_question
    assert public_question(raw) == "订单到账了吗"


@pytest.mark.parametrize("raw", [
    "营业成本增加18%，毛利率为33.8%，经营现金流是否改善",
    "年报披露营业成本1,234万元，每股收益0.85元，总股本300000000股",
    "中国船舶股价33.8元，相比留现金还值得占用资金吗",
    "估值是否过高，什么反证会改变判断",
])
def test_public_question_preserves_financial_metrics(raw):
    from roll.v3.holding_research import public_question
    assert public_question(raw) == raw


def test_ask_without_prices_keeps_counterparty_and_challenge(tmp_path):
    agent = Analyst()
    service = ResearchService(tmp_path, executor=agent, clock=lambda: NOW)
    r = service.ask(STOCK, "我持有800股，船舶订单是否生效？", acquire=evidence)
    assert r["status"] == "delivered", r.get("error")
    assert r["thread_kind"] == "canonical"
    assert service.current(STOCK, "stock_initial", "LIVE_RUN", target_type="stock")["result_id"] == r["result_id"]
    assert r["public_input"]["observations"] == []
    assert r["public_input"]["challenge"]["counterargument"] == "节点收款不能外推"
    assert r["payload"]["hypotheses"][0]["depends_on"] == ["disclosure:contract"]
    assert r["public_input"]["question"].find("订单") >= 0
    assert {m["symbol"] for m in r["public_input"]["materials"]} >= {"601866.SH"}
    assert len(agent.calls) <= 4
    receipt = service.attempt(r["attempt_id"])
    assert receipt["rounds"] and (tmp_path / receipt["input_ref"]).exists()
    assert service.replay(r["result_id"])["payload"] == r["payload"]
    second = service.ask(STOCK, "交付推迟呢？", acquire=evidence)
    assert second["parent_result_id"] == r["result_id"]
    assert second["public_input"]["question"] != r["public_input"]["question"]
    other = service.ask(STOCK, "只问一次", track=False, acquire=evidence)
    assert other["thread_kind"] == "adhoc"
    assert service.current(STOCK, "stock_initial", "LIVE_RUN", target_type="stock")["result_id"] == second["result_id"]


def test_unverified_citation_rejected(tmp_path):
    class Bad(Analyst):
        def __call__(self, manifest):
            result = super().__call__(manifest)
            if "assessment" in result:
                result["assessment"]["evidence_refs"] = ["made-up"]
            return result
    r = ResearchService(tmp_path, executor=Bad(), clock=lambda: NOW).ask(STOCK, "订单", acquire=evidence)
    assert r["status"] == "failed"
    assert "证据" in r["error"]


def test_future_prediction_does_not_control_thesis():
    def hypothesis(role, status):
        return dict(id=role, role=role, effective_status=status, evidence_refs=["e"], gaps=[],
                    proposition="示例", counter_evidence_condition="变化")
    hs = [hypothesis("core", "supported"), hypothesis("forecast", "pending_evidence"),
          hypothesis("context", "falsified")]
    draft, _ = _dossier(dict(result_id="r", payload=dict(headline="观点")), {}, hs, {}, NOW.isoformat())
    assert draft["thesis_status"] == "intact"
    assert not draft["invalidation_triggers"]
    assert draft["constraint_basis"]["thesis_status"]["hypothesis_ids"] == ["core"]


@pytest.fixture
def application(tmp_path, monkeypatch):
    from roll.v3.web import create_app

    monkeypatch.setenv("ROLL_ENV", "test")
    original = ResearchService.ask

    def submit(self, symbol, question, **kwargs):
        return original(self, symbol, question, acquire=evidence, **kwargs)

    monkeypatch.setattr(ResearchService, "ask", submit)
    return create_app(tmp_path, scenario_executor=Analyst(), clock=lambda: NOW)


def test_http_thread_review_and_no_trade(application):
    from fastapi.testclient import TestClient
    import time

    with TestClient(application) as client:
        path = "/api/research/holdings/" + STOCK
        assert client.get(path).json()["answer"] is None
        start = client.post("/api/research/ask", json=dict(symbol=STOCK, question="订单")).json()
        for _ in range(100):
            reply = client.get("/api/research/inquiries/" + start["attempt_id"]).json()
            if reply["status"] not in ("pending", "running"):
                break
            time.sleep(.05)
        assert reply["status"] == "delivered", reply
        assert client.get(path).json()["answer"] == reply["answer"]
        assert client.get("/api/research/results?target_type=stock&target_id="+STOCK).is_success
        for period in ("daily", "weekly"):
            report = client.post(path+"/review", json={"period":period})
            assert report.is_success, report.text
            assert client.get(path).json()[period]["review_id"] == report.json()["review_id"]


def test_question_to_proposal_without_price_or_publication(application):
    from playwright.sync_api import expect
    from workbench_browser import workbench_browser

    with workbench_browser(application) as (page, api):
        api.post("/api/watchlist", json={"symbol": STOCK}).raise_for_status()
        before = api.get("/api/plans").json()
        page.set_default_timeout(8000)
        page.goto("http://roll.test/#lab/600150.SH/question")
        page.get_by_label("研究问题", exact=True).fill("船舶订单是否生效？")
        page.get_by_role("button", name="研究这只股票").click()
        expect(page.locator(".hq-answer")).to_contain_text("付款滞后")
        expect(page.locator(".stock-result").first).to_contain_text("分期付款")
        page.get_by_role("link", name="查看研究依据与起草预案").click()
        expect(page.locator(".journey-advanced")).to_have_attribute("open", "")
        expect(page.get_by_role("heading", name="交易档案与预案草稿")).to_be_visible()
        assert api.get("/api/plans").json() == before


def test_calculation_checks_operands_and_zero():
    from roll.v3.holding_research import _compute
    data = dict(materials=[dict(id="a", content="收入 120.5 去年 100 其他 0")], observations=[])
    item = dict(name="同比", left_value="120.5", right_value="100", left_id="a", right_id="a", operation="growth")
    assert _compute(item, data)["value"] == "0.205"
    for bad in ("20.5", "0", "-100"):
        assert _compute({**item, "right_value":bad}, data)["status"] == "unverified"


def test_late_answer_cannot_displace_a_newer_conclusion(tmp_path):
    class Slow(Analyst):
        def __call__(self, manifest):
            if manifest["stage"] == "challenge":
                newer = ResearchService(tmp_path, executor=Analyst(), clock=lambda: NOW)
                assert newer.ask(STOCK, "先确认最新订单", acquire=evidence)["status"] == "delivered"
            return super().__call__(manifest)
    service = ResearchService(tmp_path, executor=Slow(), clock=lambda: NOW)
    answer = service.ask(STOCK, "先发出的请求", acquire=evidence)
    assert answer["failure_kind"] == "superseded"
    current = service.current(STOCK, "stock_initial", target_type="stock")
    assert current["public_input"]["question"] == "先确认最新订单"


def test_challenge_may_seek_another_original_and_request_calculations(tmp_path):
    class Skeptic(Analyst):
        def __call__(self, manifest):
            reply = super().__call__(manifest)
            if manifest["stage"] == "challenge":
                reply["requests"] = [dict(kind="report", symbol="600362.SH", keyword="收入",
                                          document_id="", page=None, reason="检查可比性")]
                reply["calculations"] = [dict(name="收入差异", operation="difference", basis="年度，万元",
                    left_id="doc-600362.SH", left_value="120", right_id="doc-600362.SH", right_value="100")]
            return reply
    def acquire(path, **query):
        batch = evidence(path, **query)
        for m in batch["materials"]:
            m["content"] = "收入 120 上年 100 万元"
        return batch
    svc = ResearchService(tmp_path, executor=Skeptic(), clock=lambda: NOW)
    result = svc.ask(STOCK, "收入差异", acquire=acquire)
    assert result["public_input"]["calculations"][0]["value"] == "20"
    assert "doc-600362.SH" in result["public_input"]["evidence_ids"]


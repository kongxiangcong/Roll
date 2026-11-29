from datetime import UTC, datetime, timedelta
import json

from fastapi.testclient import TestClient

from roll.v3.web import create_app
from test_v3_decision_flow import clock
from test_v3_workbench_stock_card import AS_OF, STOCK, observation, submit


def test_initial_proposal_keeps_unverified_entry_terms_open_and_respects_delivery_cutoff(tmp_path):
    rows = [observation("daily_bar", AS_OF[:10], {"close": 100})]
    app = create_app(tmp_path, research_provider=lambda _: {"observations": rows}, clock=lambda: AS_OF)
    with TestClient(app) as client:
        result = submit(client)
        url = f"/api/research/{STOCK}/proposals/{result}"
        response = client.get(url, params={"book_id": "empty-book", "as_of": AS_OF})
        assert response.is_success, response.text
        proposal = response.json()
        assert proposal["inputs"]["account_snapshot_id"] is None
        assert proposal["inputs"]["market"] == dict(market_long=None, market_mid=None, market_short=None)
        assert proposal["dossier"]["fundamental_gate"] == "unknown"
        assert proposal["dossier"]["thesis_status"] == "unknown"
        assert any(t["effect"] == "block_new_risk" for t in proposal["dossier"]["invalidation_triggers"])
        terms = {row["name"]: row for row in proposal["fields"]["subjective"]}
        for field in ("entry_low", "entry_high", "stop_loss", "take_profit", "valid_until"):
            assert terms[field]["suggested"] is None and terms[field]["gaps"]
        assert client.get(url, params={"as_of": "2026-11-26T17:59:00+08:00"}).is_client_error
        assert client.get(url.replace(STOCK, "600036.SH")).is_client_error


def test_mixed_hypotheses_show_separate_citations_without_granting_a_fundamental_pass(tmp_path):
    from roll.v3.research_scenarios import OfflineExecutor

    rows = [observation("daily_bar", AS_OF[:10], {"close": 100})]

    def execute(request):
        reply = OfflineExecutor()(request)
        template = reply["hypotheses"][0]
        reply["hypotheses"] = [dict(template, id=name, proposition=name, status=status) for name, status in
                               (("volume", "supported"), ("balance", "weakened"), ("price", "falsified"))]
        quote = request["public_input"]["observations"][0]["id"]
        for name in ("volume", "balance", "price"):
            reply["findings"].append(dict(dimension="观察", statement=name, kind="interpretation",
                                          evidence_refs=[quote], hypothesis_ids=[name]))
        return reply

    app = create_app(tmp_path, research_provider=lambda _: {"observations": rows},
                     scenario_executor=execute, clock=lambda: AS_OF)
    with TestClient(app) as client:
        result = submit(client)
        p = client.get(f"/api/research/{STOCK}/proposals/{result}").json()
        assert p["dossier"]["fundamental_gate"] == "unknown"
        assert p["dossier"]["thesis_status"] == "broken"
        assert any("冲突" in g for g in p["gaps"])
        assert {h["id"]: [f["statement"] for f in h["findings"]] for h in p["inputs"]["hypotheses"]} == {
            "volume": ["volume"], "balance": ["balance"], "price": ["price"]}
        terms = {row["name"]: row for row in p["fields"]["subjective"]}
        assert "balance" in terms["max_shares"]["reason"] and terms["max_shares"]["evidence_refs"]
        assert "price" in terms["invalidation"]["reason"] and terms["invalidation"]["evidence_refs"]
        assert terms["max_shares"]["suggested"] is None
        assert terms["invalidation"]["suggested"] == dict(field="thesis_status", operator="==",
                                                          value="broken", action="pause")
        evidence, = p["dossier"]["evidence"]
        assert evidence["document_id"] == p["inputs"]["snapshot_id"]
        assert p["dossier"]["constraint_basis"]["thesis_status"]["evidence_refs"] == [evidence["id"]]


def test_market_briefs_use_delivery_cutoff_independently_for_each_horizon(tmp_path):
    from test_pipeline_horizons import observation as macro
    from test_v3_research_pipeline import index_observation

    stamp = [AS_OF]
    index = [index_observation()]
    def provide(request):
        if request["target_type"] == "stock":
            return {"observations": [observation("daily_bar", AS_OF[:10], {"close": 100})]}
        if request["scenario_id"] == "market_long":
            day = AS_OF[:10]
            return {"observations": [macro("valuation:000300.SH:pe_ttm", day, 20, "倍"), macro("macro:cn10y", day, 2)]}
        return {"observations": index}

    with TestClient(create_app(tmp_path, research_provider=provide, clock=lambda: stamp[0])) as client:
        market = dict(target_type="market", target_id="CN")
        first = submit(client, **market, scenario_id="market_short")
        long = submit(client, **market, scenario_id="market_long")
        result = submit(client)
        stamp[0] = "2026-11-27T18:00:00+08:00"
        index[0] = index_observation(105)
        newer = submit(client, **market, scenario_id="market_short")
        assert first != newer
        url = f"/api/research/{STOCK}/proposals/{result}"
        old = client.get(url, params={"as_of": AS_OF}).json()["inputs"]["market"]
        new = client.get(url).json()["inputs"]["market"]
        assert [old["market_short"]["result_id"], new["market_short"]["result_id"]] == [first, newer]
        assert new["market_long"]["result_id"] == old["market_long"]["result_id"] == long
        assert old["market_mid"] is new["market_mid"] is None


def test_publishing_pass_requires_company_evidence_beyond_an_ordinary_market_url(tmp_path):
    now = datetime.now(UTC)
    with TestClient(create_app(tmp_path)) as api:
        url = "/api/research/" + STOCK
        evidence = dict(id="morning", title="市场晨报", source="财经网站", issuer="市场研究机构", locator="行情回顾",
                        url="https://example.test/markets/am")
        metadata = dict(fundamental_gate="pass", valid_until=(now + timedelta(days=5)).isoformat(),
                        constraint_basis={"fundamental_gate": {"evidence_refs": ["morning"]}}, evidence=[evidence])
        def publish():
            markdown = "---\n" + json.dumps(metadata, ensure_ascii=False) + "\n---\n已审阅"
            api.post(url + "/drafts", json=dict(version="review", markdown=markdown)).raise_for_status()
            return api.post(url + "/dossiers", json=dict(version="review", reviewer="李"))
        response = publish()
        assert response.status_code == 400 and "基本面事实" in response.text
        metadata["evidence"].append(dict(id="quarterly", classification="disclosure", title="第一季度报告", source="上海证券交易所",
                                         locator="合并资产负债表", url="https://example.test/q1.pdf"))
        metadata["constraint_basis"]["fundamental_gate"]["evidence_refs"].append("quarterly")
        publish().raise_for_status()


def test_falsified_hypothesis_only_changes_the_thesis_it_is_linked_to(tmp_path, clock):
    from roll.v3.research_scenarios import OfflineExecutor

    clock[0] = AS_OF

    def execute(request):
        reply = OfflineExecutor()(request)
        h = dict(reply["hypotheses"][0], id="H2", proposition="订单持续增加", status="falsified")
        ref = request["public_input"]["observations"][0]["id"]
        reply["hypotheses"] = [h]
        reply["findings"] = [dict(dimension="订单", statement="订单撤销", kind="interpretation",
                                  hypothesis_ids=["H2"], evidence_refs=[ref])]
        return reply
    rows = [observation("daily_bar", AS_OF[:10], {"close": 100})]
    with TestClient(create_app(tmp_path, research_provider=lambda _: {"observations": rows},
                               scenario_executor=execute, clock=lambda: AS_OF)) as api:
        result = submit(api)
        path = "/api/research/" + STOCK
        basis = {"thesis_status": {"hypothesis_ids": ["H1"], "rationale": "回款已核实"}}
        metadata = dict(thesis_status="intact", valid_until="2027-01-10", constraint_basis=basis,
                        invalidation_triggers=[dict(id="order-review", hypothesis_id="H2")])
        markdown = "---\n" + json.dumps(metadata) + "\n---\n回款逻辑"
        api.post(path + "/drafts", json=dict(version="base", markdown=markdown)).raise_for_status()
        api.post(path + "/dossiers", json=dict(version="base", reviewer="林")).raise_for_status()
        proposal = api.get(path + "/proposals/" + result).json()
        assert proposal["dossier"]["thesis_status"] == "intact"
        assert proposal["dossier"]["constraint_basis"]["thesis_status"]["hypothesis_ids"] == ["H1"]
        row = next(f for f in proposal["fields"]["dossier"] if f["name"] == "thesis_status")
        assert "H2" not in row["reason"]
        assert proposal["subjective"]["invalidation"] is None
        assert proposal["inputs"]["hypotheses"][0]["effective_status"] == "falsified"


def test_empty_and_added_lists_have_the_same_change_in_suggestions_and_edited_preview(tmp_path):
    rows = [observation("daily_bar", AS_OF[:10], {"close": 100})]
    with TestClient(create_app(tmp_path, research_provider=lambda _: {"observations": rows},
                               clock=lambda: AS_OF)) as api:
        result = submit(api)
        path = f"/api/research/{STOCK}/proposals/{result}"
        proposal = api.get(path).json()
        def change(view):
            return next(row["change"] for row in view["fields"]["dossier"] if row["name"] == "strategy_whitelist")
        assert change(proposal) == "unchanged"
        edit = {group: proposal[group] for group in ("dossier", "subjective")}
        assert change(api.post(path + "/preview", json=edit).json()) == "unchanged"
        edit["dossier"]["strategy_whitelist"] = ["s1"]
        assert change(api.post(path + "/preview", json=edit).json()) == "added"

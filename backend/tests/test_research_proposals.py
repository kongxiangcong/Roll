from fastapi.testclient import TestClient

from roll.v3.account import AccountLedger
from roll.v3.research_scenarios import OfflineExecutor
from roll.v3.web import create_app
from test_v3_decision_flow import clock, publish
from test_v3_plan import SYMBOL, CUTOFF, _seed_trend
from test_v3_subjective_plans import TERMS
from test_v3_workbench_stock_card import submit


def test_separate_reviewed_versions_reopen_and_recheck_changed_baseline(tmp_path, clock):
    _seed_trend(tmp_path, "real")
    publish(tmp_path, "before", "intact", extra="stop_price: 9")
    with TestClient(create_app(tmp_path, scenario_executor=OfflineExecutor())) as api:
        result = submit(api, target_id=SYMBOL, as_of=CUTOFF)
        url = f"/api/research/{SYMBOL}/proposals/{result}"
        opened = api.get(url)
        assert opened.is_success, opened.text
        current = opened.json()
        assert current["baseline"] == {"dossier": "before", "subjective": None}
        saved = api.post(url + "/save", json=dict(group="subjective", value=TERMS, baseline=current["baseline"]))
        assert saved.is_success, saved.text
        terms_review = saved.json()["reviews"]["subjective"]
        assert api.get(url, params={"book_id": "shadow"}).json()["reviews"]["subjective"] is None
        assert api.get(url).json()["subjective"] == TERMS
        doc = {**current["dossier"], "version": "next", "fundamental_gate": "fail"}
        saved = api.post(url + "/save", json=dict(group="dossier", value=doc, baseline=current["baseline"])).json()
        review = dict(group="dossier", confirmed_by="林", baseline=current["baseline"], review=saved["reviews"]["dossier"])
        publish(tmp_path, "changed", "broken")
        conflict = api.post(url + "/confirm", json=review)
        assert conflict.status_code == 409
        reopened = api.get(url).json()
        assert reopened["baseline"]["dossier"] == "changed" and reopened["dossier"] == doc
        fresh = api.post(url + "/save", json=dict(group="dossier", value=doc, baseline=reopened["baseline"])).json()
        confirmed = api.post(url + "/confirm", json={**review, "review": fresh["reviews"]["dossier"],
                                                     "baseline": reopened["baseline"]})
        assert confirmed.is_success, confirmed.text
        receipt = confirmed.json()["receipts"]["dossier"]
        assert receipt["previous_version"] == "changed" and receipt["version"] == "next"
        assert confirmed.json()["reviews"]["subjective"] == terms_review
        assert api.get("/api/account/real/subjective-plans/" + SYMBOL).json()["current"] is None
        manual_url = "/api/account/real/subjective-plans/" + SYMBOL
        api.put(manual_url + "/draft", json=dict(terms={"max_shares": 300}, previous_version=None)).raise_for_status()
        signed = api.post(url + "/confirm", json=dict(group="subjective", review=terms_review, confirmed_by="李",
                                                     baseline=current["baseline"]))
        assert signed.is_success, signed.text
        assert signed.json()["receipts"]["subjective"]["source_result_id"] == result
        assert api.get(manual_url).json()["draft"]["terms"] == {"max_shares": 300}
        assert api.get("/api/plans").json() == []


def test_proposal_tries_edited_caps_on_one_account_snapshot_and_discards_only_selected_edits(tmp_path, clock):
    _seed_trend(tmp_path, "real")
    AccountLedger(tmp_path).record_cash("real", event_id="deposit", delta="1000", broker_available_after="3200",
                                       effective_at=CUTOFF, known_at=CUTOFF)
    publish(tmp_path, "active", "intact")
    with TestClient(create_app(tmp_path, scenario_executor=OfflineExecutor())) as api:
        result = submit(api, target_id=SYMBOL, as_of=CUTOFF)
        url = f"/api/research/{SYMBOL}/proposals/{result}"
        opened = api.get(url).json()
        baseline = opened["baseline"]
        doc = {**opened["dossier"], "version": "review", "fundamental_gate": "pass", "thesis_status": "intact",
               "constraint_basis": {"fundamental_gate": {"evidence_refs": ["notice"]},
                                    "thesis_status": {"rationale": "已复核行业公告"}},
               "invalidation_triggers": []}
        draft = {"dossier": doc, "subjective": {**TERMS, "target_fraction": "1"}}
        for cap in (100, 200):
            draft["subjective"]["max_shares"] = cap
            reply = api.post(url + "/preview", json=draft)
            assert reply.is_success, reply.text
            trial = reply.json()
            assert not trial["gaps"], trial["gaps"]
            assert trial["before"]["quantity"] == 0 and trial["after"]["quantity"] == cap, trial["after"]["comparison"]
            assert trial["before"]["account_snapshot_id"] == trial["after"]["account_snapshot_id"]
            assert trial["before"]["snapshot_id"] == trial["after"]["snapshot_id"]
        draft["dossier"]["valid_until"] = None
        incomplete = api.post(url + "/preview", json=draft).json()
        assert incomplete["before"]["quantity"] == 0 and incomplete["after"] is None and incomplete["gaps"]
        api.post(url + "/save", json=dict(group="both", value=draft, baseline=baseline)).raise_for_status()
        assert api.get(url).json()["dossier"]["valid_until"] is None
        after = api.delete(url, params={"group": "dossier"}).json()
        assert after["reviews"]["dossier"] is None and after["reviews"]["subjective"]
        assert api.get(f"/api/research/{SYMBOL}/drafts", params={"version":"review"}).json() is None
        assert api.get("/api/plans").json() == []
        assert api.get(f"/api/research/{SYMBOL}/dossiers").json()["version"] == "active"


def test_reopen_reads_edits_from_the_existing_draft_resource(tmp_path, clock):
    _seed_trend(tmp_path, "real")
    with TestClient(create_app(tmp_path, scenario_executor=OfflineExecutor())) as api:
        result = submit(api, target_id=SYMBOL, as_of=CUTOFF)
        url = f"/api/research/{SYMBOL}/proposals/{result}"
        drafts = f"/api/research/{SYMBOL}/drafts"
        markdown = f'---\nsource_result_id: "{result}"\nfundamental_gate: fail\n---\n手工正文'
        api.post(drafts, json={"version": "manual", "markdown": markdown}).raise_for_status()
        opened = api.get(url).json()
        assert opened["dossier"]["version"] == "manual" and opened["dossier"]["body"] == "手工正文"
        saved = api.post(url + "/save", json=dict(group="dossier", value=opened["dossier"],
                                                baseline=opened["baseline"])).json()
        api.post(drafts, json={"version": "manual", "markdown": markdown.replace("手工正文", "另一页改动")}).raise_for_status()
        response = api.post(url + "/confirm", json=dict(group="dossier", baseline=saved["baseline"],
                                                       review=saved["reviews"]["dossier"], confirmed_by="陈"))
        assert response.is_client_error and "草稿已更改" in response.text
        reopened = api.get(url).json()
        assert reopened["dossier"]["body"] == "另一页改动" and reopened["reviews"]["dossier"] is None


def test_proposals_follow_each_stock_and_result_across_a_new_delivery(tmp_path):
    from test_pipeline_stock import AS_OF, observation

    bank = "600036.SH"
    rows = [observation("daily_bar", AS_OF[:10], {"close": 100})]
    app = create_app(tmp_path, research_provider=lambda _: {"observations": rows}, clock=lambda: AS_OF)
    with TestClient(app) as api:
        api.post("/api/watchlist", json={"symbol": bank}).raise_for_status()
        urls = {}
        for symbol, cap in ((SYMBOL, 200), (bank, 500)):
            result = submit(api, target_id=symbol)
            url = urls[symbol] = f"/api/research/{symbol}/proposals/{result}"
            opened = api.get(url).json()
            assert opened["inputs"]["symbol"] == symbol and opened["reviews"]["subjective"] is None
            api.post(url + "/save", json=dict(group="subjective", value={"max_shares": cap},
                                             baseline=opened["baseline"])).raise_for_status()
        rows[0]["value"]["close"] = 101
        second = submit(api, target_id=SYMBOL)
        new = api.get(f"/api/research/{SYMBOL}/proposals/{second}").json()
        assert new["inputs"]["parent_result_id"] == urls[SYMBOL].split("/")[-1]
        assert new["reviews"]["subjective"] is None
        assert api.get(urls[SYMBOL]).json()["subjective"] == {"max_shares": 200}
        api.delete(urls[SYMBOL], params={"group": "subjective"}).raise_for_status()
        assert api.get(urls[bank]).json()["subjective"] == {"max_shares": 500}

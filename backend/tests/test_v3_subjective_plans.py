from fastapi.testclient import TestClient

from roll.v3.web import create_app
from test_v3_decision_flow import clock
from test_v3_plan import SYMBOL


URL = f"/api/account/real/subjective-plans/{SYMBOL}"
TERMS = dict(entry_low="10", entry_high="11", target_fraction="0.3", max_shares=200,
             stop_loss="8", take_profit="13", valid_until="2026-12-20T15:00:00+08:00",
             invalidation=dict(field="thesis_status", operator="==", value="broken", action="exit"))


def test_confirm_reviewed_terms_and_reopen_revision_without_replacing_the_current_plan(tmp_path, clock):
    with TestClient(create_app(tmp_path)) as api:
        draft = dict(terms=TERMS, previous_version=None)
        response = api.put(URL + "/draft", json=draft)
        assert response.is_success, response.text
        assert api.get(URL).json()["draft"]["terms"]["max_shares"] == 200
        first = api.post(URL + "/confirm", json={**draft, "confirmed_by": "林"}).json()
        assert first["confirmed_by"] == "林"
        assert api.get(URL).json()["associated"] is False
        assert api.get("/api/watchlist").json()[0]["tracking_mode"] == "observe"
        assert api.get("/api/plans").json() == []
        assert api.put(URL + "/association", json={"associated": True}).is_success
        clock[0] = "2026-11-28T16:00:00+08:00"
        revision = dict(terms={**TERMS, "max_shares": 100}, previous_version=first["version"])
        assert api.put(URL + "/draft", json=revision).is_success
        state = api.get(URL).json()
        assert state["associated"] and state["current"] == first
        assert state["draft"]["terms"]["max_shares"] == 100
        assert api.get(URL.replace("/real/", "/shadow/")).json()["current"] is None
        changed = {**revision, "terms": {**TERMS, "max_shares": 400}, "confirmed_by": "李"}
        assert api.post(URL + "/confirm", json=changed).is_client_error
        second = api.post(URL + "/confirm", json={**revision, "confirmed_by": "李"}).json()
        assert second["previous_version"] == first["version"]
        state = api.get(URL).json()
        assert state["current"] == second and state["associated"] and state["draft"] is None
        assert state["versions"] == [second, first]
        assert api.get(URL, params={"as_of": first["effective_at"]}).json()["current"] == first
        assert api.put(URL + "/draft", json=revision).is_client_error


def test_preview_requires_complete_reviewable_terms_and_preserves_partial_draft(tmp_path, clock):
    with TestClient(create_app(tmp_path)) as api:
        draft = dict(terms={"entry_low": "10"}, previous_version=None)
        assert api.put(URL + "/draft", json=draft).is_success
        invalid = dict(terms={**TERMS, "entry_high": "7"}, previous_version=None)
        response = api.post(URL + "/preview", json=invalid)
        assert response.status_code == 400 and "入场区间" in response.text
        assert api.post(URL + "/confirm", json={**draft, "confirmed_by": "林"}).is_client_error
        assert api.get(URL).json()["draft"]["terms"] == {"entry_low": "10"}
        assert api.get(URL).json()["versions"] == []


def test_readding_stock_requires_explicit_reassociation_and_keeps_prior_version(tmp_path, clock):
    with TestClient(create_app(tmp_path)) as api:
        draft = dict(terms=TERMS, previous_version=None)
        api.put(URL + "/draft", json=draft).raise_for_status()
        current = api.post(URL + "/confirm", json={**draft, "confirmed_by": "林"}).json()
        api.put(URL + "/association", json={"associated": True}).raise_for_status()
        clock[0] = "2026-11-28T16:00:00+08:00"
        api.delete("/api/watchlist/" + SYMBOL).raise_for_status()
        api.post("/api/watchlist", json={"symbol": SYMBOL}).raise_for_status()
        state = api.get(URL).json()
        assert not state["associated"] and state["current"] == current
        assert api.get(URL, params={"as_of": current["effective_at"]}).json()["associated"]


def test_preview_and_confirm_manual_candidate_with_a_frozen_account_without_strategy_admission(tmp_path, clock):
    from test_v3_decision_flow import publish
    from test_v3_plan import _seed_trend

    _seed_trend(tmp_path, "real")
    publish(tmp_path, "manual-dossier", "intact")
    draft = dict(terms={**TERMS, "target_fraction": "1", "max_shares": 100}, previous_version=None)
    with TestClient(create_app(tmp_path)) as api:
        response = api.post(URL + "/preview", json=draft)
        assert response.is_success, response.text
        trial = response.json()
        assert trial["before"]["quantity"] == 0
        assert trial["plan"]["quantity"] == 100 and trial["plan"]["action"] == "BUY"
        for key in ("snapshot_id", "account_snapshot_id"):
            assert trial["before"][key] == trial[key] == trial["after"][key]
        assert api.get("/api/plans").json() == []
        assert api.get(URL).json()["current"] is None
        api.put(URL + "/draft", json=draft).raise_for_status()
        version = api.post(URL + "/confirm", json={**draft, "confirmed_by": "林"}).json()
        assert api.post("/api/plans/compare", json={"symbols": [SYMBOL]}).json()["plans"][0]["quantity"] == 0
        api.put(URL + "/association", json={"associated": True}).raise_for_status()
        response = api.post("/api/plans/confirm", json={"symbols": [SYMBOL], "confirm_symbols": [SYMBOL]})
        assert response.is_success, response.text
        plan, = response.json()["confirmed"]
        assert plan["quantity"] == 100 and plan["subjective_plan"] == version
        assert plan["strategy_version"] is None
        assert plan["candidates"][0]["source"] == "主观预案"
        assert plan["candidates"][0]["validation"] == "人工设定"
        assert plan["dossier_version"] == "manual-dossier"

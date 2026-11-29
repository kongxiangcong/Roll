"""Replay published decisions after effective terms have changed, with external access disabled."""
import socket

from fastapi.testclient import TestClient

from roll.v3.web import create_app
from test_v3_decision_flow import clock, publish
from test_v3_plan import SYMBOL, _seed_trend
from test_v3_plan_revision import post_plan


def test_replay_old_and_new_decisions_without_network_or_models(tmp_path, clock, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("离线重放不得访问网络或模型")

    version = _seed_trend(tmp_path, "paper")
    request = {"book_id": "paper", "symbols": [SYMBOL], "simulated": True, "strategy_versions": [version]}
    publish(tmp_path, "approved", "intact", extra=f"strategy_whitelist: [{version}]")
    with TestClient(create_app(tmp_path, research_executor=None, scenario_executor=forbidden)) as client:
        confirmed = client.post("/api/plans/confirm", json={**request, "confirm_symbols": [SYMBOL]})
        assert confirmed.is_success, confirmed.text
        first, = confirmed.json()["confirmed"]
        clock[0] = "2026-11-27T17:01:00+08:00"
        publish(tmp_path, "invalidated", "broken")
        second = post_plan(client, "recheck", request)
        assert first["action"] == "BUY" and second["action"] != "BUY"
        monkeypatch.setattr(socket.socket, "connect", forbidden)
        for plan in (first, second):
            response = client.get(f"/api/plans/{plan['plan_id']}/replay")
            assert response.is_success, response.text
            replay = response.json()
            assert replay["matches"] and replay["differences"] == {}
            for key in ("action", "quantity", "cash_reserved", "reasons", "snapshot_id", "account_snapshot_id",
                        "dossier_version", "strategy_version", "budget_id", "confirmation_status", "comparison"):
                assert replay["recomputed"][key] == plan[key]


def test_replay_reports_a_discrepancy_and_preserves_read_access_for_incomplete_receipts(tmp_path, clock):
    from roll.v3.storage import database

    version = _seed_trend(tmp_path, "paper")
    publish(tmp_path, "active", "intact", extra=f"strategy_whitelist: [{version}]")
    request = {"book_id": "paper", "symbols": [SYMBOL], "simulated": True, "strategy_versions": [version]}
    with TestClient(create_app(tmp_path)) as api:
        original = post_plan(api, "recheck", request)
        path = "/api/plans/" + original["plan_id"]
        with database(tmp_path, write=True) as db:
            db.execute("UPDATE plan_revision SET payload=json_set(payload,'$.quantity',999) WHERE plan_id=?",
                       (original["plan_id"],))
        report = api.get(path + "/replay").json()
        assert report["differences"] == {"quantity": {"published": 999, "recomputed": original["quantity"]}}
        assert report["matches"] is False
        assert report["inputs"]["data"]["snapshot_id"] == original["snapshot_id"]
        assert report["inputs"]["account"]["risk_budget"]["budget_id"] == original["budget_id"]
        with database(tmp_path, write=True) as db:
            db.execute("UPDATE plan_revision SET payload=json_remove(payload,'$.decision_input_id') WHERE plan_id=?",
                       (original["plan_id"],))
        assert api.get(path).json()["plan_id"] == original["plan_id"]
        unavailable = api.get(path + "/replay")
        assert unavailable.is_client_error and "缺少冻结裁决输入" in unavailable.text


def test_confirmed_portfolio_replays_each_stock_with_the_same_shared_allocation(tmp_path, clock):
    from roll.v3.account import AccountLedger
    from roll.v3.market import append_observations
    from roll.v3.research import ResearchDossiers
    from test_v3_subjective_plans import TERMS

    bank = "600036.SH"
    _seed_trend(tmp_path, "real")
    AccountLedger(tmp_path).record_cash("real", event_id="deposit", delta=3000, broker_available_after=5200,
                                        effective_at=clock[0], known_at=clock[0])
    copper = publish(tmp_path, "approved", "intact")
    dossiers = ResearchDossiers(tmp_path)
    dossiers.import_draft(bank, copper["markdown"], version="bank-reviewed")
    dossiers.publish(bank, "bank-reviewed", "审阅人")
    append_observations(tmp_path, [dict(symbol=bank, series="daily_bar", trade_date="2026-11-27", source="bank",
        received_at=clock[0], payload=dict(close=10, trading_status="trading"))])
    with TestClient(create_app(tmp_path)) as api:
        api.post("/api/watchlist", json={"symbol": bank}).raise_for_status()
        for symbol in (bank, SYMBOL):
            path = f"/api/account/real/subjective-plans/{symbol}"
            draft = dict(terms={**TERMS, "max_shares": 100}, previous_version=None)
            api.put(path + "/draft", json=draft).raise_for_status()
            api.post(path + "/confirm", json={**draft, "confirmed_by": "林"}).raise_for_status()
            api.put(path + "/association", json={"associated": True}).raise_for_status()
        both = [bank, SYMBOL]
        result = api.post("/api/plans/confirm", json={"symbols": both, "confirm_symbols": both})
        assert result.is_success, result.text
        plans = result.json()["confirmed"]
        assert [p["quantity"] for p in plans] == [100, 100]
        assert len({p["decision_input_id"] for p in plans}) == 1
        for plan in plans:
            response = api.get(f"/api/plans/{plan['plan_id']}/replay")
            assert response.is_success, response.text
            replay = response.json()
            assert replay["matches"], replay["differences"]
            assert replay["inputs"]["buy_symbols"] == both
            assert replay["inputs"]["allocate_shared"] is True
            assert replay["recomputed"]["subjective_plan"] == plan["subjective_plan"]


def test_recompute_an_original_stage_b_receipt_from_its_referenced_snapshots(tmp_path, monkeypatch):
    import json
    from pathlib import Path
    from roll.v3.plan import generate_plans
    from roll.v3.storage import database, json_text
    from test_v3_plan import CUTOFF

    version = _seed_trend(tmp_path, "shadow-trend")
    # Recreate the fixture market and account. The receipt itself was published by 23f129a.
    generate_plans(tmp_path, book_id="shadow-trend", simulated=True, strategy_versions=[version],
                   allow_price_only=True, as_of=CUTOFF, publish=False)
    row = json.loads((Path(__file__).parent / "fixtures" / "stage_b_plan_revision.json").read_text())
    original = row["payload"]
    columns = ", ".join(row)
    placeholders = ", ".join("?" for _ in row)
    with database(tmp_path, write=True) as db:
        db.execute(f"INSERT INTO plan_revision ({columns}) VALUES ({placeholders})",
                   tuple({**row, "payload": json_text(original)}.values()))

    def forbidden(*args, **kwargs):
        raise AssertionError("历史回放须离线")

    with TestClient(create_app(tmp_path, research_executor=forbidden, scenario_executor=forbidden)) as api:
        monkeypatch.setattr(socket.socket, "connect", forbidden)
        replay = api.get(f"/api/plans/{original['plan_id']}/replay")
        assert replay.is_success, replay.text
        report = replay.json()
        assert report["matches"], report["differences"]
        assert report["recomputed"]["decision_rules_version"] == "after-close-p0-p4-v1"
        assert report["recomputed"]["cash_reserved"] == "1105.01"
        assert report["recomputed"]["quantity"] == 100
        assert report["recomputed"]["reasons"] == original["reasons"]
        assert report["inputs"]["account"]["snapshot_id"] == original["account_snapshot_id"]

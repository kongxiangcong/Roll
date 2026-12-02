from fastapi.testclient import TestClient

from roll.v3.account import AccountLedger, PositionLot
from roll.v3.web import create_app


def test_sync_refreshes_a_held_stock_outside_the_watchlist(tmp_path):
    held = "600519.SH"
    cutoff = "2026-11-27T19:00:00+08:00"
    AccountLedger(tmp_path).initialize("real", cash=10000,
        lots=[PositionLot("private-lot", held, 100, known_sellable=100)], effective_at=cutoff, known_at=cutoff)
    def disclosure(request):
        return {"materials": [dict(kind="directory", symbol=s, title="季度报告", locator="目录第1行",
                                  source="交易所", document_id=s + ":q3", received_at=cutoff)
                              for s in request.get("watch_symbols", [])]}
    app = create_app(tmp_path, research_provider=disclosure, clock=lambda: cutoff)
    with TestClient(app) as client:
        result = client.post("/api/research/sync", json={})
        assert result.status_code == 200, result.text
        receipt = result.json()
        assert receipt["stock_status"][held]["new_disclosure"]
        assert held in {row["symbol"] for row in receipt["watchlist"]["rows"]}
        assert receipt["followups"][held] == [] and receipt["conditions"][held] == []
        assert all(check["attempt_id"] is None for check in receipt["layers"].values())


def test_sync_notices_existing_public_import_before_stock_research(tmp_path):
    from test_v3_market_research import import_and_freeze, observation
    from test_v3_research_tasks import AS_OF, SYMBOL, material_file, start

    snapshot = import_and_freeze(tmp_path, [observation(SYMBOL, "2025-07-21", 21.5)],
                                 start="2025-07-21", end="2025-07-21")
    start(tmp_path, snapshot, "--material", material_file(tmp_path, "年度报告", excerpt="分部收入和利润"))
    with TestClient(create_app(tmp_path, research_provider=lambda _: {}, clock=lambda: AS_OF)) as client:
        receipt = client.post("/api/research/sync", json={}).json()
        assert receipt["stock_status"][SYMBOL]["new_disclosure"]
        assert client.post("/api/research/sync", json={}).json()["ingestion"]["appended"] == 0


def test_same_empty_inputs_keep_the_immediate_result_reference(tmp_path):
    app = create_app(tmp_path, research_provider=lambda _: {}, clock=lambda: "2026-11-27T18:00:00+08:00")
    with TestClient(app) as client:
        initial = client.post("/api/research/sync", json={}).json()
        repeated = client.post("/api/research/sync", json={}).json()
        assert repeated["request_id"] != initial["request_id"]
        for name, check in repeated["layers"].items():
            assert check["status"] == "insufficient_evidence" and check["attempt_id"] is None
            assert check["result_id"] == initial["layers"][name]["result_id"]

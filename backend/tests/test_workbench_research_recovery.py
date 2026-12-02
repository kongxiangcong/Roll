from multiprocessing import get_context
from threading import Event
from time import monotonic, sleep

from fastapi.testclient import TestClient

from roll.v3.research_scenarios import OfflineExecutor
from roll.v3.web import create_app
from test_v3_research_concurrency import _sync_until_stopped
from test_v3_research_pipeline import CUTOFF, index_observation

MARKET = {"target_type": "market", "target_id": "CN"}


def submit_short(client):
    response = client.post("/api/research/run", json=MARKET)
    assert response.is_success, response.text
    return response.json()["layers"]["market_short"]["attempt_id"]


def delivery(client, attempt):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        receipt = client.get("/api/research/attempts/" + attempt).json()
        if receipt["status"] not in ("pending", "running"):
            assert receipt["status"] == "delivered", receipt
            return receipt["result_id"]
        sleep(.03)
    raise AssertionError("Timed out waiting for offline research")


def test_startup_restores_interrupted_research_and_retries_from_http(tmp_path):
    context = get_context("spawn")
    reader, writer = context.Pipe(duplex=False)
    process = context.Process(target=_sync_until_stopped, args=(tmp_path, writer))
    process.start()
    try:
        assert reader.poll(10)
        queued = reader.recv()
    finally:
        process.terminate()
        process.join(5)
        reader.close()
        writer.close()
    with TestClient(create_app(tmp_path, clock=lambda: CUTOFF)) as client:
        layer = client.get("/api/research/results").json()["layers"]["market_short"]
        assert layer["attempt"] is None and layer["latest_check"]["attempt_status"] == "interrupted"
        assert client.get("/api/research/attempts/" + queued).json()["status"] == "interrupted"
        fresh = submit_short(client)
        assert fresh != queued
        assert delivery(client, fresh)


def test_older_delivery_is_only_in_history_after_a_newer_workbench_finishes(tmp_path):
    started, release = Event(), Event()
    engine = OfflineExecutor()
    rows = [index_observation(99)]

    def execute(request):
        if request["public_input"]["observations"][0]["value"]["close"] == 99:
            started.set()
            assert release.wait(15)
        return engine(request)

    def app():
        return create_app(tmp_path, clock=lambda: CUTOFF, scenario_executor=execute,
                          research_provider=lambda _: {"observations": rows})
    with TestClient(app()) as older, TestClient(app()) as newer:
        first = submit_short(older)
        try:
            assert started.wait(3)
            rows[:] = [index_observation(101)]
            second_id = delivery(newer, submit_short(newer))
        finally:
            release.set()
        first_id = delivery(older, first)
        view = older.get("/api/research/results", params={"include_history": True}).json()
        assert view["layers"]["market_short"]["current"]["result_id"] == second_id
        ids = {r["result_id"] for r in view["history"] if r["scenario_id"] == "market_short"}
        assert ids == {first_id, second_id}

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from roll.v3.research_pipeline import OfflineExecutor, ResearchService
from test_v3_research_pipeline import CUTOFF, index_observation, run_short


@pytest.mark.parametrize("later_cutoff", [CUTOFF, "2026-11-21T19:00:00+08:00"])
def test_late_delivery_preserves_newest_current_and_frozen_parent(tmp_path, later_cutoff):
    hold, release = Event(), Event()
    engine = OfflineExecutor()
    source = [index_observation()]
    def executor(request):
        if request["public_input"]["observations"][0]["value"]["close"] == 99:
            hold.set()
            assert release.wait(15)
        return engine(request)
    service = ResearchService(tmp_path, executor=executor, provider=lambda _: {"observations": source})
    first = run_short(service)
    source[:] = [index_observation(99)]
    with ThreadPoolExecutor() as pool:
        older = pool.submit(run_short, service)
        try:
            assert hold.wait(5)
            source[:] = [index_observation(101)]
            newer = service.run(target_type="market", target_id="CN", scenario_id="market_short", as_of=later_cutoff)
        finally:
            release.set()
        old = older.result()
    assert service.current("CN", "market_short")["result_id"] == newer["result_id"]
    assert service.replay(old["result_id"])["parent_result_id"] == first["result_id"]
    assert newer["parent_result_id"] == first["result_id"]


def test_simultaneous_local_run_returns_existing_running_attempt(tmp_path):
    hold, release = Event(), Event()
    engine = OfflineExecutor()
    def executor(request):
        if not hold.is_set():
            hold.set()
            assert release.wait(15)
        return engine(request)
    service = ResearchService(tmp_path, executor=executor, provider=lambda _: {"observations": [index_observation()]})
    with ThreadPoolExecutor() as pool:
        first = pool.submit(run_short, service)
        try:
            assert hold.wait(5)
            joined = run_short(service)
            assert joined["status"] == "running"
        finally:
            release.set()
        assert joined["attempt_id"] == first.result()["attempt_id"]
    assert engine.calls == 1
    assert service.sync_log()[-1]["decision_reason"] == "single_flight"


def test_sync_and_local_runs_join_pending_and_running_then_reuse(tmp_path):
    from test_pipeline_horizons import months, observation
    hold, release = Event(), Event()
    engine = OfflineExecutor()
    rows = months("macro:tsf_yoy", range(12), start=2025) + [index_observation(),
            observation("valuation:000300.SH:pe_ttm", "2026-11-20", 20, "倍"),
            observation("macro:cn10y", "2026-11-20", 2)]
    def executor(request):
        if request["public_input"]["scenario_id"] == "market_mid":
            hold.set()
            assert release.wait(15)
        return engine(request)
    service = ResearchService(tmp_path, executor=executor, provider=lambda _: {"observations": rows})
    try:
        sync = service.sync(as_of=CUTOFF)
        assert hold.wait(5)
        for scenario, state in (("market_mid", "running"), ("market_short", "pending")):
            check = sync["layers"][scenario]
            joined = service.run(target_type="market", target_id="CN", scenario_id=scenario, as_of=CUTOFF)
            assert joined["attempt_id"] == check["attempt_id"]
            assert service.attempt(joined["attempt_id"])["status"] == state
    finally:
        release.set()
    for scenario in ("market_long", "market_mid", "market_short"):
        assert service.wait(sync["layers"][scenario]["attempt_id"], timeout=5)["status"] == "delivered"
    again = service.sync(as_of=CUTOFF)
    for scenario in ("market_long", "market_mid", "market_short"):
        assert again["layers"][scenario]["decision_reason"] == "reused"
        assert again["layers"][scenario]["result_id"] == service.current("CN", scenario)["result_id"]
    assert again["ingestion"]["appended"] == 0
    assert again["ingestion"]["max_seq"] == sync["ingestion"]["max_seq"]
    assert engine.calls == 3 and len(service.tasks()) == 3


def test_followups_use_one_scenario_read_only_context_and_independent_history(tmp_path):
    from test_pipeline_horizons import months, observation
    rows = months("macro:tsf_yoy", range(12), start=2025) + [index_observation(),
            observation("valuation:000300.SH:pe_ttm", "2026-11-20", 20, "倍"),
            observation("macro:cn10y", "2026-11-20", 2)]
    service = ResearchService(tmp_path, provider=lambda _: {"observations": rows})
    def run(**kw):
        return service.run(target_type="market", target_id="CN", as_of=CUTOFF, **kw)
    long, mid, short = run()
    questions = [("广度如何？", short), ("信用需求呢？", mid), ("估值如何？", long),
                 ("跨期分歧呢？", short), ("广度如何？", short)]
    answers = []
    for question, reference in questions:
        answer = run(question=question)
        assert answer["scenario_id"] == reference["scenario_id"] and answer["parent_result_id"] is None
        answers.append(answer)
    assert {r["result_id"] for r in answers[3]["public_input"]["canonical_context"]} == {
        long["result_id"], mid["result_id"], short["result_id"]}
    assert len(set(r["attempt_id"] for r in answers)) == 5
    assert service.history("CN", thread_kind="adhoc") == answers[::-1]
    assert service.replay(answers[0]["result_id"]) == answers[0]
    rows.append({**index_observation(102), "period_date": "2026-11-23",
                 "received_at": "2026-11-23T18:00:00+08:00", "available_at": "2026-11-23T18:00:00+08:00"})
    next_day = service.run(target_type="market", target_id="CN", as_of="2026-11-23T19:00:00+08:00")
    assert next_day[2]["parent_result_id"] == short["result_id"] and next_day[1]["result_id"] == mid["result_id"]
    assert service.history("CN", scenario_id="market_short") == [next_day[2], short]


def test_sync_receipt_reopens_with_frozen_foreground_reports(tmp_path):
    rows = [index_observation()]
    service = ResearchService(tmp_path, provider=lambda _: {"observations": rows})
    sync = service.sync(as_of=CUTOFF)
    service.wait(sync["layers"]["market_short"]["attempt_id"], timeout=5)
    assert ResearchService(tmp_path).sync_receipt(sync["request_id"]) == sync


def _sync_until_stopped(directory, connection):
    from test_pipeline_horizons import months
    rows = months("macro:tsf_yoy", range(12), start=2025) + [index_observation()]
    def blocked(request):
        Event().wait(45)
        return OfflineExecutor()(request)
    service = ResearchService(directory, executor=blocked, provider=lambda _: {"observations": rows})
    sync = service.sync(as_of=CUTOFF)
    connection.send(sync["layers"]["market_short"]["attempt_id"])
    connection.close()
    Event().wait(45)


def test_pending_scenario_recovers_after_process_exit_and_retries_frozen_input(tmp_path):
    from multiprocessing import get_context
    context = get_context("spawn")
    reader, writer = context.Pipe(duplex=False)
    process = context.Process(target=_sync_until_stopped, args=(tmp_path, writer))
    process.start()
    try:
        assert reader.poll(10)
        queued = reader.recv()
        reopened = ResearchService(tmp_path)
        assert reopened.attempt(queued)["status"] == "pending"
        assert reopened.recover_orphans() == []
    finally:
        process.terminate()
        process.join(5)
        writer.close()
        reader.close()
    assert queued in {r["attempt_id"] for r in reopened.recover_orphans()}
    assert reopened.attempt(queued)["status"] == "interrupted"
    assert reopened.retry(queued)["precomputed_metrics"]

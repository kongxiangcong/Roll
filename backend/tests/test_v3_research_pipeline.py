from roll.v3.research_pipeline import ResearchService

CUTOFF = "2026-11-20T19:00:00+08:00"


def index_observation(value=100):
    return dict(series="index:000300.SH", value={"close": value, "amount": 1000},
                period_date="2026-11-20", source="exchange", locator="index file#300",
                unit="points", basis_version="official-v1", disclosed_at=CUTOFF,
                received_at=CUTOFF, available_at=CUTOFF)


def run_short(service, **kwargs):
    return service.run(target_type="market", target_id="CN", scenario_id="market_short",
                       as_of=CUTOFF, **kwargs)


def test_market_result_replays_frozen_evidence_after_reopening_offline(tmp_path):
    seen = []
    def source(request):
        seen.append(request)
        return {"observations": [index_observation()]}
    result = run_short(ResearchService(tmp_path, provider=source, clock=lambda: CUTOFF))
    replay = ResearchService(tmp_path).replay(result["result_id"])
    assert replay == result
    assert replay["public_input"]["observations"][0]["value"]["close"] == 100
    assert replay["basis_date"] == "2026-11-20"
    assert replay["raw_reply"]["scenario_id"] == "market_short"
    assert replay["snapshot_id"] and replay["attempt_id"]
    assert seen[0]["target_id"] == "CN"


def test_executor_receives_one_frozen_request_and_only_readable_evidence(tmp_path):
    from roll.v3.research_pipeline import OfflineExecutor
    engine = OfflineExecutor()
    requests = []
    def executor(request):
        requests.append(request)
        return engine(request)
    result = run_short(ResearchService(tmp_path, provider=lambda _: {"observations": [index_observation()]},
                                       executor=executor))
    request, = requests
    public = result["public_input"]
    assert public == request["public_input"]
    assert request["schema"]["additionalProperties"] is False
    assert request["prompt"] and request["model_id"]
    assert set(f["kind"] for f in result["payload"]["findings"]) == {"fact", "interpretation"}
    assert public["evidence_ids"] == [public["observations"][0]["id"]]
    assert public["precomputed_metrics"] == result["precomputed_metrics"]
    assert result["payload"]["hypotheses"][0]["counter_evidence_condition"]


def test_invalid_reply_preserves_current_and_traces_its_failed_attempt(tmp_path):
    from roll.v3.research_pipeline import OfflineExecutor
    source = {"observations": [index_observation()]}
    engine = OfflineExecutor()
    def executor(request):
        reply = engine(request)
        if engine.calls == 2:
            reply["findings"][0]["evidence_refs"] = ["directory-only"]
        return reply
    service = ResearchService(tmp_path, provider=lambda _: source, executor=executor)
    first = run_short(service)
    source["observations"] = [index_observation(99)]
    failed = run_short(service)
    assert failed["status"] == "failed"
    assert service.attempt(failed["attempt_id"])["error"]
    assert service.current("CN", "market_short")["result_id"] == first["result_id"]
    assert service.sync_log()[-1]["attempt_id"] == failed["attempt_id"]
    assert service.tasks()[0]["scenario_id"] == "market_short"
    assert service.attempt(first["attempt_id"])["result_id"] == first["result_id"]


def test_partial_pool_requests_only_missing_sessions_and_freezes_import_gaps(tmp_path):
    requests = []
    def provider(request):
        requests.append(request)
        return {"observations": [index_observation()],
                "gaps": [{"series":"market:breadth", "reason":"source_unconnected",
                          "required_evidence":"导入股票池成员和收盘数据"}]}
    service = ResearchService(tmp_path, provider=provider)
    run_short(service)
    report = run_short(service, refresh_range=("2026-11-19", "2026-11-19"))
    missing = requests[-1]["missing_sessions"]["index:000300.SH"]
    assert "2026-11-19" in missing and "2026-11-20" not in missing
    gap = next(g for g in report["gaps"] if g["series"] == "market:breadth")
    assert gap["required_evidence"] == "导入股票池成员和收盘数据"
    assert gap["question"] == "市场参与广度" and gap["blocking"]


def test_readable_materials_and_cleaned_tags_keep_the_original_reply(tmp_path):
    from roll.v3.research_pipeline import OfflineExecutor
    text = {"title":"成分公告", "source":"exchange", "locator":"公告第2页", "document_id":"notice-1",
            "received_at":CUTOFF, "excerpt":"本期样本覆盖发生变化。"}
    engine = OfflineExecutor()
    def executor(request):
        reply = engine(request)
        reply["findings"][0]["evidence_refs"] = [request["public_input"]["materials"][0]["id"]]
        reply["hypotheses"][0]["depends_on"] = ["market:breadth", "invented"]
        return reply
    service = ResearchService(tmp_path, executor=executor, provider=lambda _: {
        "observations":[index_observation()], "materials":[text, {**text, "excerpt":"%PDF-1.7 data"}]})
    report = run_short(service)
    material, = report["public_input"]["materials"]
    assert material["content"] == text["excerpt"]
    assert "invented" in report["raw_reply"]["hypotheses"][0]["depends_on"]
    assert report["payload"]["hypotheses"][0]["depends_on"] == ["market:breadth"]
    assert service.attempt(report["attempt_id"])["removed_dependency_tags"] == ["invented"]


def test_task_listing_distinguishes_read_only_deliveries(tmp_path):
    service = ResearchService(tmp_path, provider=lambda _: {"observations":[index_observation()]})
    result = run_short(service)
    task, = service.tasks()
    assert task["kind"] == "scenario"
    assert task["target_id"] == "CN" and task["thread_kind"] == "canonical"
    assert task["latest_attempt"]["result_id"] == result["result_id"]


def test_extra_decision_field_records_failed_attempt_and_keeps_first_result(tmp_path):
    from roll.v3.research_pipeline import OfflineExecutor
    engine = OfflineExecutor()
    def executor(request):
        reply = engine(request)
        if engine.calls == 2:
            reply["fundamental_gate"] = "pass"
        return reply
    service = ResearchService(tmp_path, provider=lambda _: {"observations": [index_observation(100 + engine.calls)]},
                              executor=executor)
    first = run_short(service)
    receipt = run_short(service)
    assert receipt["status"] == "failed"
    assert "fundamental_gate" in receipt["error"]
    assert first == service.current("CN", "market_short")

from threading import Event, Thread

from roll.v3.research_pipeline import ResearchService, OfflineExecutor
from test_pipeline_horizons import months, observation

CUTOFF = "2025-12-20T18:00:00+08:00"
CREDIT = "macro:tsf_yoy"


def stock_row(symbol):
    return {**observation("daily_bar", "2025-12-19", {"close": 100}, {"price": "CNY"}), "symbol": symbol}


class TrackingExecutor(OfflineExecutor):
    def __init__(self):
        super().__init__()
        self.pause = None
        self.started, self.release = Event(), Event()
        self.fail = False
        self.scenarios = []

    def __call__(self, request):
        public = request["public_input"]
        self.scenarios.append(public["scenario_id"])
        if self.pause == public["scenario_id"]:
            self.started.set()
            assert self.release.wait(15)
            if self.fail:
                raise ValueError("模拟故障")
        reply = super().__call__(request)
        if public["target_type"] == "stock":
            reply["hypotheses"] = [dict(id="credit", proposition="信用向订单传导", status="pending_evidence",
                expected_signal="订单增加", counter_evidence_condition="订单减少", next_check_event="下期披露",
                depends_on=[CREDIT] if public["target_id"] == "600362.SH" else [])]
        return reply


def test_raw_credit_update_marks_only_matching_stock_and_consumes_only_frozen_version(tmp_path):
    engine = TrackingExecutor()
    stock, other = "600362.SH", "600150.SH"
    rows = [stock_row(stock), stock_row(other)]
    service = ResearchService(tmp_path, provider=lambda _: {"observations": rows}, executor=engine)
    def run(target, **kw):
        return service.run(target_type="stock", target_id=target, as_of=CUTOFF, **kw)
    first = run(stock)
    run(other)
    assert run(stock)["result_id"] == first["result_id"]
    assert not service.stock_status(stock, as_of=CUTOFF)["stale_by_upstream"]
    rows.extend(months(CREDIT, range(12), start=2025))
    service.run(target_type="market", target_id="CN", as_of=CUTOFF, scenario_id="market_mid")
    assert service.stock_status(stock, as_of=CUTOFF)["stale_by_upstream"]
    assert not service.stock_status(other, as_of=CUTOFF)["stale_by_upstream"]
    engine.pause = "stock_recheck"
    results = []
    worker = Thread(target=lambda: results.append(run(stock)))
    worker.start()
    try:
        assert engine.started.wait(5)
        rows.append(dict(rows[-1], value=50, revision="final"))
        service.run(target_type="market", target_id="CN", as_of=CUTOFF, scenario_id="market_mid")
    finally:
        engine.release.set()
        worker.join(5)
    assert results[0]["status"] == "delivered"
    assert service.stock_status(stock, as_of=CUTOFF)["stale_by_upstream"]
    assert run(stock)["status"] == "delivered"
    assert not service.stock_status(stock, as_of=CUTOFF)["stale_by_upstream"]


def test_sync_exposes_new_credit_before_paused_market_success_or_failure(tmp_path):
    from roll.v3.watchlist import add_watchlist

    stock, other = "600362.SH", "600150.SH"
    add_watchlist(tmp_path, other)
    engine = TrackingExecutor()
    cutoff = "2026-02-20T18:00:00+08:00"
    rows = [stock_row(stock), stock_row(other), *months(CREDIT, range(12), start=2025),
            observation("index:000300.SH", "2026-02-13", {"close": 100}, "点"),
            observation("valuation:000300.SH:pe_ttm", "2026-02-13", 20, "倍"),
            observation("macro:cn10y", "2026-02-13", 2)]
    service = ResearchService(tmp_path, provider=lambda _: {"observations": rows}, executor=engine)
    baseline = service.run(target_type="market", target_id="CN", as_of=cutoff)
    for symbol in (stock, other):
        service.run(target_type="stock", target_id=symbol, as_of=cutoff)
    original = {r["scenario_id"]: r for r in baseline}
    engine.scenarios.clear()
    engine.pause = "market_mid"
    for period, value, failed in [("2026-01-01", 15, False), ("2026-02-01", 18, True)]:
        engine.fail = failed
        engine.release.clear()
        engine.started.clear()
        rows.append(observation(CREDIT, period, value))
        sync = service.sync(as_of=cutoff)
        try:
            assert engine.started.wait(5)
            assert sync["stock_status"][stock]["stale_by_upstream"]
            assert not sync["stock_status"][other]["stale_by_upstream"]
            layers = sync["layers"]
            mid = layers["market_mid"]
            assert mid["precomputed_metrics"]["series"][CREDIT]["current"] == value
            for layer in ("market_long", "market_short"):
                assert (layers[layer]["decision_reason"], layers[layer]["basis_date"]) == ("reused", original[layer]["basis_date"])
            assert service.current("CN", "market_mid")["result_id"] == original["market_mid"]["result_id"]
        finally:
            engine.release.set()
        receipt = service.wait(mid["attempt_id"], timeout=10)
        if failed:
            assert receipt["status"] == "failed"
            assert service.stock_status(stock, as_of=cutoff)["stale_by_upstream"]
        else:
            result = service.replay(receipt["result_id"])
            assert result["parent_result_id"] == original["market_mid"]["result_id"]
            original["market_mid"] = result
            service.run(target_type="stock", target_id=stock, as_of=cutoff)
            assert not service.stock_status(stock, as_of=cutoff)["stale_by_upstream"]
    assert engine.scenarios == ["market_mid", "stock_recheck", "market_mid"]


def test_stock_click_freezes_newly_fetched_dependency_on_the_same_attempt(tmp_path):
    engine = TrackingExecutor()
    stock = "600362.SH"
    source = [stock_row(stock)]
    def provider(request):
        allowed = {dep["series"] for dep in request["dependencies"]}
        return {"observations": [r for r in source if r["series"] in allowed]}

    service = ResearchService(tmp_path, provider=provider, executor=engine)
    args = dict(target_type="stock", target_id=stock, as_of=CUTOFF)
    first = service.run(**args)
    assert service.run(**args)["result_id"] == first["result_id"]
    source.extend(months(CREDIT, range(12), start=2025))
    follow = service.run(**args)
    assert follow["parent_result_id"] == first["result_id"]
    assert follow["public_input"]["observations"][-1]["series"] in ("daily_bar", CREDIT)
    assert any(r["series"] == CREDIT for r in follow["public_input"]["observations"])


def test_native_industry_update_marks_an_active_sector_hypothesis(tmp_path):
    from roll.v3.market import append_observations
    from test_pipeline_stock import AS_OF, INDUSTRY, STOCK, market_fixture

    _, rows = market_fixture()
    service = ResearchService(tmp_path, provider=lambda _: {"observations": rows})
    first = service.run(target_type="stock", target_id=STOCK, as_of=AS_OF)
    assert any("industry:" + INDUSTRY in h["depends_on"] for h in first["payload"]["hypotheses"])
    assert not service.stock_status(STOCK, as_of=AS_OF)["stale_by_upstream"]
    append_observations(tmp_path, [
        dict(series="daily_bar", symbol=INDUSTRY, trade_date="2026-11-27", source="exchange",
             source_ref="exchange#close", available_at="2026-11-27T16:00:00+08:00", received_at="2026-11-27T16:00:00+08:00", payload={"close": 321})])
    reminder = service.stock_status(STOCK, as_of="2026-11-27T18:00:00+08:00")
    assert reminder["stale_by_upstream"]
    assert list(reminder["updates"]) == ["industry:" + INDUSTRY]


def test_stock_card_reminders_use_displayed_head_waterline(tmp_path):
    from fastapi.testclient import TestClient
    from roll.v3.web import create_app

    stock = "600362.SH"
    app = create_app(tmp_path, research_provider=lambda _: {"observations": [stock_row(stock)]},
                     clock=lambda: "2025-12-19T18:00:00+08:00")
    with TestClient(app) as client:
        # The explicit cutoff differs from the default view clock.
        app.state.research_service.run(target_type="stock", target_id=stock, as_of=CUTOFF)
        card = client.get("/api/research/results", params={"target_type": "stock", "target_id": stock}).json()
        head = card["layers"]["stock_initial"]["current"]
        replay = client.get("/api/research/results", params={"result_id": head["result_id"]}).json()
        assert card["stock_status"]["consumed_waterline"] == replay["public_input"]["snapshot"]["max_seq"] > 0

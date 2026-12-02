from roll.v3.market import append_observations
from roll.v3.research_pipeline import ResearchService
from test_v3_etf import ingest, observation


def test_short_report_reads_local_etf_splits_and_source_versions(tmp_path):
    cutoff = "2026-11-27T20:00:00+08:00"
    ingest(tmp_path, observation("etf_shares", "2026-11-26", "100", "szse", received_at=cutoff),
           observation("etf_shares", "2026-11-27", "210", "szse", received_at=cutoff),
           observation("etf_nav", "2026-11-27", "1.5", "fuyao", received_at=cutoff),
           observation("etf_split", "2026-11-27", "2", "fund_manager", received_at=cutoff))
    append_observations(tmp_path, [dict(series="daily_bar", symbol="000300.SH", trade_date="2026-11-27",
                                        source="exchange", received_at=cutoff, available_at=cutoff,
                                        payload={"close": 100})])
    service = ResearchService(tmp_path, clock=lambda: cutoff)
    result = service.run(target_type="market", target_id="CN", as_of=cutoff, scenario_id="market_short")
    assert result["precomputed_metrics"]["etf_flow"]["windows"]["1"] == {"fund_count": 1, "amount_cny": 15}
    evidence = next(row for row in result["public_input"]["observations"] if row["series"] == "market:etf_flow")
    assert {item["source"] for item in evidence["inputs"]} == {"szse", "fuyao", "fund_manager"}
    assert all(item["source_ref"] and item["received_at"] for item in evidence["inputs"])


def test_stock_freezes_readable_documents_from_existing_dossier_tasks(tmp_path):
    from test_v3_market_research import import_and_freeze, observation as stock_price
    from test_v3_research_tasks import AS_OF, SYMBOL, material_file, start

    snapshot = import_and_freeze(tmp_path, [stock_price(SYMBOL, "2025-07-21", 21.5)],
                                 start="2025-07-21", end="2025-07-21")
    document = material_file(tmp_path, "年度报告", excerpt="自产铜分部毛利增加")
    start(tmp_path, snapshot, "--material", document)
    service = ResearchService(tmp_path, clock=lambda: AS_OF)
    stock = dict(target_type="stock", target_id=SYMBOL)
    earlier = service.run(**stock, as_of="2025-07-23T20:00:00+08:00")
    assert not earlier["public_input"]["materials"]
    result = service.run(**stock, as_of=AS_OF)
    material, = result["public_input"]["materials"]
    assert material["content"] == "自产铜分部毛利增加" and material["locator"] == "第三节"
    assert all(g["series"] != "stock:financial_disclosure" for g in result["gaps"])


def test_local_index_close_becomes_readable_at_actual_receipt(tmp_path):
    received = "2026-11-27T18:00:00+08:00"
    append_observations(tmp_path, [dict(series="daily_bar", symbol="000300.SH", trade_date="2026-11-26",
                                        source="fuyao", source_ref="local:index-kline", received_at=received,
                                        payload={"close": "100"})])
    service = ResearchService(tmp_path, clock=lambda: received)
    market = dict(target_type="market", target_id="CN", scenario_id="market_short")
    assert service.run(**market, as_of="2026-11-27T17:00:00+08:00")["status"] == "insufficient_evidence"
    live = service.run(**market, as_of=received)
    assert live["status"] == "delivered"
    quote, = live["public_input"]["observations"]
    assert quote["available_at"] is None and quote["selected_available_at"] == quote["received_at"]
    assert service.run(**market, as_of=received, purpose="STRICT_HISTORICAL_AS_OF")["status"] == "insufficient_evidence"


def test_first_market_request_consumes_the_providers_native_quotes(tmp_path):
    cutoff = "2026-11-27T18:00:00+08:00"
    native = dict(series="daily_bar", symbol="000300.SH", trade_date=cutoff[:10], source="exchange",
                  source_ref="daily:000300", received_at=cutoff, payload={"close": 200})
    service = ResearchService(tmp_path, provider=lambda _: {"native_observations": [native]}, clock=lambda: cutoff)
    result = service.run(target_type="market", target_id="CN", scenario_id="market_short", as_of=cutoff)
    assert result["status"] == "delivered"
    row, = result["public_input"]["observations"]
    assert (row["series"], row["value"]["close"], row["locator"]) == ("index:000300.SH", 200, "daily:000300")


def test_one_provider_batch_keeps_each_stocks_disclosures_with_its_issuer(tmp_path):
    cutoff = "2026-11-27T18:00:00+08:00"
    documents = [dict(target_id=s, document_id=s+"-Q3", title="季度报告", source="交易所", received_at=cutoff,
                      locator="分部表第2页", excerpt="分部利润") for s in ["600362.SH", "600519.SH"]]
    service = ResearchService(tmp_path, provider=lambda _: {"materials": documents}, clock=lambda: cutoff)
    result = service.run(target_type="stock", target_id="600362.SH", as_of=cutoff)
    assert [m["document_id"] for m in result["public_input"]["materials"]] == ["600362.SH-Q3"]


def test_short_headline_dates_the_index_and_breadth_session_when_optional_flow_is_newer(tmp_path):
    from test_pipeline_horizons import observation

    cutoff = "2026-11-27T18:00:00+08:00"
    rows = [observation("index:000300.SH", "2026-11-26", {"close": 200}, "点"),
            observation("market:etf_flow", "2026-11-27", {"flows_cny": {"510300.SH": 10}}, "元")]
    result = ResearchService(tmp_path, provider=lambda _: {"observations": rows}).run(
        target_type="market", target_id="CN", scenario_id="market_short", as_of=cutoff)
    assert result["basis_date"] == result["precomputed_metrics"]["period_date"] == "2026-11-26"


def test_v1_snapshot_preserves_its_original_unknown_availability_gap(tmp_path):
    from roll.v3.market import prepare_snapshot, persist_snapshot, read_snapshot, utc_timestamp

    cutoff = "2026-11-27T18:00:00+08:00"
    append_observations(tmp_path, [dict(series="daily_bar", symbol="000300.SH", trade_date="2026-11-26",
                                        source="exchange", received_at=cutoff, payload={"close": 100})])
    selection = prepare_snapshot(tmp_path, as_of=cutoff, use_mode="LIVE_RUN", scope=[
        dict(series="daily_bar", symbol="000300.SH", start="2026-11-26", end="2026-11-26")])
    old = persist_snapshot(tmp_path, {**selection, "selection_rules_version": "research-period-v1",
                                     "requested_at": utc_timestamp(cutoff)})["snapshot_id"]
    assert read_snapshot(tmp_path, old)["observations"] == []

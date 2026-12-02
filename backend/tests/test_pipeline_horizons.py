"""Market horizon acceptance through the local research service."""
from datetime import date
import pytest

from roll.v3.research_pipeline import ResearchService


def observation(series, period, value, unit="%", basis="v1"):
    stamp = period + "T18:00:00+08:00"
    return dict(series=series, source="local", locator=f"local/{series}/{period}", unit=unit,
                period_date=period, disclosed_at=stamp, available_at=stamp, received_at=stamp,
                basis_version=basis, value=value, available_evidence="official announcement")


def months(series, values, start=2024, unit="%"):
    return [observation(series, date(start + i // 12, i % 12 + 1, 1).isoformat(), value, unit)
            for i, value in enumerate(values)]


def run(service, scenario="market_mid", cutoff="2026-11-28"):
    return service.run(target_type="market", target_id="CN", scenario_id=scenario,
                       as_of=cutoff + "T20:00:00+08:00")


def test_mid_credit_streak_and_unconfirmed_demand(tmp_path):
    credit = "macro:tsf_yoy"
    rows = months(credit, [8] * 9 + [7, 8, 9])
    result = run(ResearchService(tmp_path, provider=lambda _: {"observations": rows}), cutoff="2024-12-06")
    metric = result["precomputed_metrics"]["series"][credit]
    assert metric["period_date"] == "2024-12-01" and metric["disclosed_at"] == rows[-1]["disclosed_at"]
    assert (metric["previous"], metric["current"], metric["direction"], metric["streak"]) == (8, 9, "up", 2)
    assert metric["comparable_months"] == 12
    assert any("传导待核验" in f["statement"] for f in result["payload"]["findings"])


def test_basis_break_and_missing_month_limit_only_the_affected_series(tmp_path):
    credit = months("macro:tsf_yoy", range(12))
    m1 = months("macro:m1_yoy", [1, 4, 6], start=2024)
    m1[-1]["basis_version"] = "new_definition"
    demand = months("macro:pmi_new_orders", [51, 52, 53, 54], unit="点")
    rows = credit + m1 + [demand[0], demand[2], demand[3]]
    service = ResearchService(tmp_path, provider=lambda _: {"observations": rows})
    result = run(service, cutoff="2024-12-06")
    assert result["precomputed_metrics"]["series"]["macro:m1_yoy"]["previous"] is None
    assert result["precomputed_metrics"]["series"]["macro:pmi_new_orders"]["streak"] == 1
    gap = next(g for g in result["gaps"] if g["series"] == "macro:m1_yoy")
    assert gap["reason"] == "incomparable_basis" and not gap["blocking"]
    rows.extend([{**r, "basis_version": "new_definition"} for r in m1[:-1]])
    amended = run(service, cutoff="2024-12-06")
    assert amended["precomputed_metrics"]["series"]["macro:m1_yoy"]["previous"] == 4
    assert all(g["series"] != "macro:m1_yoy" for g in amended["gaps"])


def test_long_synchronized_units_percentiles_and_two_drivers(tmp_path):
    pe = months("valuation:000300.SH:pe_ttm", [20] * 12 + [25] * 83 + [20], start=2017, unit="倍")
    yields = months("macro:cn10y", [1] * 12 + [2] * 83 + [3], start=2017)
    rows = pe + yields
    service = ResearchService(tmp_path, provider=lambda _: {"observations": rows})
    result = run(service, "market_long", "2024-12-06")
    value = result["precomputed_metrics"]["erp"]
    assert value["current"] == pytest.approx(.02)
    assert value["delta_ep"] == pytest.approx(.01) and value["negative_delta_y10y"] == pytest.approx(-.01)
    assert value["change"] == pytest.approx(0, abs=1e-10)
    window = value["seven_years"]
    assert (window["start"], window["end"], window["covered_months"]) == ("2018-01-01", "2024-12-01", 84)
    assert window["percentile"] == 1
    assert value["full_history"]["percentile"] == pytest.approx(84/96)
    assert any("估值" in f["statement"] for f in result["payload"]["findings"])


def test_market_panorama_delivers_independent_horizons_in_order(tmp_path):
    rows = months("macro:tsf_yoy", range(12))
    rows += [observation("valuation:000300.SH:pe_ttm", "2024-12-06", 20, "倍"),
             observation("macro:cn10y", "2024-12-06", 2),
             observation("market:breadth", "2024-12-06",
                         {"pool": "本地池", "members": ["A"], "bars": {"A": {"close": 1, "pre_close": 2}}}, "元")]
    service = ResearchService(tmp_path, provider=lambda _: {"observations": rows})
    results = service.run(target_type="market", target_id="CN", as_of="2024-12-06T20:00:00+08:00")
    assert [r["scenario_id"] for r in results] == ["market_long", "market_mid", "market_short"]
    assert [r["basis_date"] for r in results] == ["2024-12-06", "2024-12-01", "2024-12-06"]
    assert all(r["payload"]["findings"] and r["snapshot_id"] for r in results)
    assert results[2]["precomputed_metrics"]["breadth"]["declining_share"] == 1
    assert any("七年" in g["required_evidence"] for g in results[0]["gaps"])


def test_repeated_checks_only_refresh_changed_layers_and_replay_revisions(tmp_path):
    rows = months("macro:tsf_yoy", [5] * 9 + [6, 7, 8])
    service = ResearchService(tmp_path, provider=lambda _: {"observations": rows})
    first = run(service, cutoff="2024-12-10")
    again = run(service, cutoff="2024-12-12")
    assert again["result_id"] == first["result_id"] and service.sync_log()[-1]["decision_reason"] == "reused"
    assert service.executor.calls == 1
    corrected = {**rows[-2], "value": 12, "received_at": "2024-12-13T17:00:00+08:00",
                 "available_at": "2024-12-13T17:00:00+08:00", "locator": "central-bank/correction"}
    rows[:] = [corrected]
    amended = run(service, cutoff="2024-12-14")
    diff = amended["payload"]["diff_from_previous"]
    assert diff["change_type"] == "revised_rerun" and diff["previous_result_id"] == first["result_id"]
    assert "2024-11-01" in str(diff["changed_points"]) and "central-bank/correction" in str(diff["changed_points"])
    assert amended["precomputed_metrics"]["series"]["macro:tsf_yoy"]["direction"] == "down"
    assert service.replay(first["result_id"])["precomputed_metrics"]["series"]["macro:tsf_yoy"]["streak"] == 3
    rows[:] = [observation("macro:tsf_yoy", "2025-01-01", 13)]
    next_period = run(service, cutoff="2025-01-09")
    assert next_period["payload"]["diff_from_previous"]["change_type"] == "partial_rerun"
    assert service.executor.calls == 3


def test_optional_reading_alone_delivers_gap_without_model_then_restores(tmp_path):
    rows = months("macro:m1_yoy", [2, 3])
    service = ResearchService(tmp_path, provider=lambda _: {"observations": rows})
    gap = run(service, cutoff="2024-12-06")
    assert gap["status"] == "insufficient_evidence" and gap["attempt_id"] is None
    assert service.replay(gap["result_id"])["gaps"] and service.executor.calls == 0
    assert service.current("CN", "market_mid") is None
    rows.extend(months("macro:tsf_yoy", [5] * 11))
    short = run(service, cutoff="2024-12-06")
    assert short["status"] == "insufficient_evidence" and service.executor.calls == 0
    assert any("12" in g["required_evidence"] for g in short["gaps"])
    rows.append(observation("macro:tsf_yoy", "2024-12-01", 6))
    restored = run(service, cutoff="2024-12-06")
    assert restored["status"] == "delivered" and service.executor.calls == 1


def test_mid_optional_inflation_rate_currency_and_effective_policy(tmp_path):
    rows = months("macro:tsf_yoy", range(12))
    rows += months("macro:cpi_yoy", [2, 3]) + months("macro:ppi_yoy", [1, -1])
    period = "2024-12-02"
    rows += [observation("macro:cn10y", period, 2), observation("macro:us10y", period, .04, "decimal"),
             observation("macro:usd_cny", period, 7.2, "CNY/USD"),
             observation("policy:notice", period, {"measure": "调降费率", "target": "试点企业",
                                                   "effective_at": "2025-01-01"}, "原文")]
    result = run(ResearchService(tmp_path, provider=lambda _: {"observations": rows}), cutoff="2024-12-06")
    metrics = result["precomputed_metrics"]
    assert metrics["cpi_minus_ppi"]["current"] == pytest.approx(.04)
    assert metrics["cpi_minus_ppi"]["change"] == pytest.approx(.03)
    assert metrics["cn_us_10y_spread"]["current"] == pytest.approx(-.02)
    assert metrics["usd_cny"]["current"] == 7.2
    assert metrics["basis_date"] == "2024-12-01"
    assert "2025-01-01" in str(result["payload"]["findings"])


def test_long_optional_sensitivities_and_verified_earnings_price_components(tmp_path):
    day = "2024-12-02"
    rows = [observation("valuation:000300.SH:pe_ttm", "2024-11-01", 20, "倍"),
            observation("macro:cn10y", "2024-11-01", 2), observation("valuation:000300.SH:pe_ttm", day, 25, "倍"),
            observation("macro:cn10y", day, 2), observation("risk:gpr", day, 125, "点"),
            observation("valuation:000300.SH:pe_ex_financial", day, 10, "倍")]
    for d, earnings, price in [("2024-11-01", 5, 100), (day, 8, 200)]:
        for suffix, number in [("earnings", earnings), ("price", price)]:
            rows.append(observation("valuation:000300.SH:" + suffix, d, number, "元"))
    service = ResearchService(tmp_path, provider=lambda _: {"observations": rows})
    result = run(service, "market_long", "2024-12-06")
    metrics = result["precomputed_metrics"]
    assert metrics["erp"]["components"] == pytest.approx({"earnings": .015, "price": -.025})
    assert metrics["valuation_variants"]["valuation:000300.SH:pe_ex_financial"]["erp"] == pytest.approx(.08)
    assert any(f["dimension"] == "外部不确定性" and "125" in f["statement"] for f in result["payload"]["findings"])
    latest_earnings, latest_price = rows[-2:]
    rows[:] = [{**latest_price, "basis_version": "other"}]
    amended = run(service, "market_long", "2024-12-06")
    assert amended["precomputed_metrics"]["erp"]["components"] is None
    rows[:] = [latest_price, {**latest_earnings, "value": None}]
    missing = run(service, "market_long", "2024-12-06")
    assert missing["precomputed_metrics"]["erp"]["components"] is None


def test_required_fetch_failure_preserves_result_and_retries_on_next_request(tmp_path):
    rows = months("macro:tsf_yoy", range(12))
    source = {"observations": rows}
    service = ResearchService(tmp_path, provider=lambda _: source)
    first = run(service, cutoff="2024-12-06")
    source.update(observations=[], gaps=[dict(series="macro:tsf_yoy", reason="fetch_failed")])
    failed = run(service, cutoff="2024-12-07")
    assert failed["result_id"] == first["result_id"] and failed["basis_date"] == first["basis_date"]
    check = service.sync_log()[-1]
    assert check["decision_reason"] == "fetch_failed" and check["gaps"][0]["retry_next_check"]
    assert service.current("CN", "market_mid") == first and service.executor.calls == 1
    source.update(observations=[observation("macro:tsf_yoy", "2025-01-01", 9)], gaps=[])
    restored = run(service, cutoff="2025-01-06")
    assert restored["result_id"] != first["result_id"] and restored["basis_date"] == "2025-01-01"


@pytest.mark.parametrize("field", ["calc_version", "prompt_version", "executor_model_id"])
def test_each_method_upgrade_is_named_and_only_effective_on_trigger(tmp_path, field):
    from dataclasses import replace
    from roll.v3.research_scenarios import MID, OfflineExecutor, SCENARIOS

    rows = months("macro:tsf_yoy", range(12))
    source = lambda _: {"observations": rows}
    first = run(ResearchService(tmp_path, provider=source), cutoff="2024-12-06")
    catalog = dict(SCENARIOS)
    engine = OfflineExecutor()
    if field == "executor_model_id":
        engine.model_id = "offline@v2"
    else:
        catalog[MID.scenario_id] = replace(MID, **{field: "market_mid@v2"})
    service = ResearchService(tmp_path, provider=source, executor=engine, scenarios=catalog)
    assert service.current("CN", "market_mid") == first and engine.calls == 0
    upgraded = run(service, cutoff="2024-12-07")
    assert upgraded["result_id"] != first["result_id"] and engine.calls == 1
    check = service.sync_log()[-1]
    assert check["decision_reason"] == "method_upgrade_rerun" and field in str(check["changed_points"])
    assert field in str(upgraded["payload"]["diff_from_previous"]["changed_points"])


def test_reordered_materials_reuse_but_same_document_correction_locates_source(tmp_path):
    rows = months("macro:tsf_yoy", range(12))
    materials = [dict(title=t, locator=f"第{x}表", document_id=t, excerpt=f"说明{x}", source="官方公告",
                      received_at="2024-12-02T18:00:00+08:00") for x, t in enumerate(("甲", "乙"))]
    service = ResearchService(tmp_path, provider=lambda _: {"observations": rows, "materials": materials})
    original = run(service, cutoff="2024-12-06")
    materials.reverse()
    unchanged = run(service, cutoff="2024-12-07")
    assert unchanged["result_id"] == original["result_id"]
    materials[0] = {**materials[0], "excerpt": "修正后的说明"}
    correction = run(service, cutoff="2024-12-08")
    diff = correction["payload"]["diff_from_previous"]
    assert diff["change_type"] == "revised_rerun"
    assert "官方公告" in str(diff["changed_points"]) and "第1表" in str(diff["changed_points"])


def test_missing_monthly_values_break_continuity_without_filling(tmp_path):
    rows = months("macro:tsf_yoy", [4, 5, None] + [6] * 9)
    result = run(ResearchService(tmp_path, provider=lambda _: {"observations": rows}), cutoff="2024-12-06")
    assert result["status"] == "insufficient_evidence"
    metric = result["precomputed_metrics"]["series"]["macro:tsf_yoy"]
    assert metric["comparable_months"] == 9 and metric["streak"] == 8


def test_recheck_uses_original_snapshot_for_unchanged_failed_execution(tmp_path):
    from roll.v3.research_scenarios import OfflineExecutor

    class OnceInvalid(OfflineExecutor):
        def __call__(self, request):
            reply = super().__call__(request)
            if self.calls == 1:
                reply["unsupported_field"] = True
            return reply

    rows = months("macro:tsf_yoy", range(12))
    service = ResearchService(tmp_path, provider=lambda _: {"observations": rows}, executor=OnceInvalid())
    failed = run(service, cutoff="2024-12-06")
    retried = run(service, cutoff="2024-12-08")
    assert retried["snapshot_id"] == failed["snapshot_id"] and retried["status"] == "delivered"
    assert retried["task_id"] == failed["task_id"] and retried["attempt_id"] != failed["attempt_id"]
    assert service.sync_log()[-1]["decision_reason"] == "retry_frozen"


@pytest.mark.parametrize("period,unit", [("2024-12-01", "bp/unknown"), ("2024-12-02", "%")])
def test_unsynchronized_or_unknown_unit_cannot_produce_erp(tmp_path, period, unit):
    rows = [observation("valuation:000300.SH:pe_ttm", "2024-12-01", 20, "倍"),
            observation("macro:cn10y", period, 2, unit)]
    result = run(ResearchService(tmp_path, provider=lambda _: {"observations": rows}), "market_long", "2024-12-06")
    assert result["status"] == "insufficient_evidence" and result["attempt_id"] is None
    assert any(g["blocking"] and "同步" in g["required_evidence"] for g in result["gaps"])


def test_next_daily_update_leaves_both_slower_layers_with_their_basis_dates(tmp_path):
    rows = months("macro:tsf_yoy", range(12))
    rows += [observation("valuation:000300.SH:pe_ttm", "2024-12-05", 20, "倍"),
             observation("macro:cn10y", "2024-12-05", 2),
             observation("index:000300.SH", "2024-12-05", {"close": 100}, "点")]
    service = ResearchService(tmp_path, provider=lambda _: {"observations": rows})
    def panorama(day):
        return service.run(target_type="market", target_id="CN", as_of=day+"T20:00:00+08:00")
    first = panorama("2024-12-05")
    rows[:] = [observation("index:000300.SH", "2024-12-06", {"close": 101}, "点")]
    second = panorama("2024-12-06")
    logs = service.sync_log()[-3:]
    assert [l["decision_reason"] for l in logs] == ["reused", "reused", "partial_rerun"]
    assert [l["basis_date"] for l in logs] == ["2024-12-05", "2024-12-01", "2024-12-06"]
    assert [r["result_id"] for r in second[:2]] == [r["result_id"] for r in first[:2]]
    assert service.executor.calls == 4
    assert len({l["request"]["request_id"] for l in logs}) == 1


def test_optional_monthly_readings_keep_their_release_date_and_comparable_streak(tmp_path):
    rows = months("macro:tsf_yoy", [5]*12) + months("macro:cpi_yoy", [0, 2, 5])
    rows += months("macro:m1_yoy", [9, 7, 5])
    service = ResearchService(tmp_path, provider=lambda _: {"observations": rows})
    result = run(service, cutoff="2024-12-06")
    series = result["precomputed_metrics"]["series"]
    assert series["macro:cpi_yoy"]["disclosed_at"] == "2024-03-01T18:00:00+08:00"
    assert (series["macro:cpi_yoy"]["previous"], series["macro:cpi_yoy"]["streak"]) == (2, 2)
    assert any("M1" in f["statement"] and "下降" in f["statement"] for f in result["payload"]["findings"])


def test_breadth_member_reordering_reuses_aggregate_but_change_of_pool_basis_refreshes(tmp_path):
    day = "2024-12-06"
    breadth = {"pool": "观察池", "members": ["A", "B"], "bars": {
        "A": {"close": 101, "pre_close": 100}, "B": {"close": 99, "pre_close": 100}}}
    row = observation("market:breadth", day, breadth, "家")
    service = ResearchService(tmp_path, provider=lambda _: {"observations": [row]})
    first = run(service, "market_short", day)
    breadth["members"].reverse()
    assert run(service, "market_short", day)["result_id"] == first["result_id"]
    row["basis_version"] = "新成分选择口径"
    updated = run(service, "market_short", day)
    assert updated["result_id"] != first["result_id"]
    assert updated["payload"]["diff_from_previous"]["change_type"] == "revised_rerun"


def test_earlier_run_has_only_cutoff_visible_parent_and_fallback(tmp_path):
    rows = months("macro:tsf_yoy", range(15))
    source = {"observations": rows}
    service = ResearchService(tmp_path, provider=lambda _: source)
    future = run(service, cutoff="2025-03-05")
    earlier = run(service, cutoff="2025-01-05")
    assert earlier["parent_result_id"] is None
    assert earlier["payload"]["diff_from_previous"]["previous_result_id"] is None
    source["gaps"] = [dict(series="macro:tsf_yoy", reason="fetch_failed")]
    assert run(service, cutoff="2025-02-05")["result_id"] == earlier["result_id"]
    assert service.current("CN", "market_mid")["result_id"] == future["result_id"]


def test_partial_fetch_failure_keeps_credit_period_and_updates_new_demand(tmp_path):
    credit, demand = "macro:tsf_yoy", "macro:pmi_new_orders"
    source = {"observations": months(credit, range(12)) + months(demand, range(12), unit="点")}
    service = ResearchService(tmp_path, provider=lambda _: source)
    first = run(service, cutoff="2024-12-05")
    source.update(observations=[observation(demand, "2025-01-01", 53, "点")],
                  gaps=[dict(series=credit, reason="fetch_failed")])
    updated = run(service, cutoff="2025-01-05")
    assert updated["parent_result_id"] == first["result_id"]
    assert updated["precomputed_metrics"]["series"][demand]["current"] == 53
    assert updated["precomputed_metrics"]["series"][credit]["period_date"] == "2024-12-01"
    gap = next(g for g in updated["gaps"] if g["series"] == credit)
    assert gap["retry_next_check"] and gap["treatment"] == "use_dated_prior"


@pytest.mark.parametrize("middle", ["different_basis", "missing_month"])
def test_erp_changes_require_consecutive_comparable_periods(tmp_path, middle):
    rows = []
    for month in (1, 2, 3):
        if month == 2 and middle == "missing_month":
            continue
        period = f"2025-{month:02d}-01"
        for series, value, unit in [("valuation:000300.SH:pe_ttm", 20, "倍"), ("macro:cn10y", 2, "%"),
                                    ("valuation:000300.SH:earnings", 5, "元"), ("valuation:000300.SH:price", 100, "元")]:
            rows.append(observation(series, period, value, unit, "B" if month == 2 else "A"))
    service = ResearchService(tmp_path, provider=lambda _: {"observations": rows})
    erp = run(service, "market_long", "2025-03-05")["precomputed_metrics"]["erp"]
    assert erp["current"] == pytest.approx(.03)
    assert all(erp[k] is None for k in ("change", "delta_ep", "negative_delta_y10y", "components"))


def test_executor_runtime_failure_can_retry_frozen_request(tmp_path):
    from roll.v3.research_scenarios import OfflineExecutor
    calls = []
    def execute(request):
        calls.append(request)
        if len(calls) == 1:
            raise RuntimeError("transport stopped")
        return OfflineExecutor()(request)
    source = {"observations": months("macro:tsf_yoy", range(12))}
    service = ResearchService(tmp_path, provider=lambda _: source, executor=execute)
    failed = run(service, cutoff="2024-12-05")
    assert failed["status"] == "failed"
    assert service.retry(failed["attempt_id"])["status"] == "delivered"
    assert calls[0] == calls[1]

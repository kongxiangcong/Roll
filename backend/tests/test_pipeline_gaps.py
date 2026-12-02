"""Delivery effects of required and optional public series acquisition gaps."""
import pytest

from roll.v3.research_pipeline import ResearchService


@pytest.fixture(params=[("macro:pmi_new_orders", True), ("macro:m1_yoy", False)],
                ids=["required-demand", "optional-m1"])
def dependency(request):
    return request.param


def series_rows(series, count=12):
    rows = []
    for month in range(1, count + 1):
        period = f"2025-{month:02d}-01"
        stamp = period + "T16:00:00+08:00"
        rows.append(dict(series=series, period_date=period, disclosed_at=stamp, received_at=stamp,
                         available_at=stamp, source="official", locator=f"表二/{period}", unit="点",
                         basis_version="official-v1", value=month))
    return rows


def deliver(data_dir, blocked_series, reason, *, prior=False, **details):
    rows = series_rows("macro:tsf_yoy")
    if prior:
        rows.extend(series_rows(blocked_series))
    service = ResearchService(data_dir, provider=lambda _: {
        "observations": rows, "gaps": [dict(series=blocked_series, reason=reason, **details)]})
    result = service.run(target_type="market", target_id="CN", scenario_id="market_mid",
                         as_of="2025-12-31T18:00:00+08:00")
    gap = next(g for g in result["gaps"] if g["series"] == blocked_series)
    return result, gap


def test_not_yet_published_with_valid_prior_keeps_its_period(tmp_path, dependency):
    series, required = dependency
    report, gap = deliver(tmp_path, series, "not_yet_published", prior=True,
                          expected_release_window="2026-01-05 至 2026-01-10")
    assert gap["expected_release_window"] == "2026-01-05 至 2026-01-10"
    assert gap["latest_period"] == "2025-12-01" and not gap["blocking"]
    assert gap["required"] is required
    assert report["precomputed_metrics"]["series"][series]["current"] == 12


def test_unconnected_requires_traceable_import_and_limits_only_that_question(tmp_path, dependency):
    series, required = dependency
    result, gap = deliver(tmp_path, series, "source_unconnected")
    assert gap["blocking"] is required
    assert gap["question"] == ("需求印证" if required else "货币口径")
    assert "period_date" in gap["required_evidence"] and "source" in gap["required_evidence"]
    assert gap["treatment"] == ("block_question" if required else "limit_scope")
    assert result["precomputed_metrics"]["series"]["macro:tsf_yoy"]["current"] == 12
    assert series not in result["precomputed_metrics"]["series"]


def test_fetch_failure_retains_dated_reference_and_marks_next_check_for_retry(tmp_path, dependency):
    series, required = dependency
    result, gap = deliver(tmp_path, series, "fetch_failed", prior=True)
    assert gap["latest_period"] == "2025-12-01"
    assert gap["retry_next_check"] and "重新获取" in gap["required_evidence"]
    assert gap["treatment"] == ("retain_previous_result" if required else "use_dated_prior")
    assert result["precomputed_metrics"]["series"]["macro:tsf_yoy"]["current"] == 12


def test_declared_basis_break_stops_comparison_but_other_series_stays_comparable(tmp_path, dependency):
    series, required = dependency
    report, gap = deliver(tmp_path, series, "incomparable_basis", prior=True)
    assert gap["blocking"] is required and "同口径" in gap["required_evidence"]
    credit = report["precomputed_metrics"]["series"]["macro:tsf_yoy"]
    assert credit["current"] == 12 and credit["previous"] == 11
    metrics = report["precomputed_metrics"]["series"]
    if required:
        assert metrics[series]["current"] == 12 and metrics[series]["previous"] is None
    else:
        assert series not in metrics
    assert len([r for r in report["public_input"]["observations"] if r["series"] == series]) == 12


@pytest.mark.parametrize("prior", [False, True], ids=["no-prior", "expired-prior"])
def test_unpublished_reading_without_valid_baseline_explains_release_window(tmp_path, prior):
    series = "macro:pmi_new_orders"
    result, gap = deliver(tmp_path, series, "not_yet_published", prior=prior,
                          valid_until="2025-12-25T18:00:00+08:00", expected_release_window="一月首周")
    assert gap["blocking"] and gap["expected_release_window"] == "一月首周"
    assert "一月首周" in gap["required_evidence"]
    assert gap["latest_period"] == ("2025-12-01" if prior else None)
    assert series not in result["precomputed_metrics"]["series"]

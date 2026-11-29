import pytest

from roll.v3.market import LIVE_RUN, RECONSTRUCTED_RESEARCH, STRICT_HISTORICAL_AS_OF
from roll.v3.research_pipeline import ResearchService
from test_pipeline_short import observation

DAY = "2026-06-25"
LATER = "2026-06-29T12:00:00+08:00"


def run_version(path, row, purpose, cutoff):
    service = ResearchService(path, provider=lambda _: {"observations": [row]}, clock=lambda: LATER)
    return service.run(target_type="market", target_id="CN", scenario_id="market_short",
                       as_of=cutoff, purpose=purpose)


@pytest.mark.parametrize(("purpose", "hour", "received", "visible"), [
    (LIVE_RUN, "08:55", "08:00", False),
    (LIVE_RUN, "14:59", "08:00", False),
    (LIVE_RUN, "16:05", "08:00", True),
    (STRICT_HISTORICAL_AS_OF, "14:59", "08:00", False),
    (STRICT_HISTORICAL_AS_OF, "16:05", "08:00", True),
    (STRICT_HISTORICAL_AS_OF, "16:05", "later", False),
    (LIVE_RUN, "16:05", "later", False),
    (RECONSTRUCTED_RESEARCH, "16:05", "later", True),
    (RECONSTRUCTED_RESEARCH, "14:59", "later", False),
])
def test_disclosure_precision_and_actual_receipt(tmp_path, purpose, hour, received, visible):
    row = observation("index:000300.SH", DAY, {"close": 100}, "点")
    row.update(disclosed_at=DAY, received_at=LATER if received == "later" else f"{DAY}T{received}:00+08:00",
               available_at=f"{DAY}T08:00:00+08:00", availability_assumption="公布日盘后",
               assumed_available_at=f"{DAY}T15:05:00+08:00", approved_window=[DAY, DAY])
    result = run_version(tmp_path, row, purpose, f"{DAY}T{hour}:00+08:00")
    rows = result["public_input"]["observations"]
    assert bool(rows) == visible
    if visible:
        assert rows[0]["disclosed_at"] == DAY
    if purpose == RECONSTRUCTED_RESEARCH and visible:
        assert rows[0]["received_at"].startswith("2026-06-29")
        assert rows[0]["approved_window"] == [DAY, DAY]
        assert result["header"].startswith("重建研究口径")
        assert "重建研究口径" in result["public_input"]["usage_notice"]
        assert "量化策略回测" in result["public_input"]["usage_notice"]


def test_repeat_acquisition_keeps_original_version_and_exposes_content_hash(tmp_path):
    base = observation("index:000300.SH", DAY, {"close": 100}, "点")
    first = run_version(tmp_path, base, LIVE_RUN, LATER)
    repeat = dict(base, received_at=LATER, available_at=LATER, locator="mirror/path")
    second = run_version(tmp_path, repeat, LIVE_RUN, LATER)
    original = first["public_input"]["observations"][0]
    assert first["public_input"]["snapshot"]["max_seq"] == second["public_input"]["snapshot"]["max_seq"]
    assert second["public_input"]["observations"][0]["received_at"] == original["received_at"]
    assert len(original["content_hash"]) == 64


def test_monthly_refresh_requests_include_three_latest_distinct_periods(tmp_path):
    from test_pipeline_horizons import months

    rows = months("macro:tsf_yoy", range(12))
    seen = []

    def provider(request):
        seen.append(request)
        return {"observations": rows}

    service = ResearchService(tmp_path, provider=provider, clock=lambda: LATER)
    for day in ("2024-12-12", "2024-12-13"):
        service.run(target_type="market", target_id="CN", scenario_id="market_mid", as_of=day + "T18:00:00+08:00")
    assert seen[-1]["revision_periods"]["macro:tsf_yoy"] == ["2024-10-01", "2024-11-01", "2024-12-01"]


def test_late_revision_and_old_result_preserve_both_availability_instants(tmp_path):
    first = observation("index:000300.SH", DAY, {"close": 100}, "点")
    revised = dict(first, value={"close": 110}, received_at=LATER, available_at=LATER, disclosed_at=LATER)
    source = [first]
    service = ResearchService(tmp_path, provider=lambda _: {"observations": source}, clock=lambda: LATER)

    def run(cutoff):
        return service.run(target_type="market", target_id="CN", scenario_id="market_short",
                           purpose=STRICT_HISTORICAL_AS_OF, as_of=cutoff)

    before = run(DAY + "T17:00:00+08:00")
    source.append(revised)
    after = run(LATER)
    historical = run(DAY + "T17:00:00+08:00")
    assert historical["result_id"] == before["result_id"]
    old, new = (result["public_input"]["observations"][0] for result in (before, after))
    assert old["id"] == "obs-" + str(new["supersedes_seq"])
    assert old["available_at"] != new["available_at"]
    assert (old["value"]["close"], new["value"]["close"]) == (100, 110)
    assert ResearchService(tmp_path).replay(before["result_id"])["raw_reply"] == before["raw_reply"]


def test_official_correction_can_restore_an_earlier_value(tmp_path):
    first = observation("index:000300.SH", DAY, {"close": 100}, "点")
    rows = [first]
    service = ResearchService(tmp_path, provider=lambda _: {"observations": rows}, clock=lambda: LATER)

    def run(stamp):
        return service.run(target_type="market", target_id="CN", scenario_id="market_short", as_of=stamp)

    run(first["available_at"])
    for hour, close in ((17, 110), (18, 100)):
        stamp = f"{DAY}T{hour}:00:00+08:00"
        rows.append(dict(first, disclosed_at=stamp, received_at=stamp, available_at=stamp, value={"close": close}))
        final = run(stamp)
    chosen = final["public_input"]["observations"][0]
    assert chosen["value"]["close"] == 100
    assert chosen["supersedes_seq"] == 2


def test_withdrawn_release_is_excluded_without_erasing_old_replay(tmp_path):
    row = observation("index:000300.SH", DAY, {"close": 100}, "点")
    baseline = run_version(tmp_path, row, LIVE_RUN, LATER)
    withdrawn = dict(row, withdrawn=True, available_at=LATER, received_at=LATER)
    result = run_version(tmp_path, withdrawn, LIVE_RUN, LATER)
    assert result["status"] == "insufficient_evidence"
    assert ResearchService(tmp_path).replay(baseline["result_id"])["public_input"]["observations"]


def test_verified_receipt_is_a_new_visibility_version_of_an_unchanged_reading(tmp_path):
    row = observation("index:000300.SH", DAY, {"close": 100}, "点")
    unverified = dict(row, available_evidence=None, reconstruction_only=True)
    older = run_version(tmp_path, unverified, STRICT_HISTORICAL_AS_OF, DAY + "T18:00:00+08:00")
    assert older["status"] == "insufficient_evidence"
    verified = run_version(tmp_path, dict(row, received_at=LATER), STRICT_HISTORICAL_AS_OF, LATER)
    assert verified["status"] == "delivered"
    assert verified["public_input"]["observations"][0]["supersedes_seq"] == 1


def test_material_flag_prevents_reconstruction_only_text_from_entering_live_input(tmp_path):
    row = observation("index:000300.SH", DAY, {"close": 100}, "点")
    material = dict(document_id="r", title="重建报告", source="exchange", locator="p.1", excerpt="重建摘录",
                    reconstruction_only=True, disclosed_at=DAY, received_at=LATER, available_at=LATER)
    service = ResearchService(tmp_path, provider=lambda _: {"observations": [row], "materials": [material]},
                              clock=lambda: LATER)
    result = service.run(target_type="market", target_id="CN", scenario_id="market_short", as_of=LATER)
    assert result["public_input"]["materials"] == []


def test_live_normalized_observation_requires_available_at(tmp_path):
    row = observation("index:000300.SH", DAY, {"close": 100}, "点")
    row["available_at"] = None
    assert not run_version(tmp_path, row, LIVE_RUN, LATER)["public_input"]["observations"]


def test_later_availability_evidence_can_make_a_previously_unusable_release_visible(tmp_path):
    row = observation("index:000300.SH", DAY, {"close": 100}, "点")
    missing = run_version(tmp_path, dict(row, available_at=None), LIVE_RUN, LATER)
    assert missing["status"] == "insufficient_evidence"
    ready = run_version(tmp_path, row, LIVE_RUN, LATER)
    assert ready["status"] == "delivered"


def test_native_macro_without_consumption_time_is_excluded_from_research(tmp_path):
    from roll.v3.market import append_observations
    append_observations(tmp_path, [dict(series="macro:tsf_yoy", symbol="CN", trade_date=DAY, source="official",
        received_at=LATER, payload={"scenario_value": 8})])
    result = ResearchService(tmp_path).run(target_type="market", target_id="CN", as_of=LATER, scenario_id="market_mid")
    assert not result["public_input"]["observations"]


def test_corrected_official_consumption_time_can_advance_availability(tmp_path):
    row = observation("index:000300.SH", DAY, {"close": 100}, "点")
    late = run_version(tmp_path, dict(row, available_at=DAY + "T20:00:00+08:00"),
                       STRICT_HISTORICAL_AS_OF, DAY + "T19:00:00+08:00")
    early = run_version(tmp_path, dict(row, available_at=DAY + "T15:00:00+08:00"),
                        STRICT_HISTORICAL_AS_OF, DAY + "T19:00:00+08:00")
    assert (late["status"], early["status"]) == ("insufficient_evidence", "delivered")
    assert ResearchService(tmp_path).replay(late["result_id"])["public_input"]["observations"] == []

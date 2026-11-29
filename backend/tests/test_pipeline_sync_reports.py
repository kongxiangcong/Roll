"""Global sync returns newly ingested, local deterministic reports before model completion."""
import json
from pathlib import Path

import pytest

from roll.v3.decision_controls import open_condition
from roll.v3.research_pipeline import ResearchService

CUTOFF = "2026-11-27T18:00:00+08:00"
WATCH = "600362.SH"


def test_global_sync_commits_native_batch_before_building_private_reports(tmp_path):
    path = Path(__file__).parent / "fixtures" / "market_industry_2026_11_26.json"
    native = json.loads(path.read_text("utf-8"))
    native.append(dict(series="daily_bar", symbol=WATCH, trade_date="2026-11-26", source="exchange",
                       received_at=CUTOFF, payload={"close": 23.5}))
    native.append(dict(series="etf_nav", symbol="510300.SH", trade_date="2026-11-26", source="fuyao",
                       source_ref="本地净值明细#510300", received_at=CUTOFF, available_at=CUTOFF,
                       available_evidence="已披露", unit="元/份", payload={"value": "3.7", "verified": True}))
    open_condition(tmp_path, "real", WATCH, "question", "核对分部披露", at=CUTOFF)
    seen = []
    def provider(request):
        seen.append(request)
        return {"native_observations": native}
    service = ResearchService(tmp_path, provider=provider, clock=lambda: CUTOFF)
    receipt = service.sync(target_id="CN", as_of=CUTOFF)
    assert len(seen) == 1 and seen[0]["scenario_id"] == "global_sync" and WATCH in seen[0]["watch_symbols"]
    assert receipt["ingestion"]["appended"] == len(native)
    assert receipt["watchlist"]["rows"][0]["close"] == pytest.approx(23.5)
    assert receipt["industry"]["groups"][0]["coverage"]["comparable"] == 1
    assert receipt["etf"]["latest_fields"]["nav"]["trade_date"] == "2026-11-26"
    assert receipt["conditions"][WATCH][0]["reason"] == "核对分部披露"
    assert WATCH in receipt["stock_status"] and receipt["followups"][WATCH] == []
    for layer in receipt["layers"].values():
        if layer.get("attempt_id"):
            service.wait(layer["attempt_id"], timeout=10)


def test_global_revision_updates_one_horizon_and_keeps_old_month_and_judgment(tmp_path):
    def observation(series, period, value, unit):
        stamp = period+"T18:00:00+08:00"
        return dict(series=series, period_date=period, disclosed_at=stamp, received_at=stamp,
                    available_at=stamp, available_evidence="统计公告", source="官方序列",
                    locator=f"发布表/{series}/{period}", basis_version="可比口径", unit=unit, value=value)
    credit = "macro:tsf_yoy"
    months = [f"2025-{m:02}-01" for m in (11, 12)] + [f"2026-{m:02}-01" for m in range(1, 11)]
    rows = [observation(credit, period, value, "%") for period, value in zip(months, [5]*9+[6, 7, 8])]
    rows.extend([observation("valuation:000300.SH:pe_ttm", "2026-11-26", 20, "倍"),
                 observation("macro:cn10y", "2026-11-26", 2, "%"),
                 observation("index:000300.SH", "2026-11-26", {"close": 100}, "点")])
    requests = []
    def provider(request):
        requests.append(request)
        return {"observations": rows}
    service = ResearchService(tmp_path, provider=provider, clock=lambda: CUTOFF)
    baseline = service.sync(as_of="2026-11-26T20:00:00+08:00")
    first = {}
    for name, check in baseline["layers"].items():
        receipt = service.wait(check["attempt_id"], timeout=10)
        first[name] = service.replay(receipt["result_id"])
    correction = {**rows[10], "value": 12, "disclosed_at": CUTOFF, "received_at": CUTOFF,
                  "available_at": CUTOFF, "locator": "乙表/9月勘误"}
    rows[:] = [correction]
    updated = service.sync(as_of=CUTOFF)
    checks = updated["layers"]
    assert [checks[name]["decision_reason"] for name in first] == ["reused", "revised_rerun", "reused"]
    assert len(requests) == 2 and requests[-1]["revision_periods"][credit] == months[-3:]
    assert updated["ingestion"]["appended"] == 1
    new_id = service.wait(checks["market_mid"]["attempt_id"], timeout=10)["result_id"]
    assert service.executor.calls == 4
    reopened = ResearchService(tmp_path)
    original = reopened.replay(first["market_mid"]["result_id"])
    revised = reopened.replay(new_id)
    for result, reading, direction in [(original, 7, "up"), (revised, 12, "down")]:
        metric = result["precomputed_metrics"]["series"][credit]
        assert metric["previous"] == reading and metric["direction"] == direction
        assert metric["comparable_months"] == 12
        selected = [r for r in result["public_input"]["observations"] if r["series"] == credit
                    and r["period_date"] == months[-2]]
        assert len(selected) == 1 and selected[0]["value"] == reading
        if reading == 12:
            assert selected[0]["available_at"].startswith("2026-11-27")
        else:
            assert selected[0]["available_at"].startswith("2026-09-01")
    assert "乙表/9月勘误" in str(revised["payload"]["diff_from_previous"]["changed_points"])
    assert "上升" in original["payload"]["findings"][0]["statement"]
    assert checks["market_mid"]["precomputed_metrics"]["series"][credit]["direction"] == "down"


def test_supplement_fetches_native_catalog_and_identifies_unread_disclosure(tmp_path):
    catalog = dict(kind="directory", symbol=WATCH, title="中期报告", locator="公告目录第7行", source="交易所",
                   document_id="exchange:123", disclosed_at=CUTOFF, received_at=CUTOFF, available_at=CUTOFF)
    def provider(request):
        if "announcement" in request.get("native_series", []):
            return {"materials": [catalog]}
        return {}
    service = ResearchService(tmp_path, provider=provider, clock=lambda: CUTOFF)
    receipt = service.sync(as_of=CUTOFF)
    assert receipt["stock_status"][WATCH]["new_disclosure"]
    assert receipt["ingestion"]["appended"] == 1
    repeat = service.sync(as_of=CUTOFF)
    assert repeat["ingestion"]["appended"] == 0
    assert service.executor.calls == 0

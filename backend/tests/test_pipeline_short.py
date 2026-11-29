"""Fixed-value, offline short-horizon checks at the local service boundary."""
from datetime import date, timedelta

import pytest

from roll.market.calendar import is_session
from roll.v3.research_pipeline import ResearchService


def trading_days(start, count):
    days = []
    day = date.fromisoformat(start)
    while len(days) < count:
        if is_session(day):
            days.append(day.isoformat())
        day += timedelta(days=1)
    return days


def observation(series, day, value, unit):
    return dict(series=series, period_date=day, source="exchange", locator=f"local/{series}/{day}",
                disclosed_at=day + "T16:00:00+08:00", received_at=day + "T16:01:00+08:00",
                available_at=day + "T16:01:00+08:00", unit=unit, basis_version="v1", value=value,
                available_evidence="exchange publication")


def run_short(path, rows, day):
    service = ResearchService(path, provider=lambda request: {"observations": rows, "materials": [], "gaps": []})
    return service.run(target_type="market", target_id="CN", scenario_id="market_short",
                       as_of=day + "T18:00:00+08:00")


def test_short_indices_same_window_and_effective_pool(tmp_path):
    days = trading_days("2026-06-01", 21)
    rows = []
    for i, day in enumerate(days):
        for code, close in (("000300.SH", 100 + i), ("000852.SH", 100 - i)):
            rows.append(observation("index:" + code, day, {"close": close, "amount": 290 if i == 20 else 90},
                                    "index points/CNY"))
    rows.append(observation("market:breadth", days[-1],
                            {"pool": "观察池", "members": ["A", "B", "C", "D"], "bars": {
                                "A": {"close": 20, "pre_close": 19}, "B": {"close": 8, "pre_close": 10},
                                "C": {"close": 7, "pre_close": 7}}}, "CNY"))
    result = run_short(tmp_path, rows, days[-1])
    metrics = result["precomputed_metrics"]
    assert any("40.0%" in f["statement"] for f in result["payload"]["findings"])
    assert metrics["index_returns"]["000300.SH"] == pytest.approx({"1": 1/119, "5": 5/115, "20": .2})
    assert metrics["index_returns"]["000852.SH"] == pytest.approx({"1": -1/81, "5": -5/85, "20": -.2})
    assert metrics["style_spread"] == pytest.approx({"1": 1/119 + 1/81, "5": 5/115 + 5/85, "20": .4})
    assert metrics["amount_change_20d"]["000300.SH"] == pytest.approx(1.9)
    breadth = metrics["breadth"]
    assert (breadth["pool"], breadth["expected_count"], breadth["effective_count"]) == ("观察池", 4, 3)
    assert breadth["advancing_share"] == breadth["declining_share"] == pytest.approx(1/3)


def test_short_reports_visible_financing_and_covered_etf_windows(tmp_path):
    days = trading_days("2026-06-01", 21)
    rows = [observation("index:000300.SH", day, {"close": 100, "amount": 10}, "点、元") for day in days]
    for i, day in enumerate(days):
        funds = {"510300.SH": 10}
        if i > 0:
            funds["510050.SH"] = -2
        rows.append(observation("market:etf_flow", day, {"flows_cny": funds}, "CNY"))
    for i, day in enumerate(days[-3:]):
        row = observation("market:margin_buy", day, {"buy_amount": 30 - i * 10, "turnover": 100}, "CNY")
        if day == days[-1]:
            row["available_at"] = "2026-12-01T09:00:00+08:00"
        rows.append(row)
    rows.append(observation("market:futures_basis", days[-1],
                            {"spot": 100, "future": 101, "dividend": 1, "days_to_expiry": 73}, "点"))
    result = run_short(tmp_path, rows, days[-1])
    metrics = result["precomputed_metrics"]
    text = " ".join(f["statement"] for f in result["payload"]["findings"])
    assert days[-2] in text and "实物申赎" in text and "20.0%" in text
    assert metrics["etf_flow"]["windows"] == {
        "1": {"amount_cny": 8, "fund_count": 2}, "5": {"amount_cny": 40, "fund_count": 2},
        "21": {"amount_cny": 210, "fund_count": 1}}
    assert metrics["financing"] == {"period_date": days[-2], "buy_share": .2, "percentile": .5,
                                    "covered_sessions": 2}
    assert metrics["annualized_basis_ex_dividend"] == pytest.approx(.1)


def test_native_daily_bars_with_decimal_text_are_available_before_supplement(tmp_path):
    from roll.v3.market import append_observations

    days = trading_days("2026-07-01", 2)
    append_observations(tmp_path, [
        {"series": "daily_bar", "symbol": "000300.SH", "trade_date": day, "source": "exchange",
         "source_ref": "exchange daily close", "available_at": day + "T16:00:00+08:00", "received_at": day + "T16:00:00+08:00",
         "unit": {"price": "points"}, "payload": {"close": close}}
        for day, close in zip(days, ("100.00", "105.00"))])
    result = run_short(tmp_path, [], days[-1])
    assert result["precomputed_metrics"]["index_returns"]["000300.SH"]["1"] == pytest.approx(.05)


def test_delivered_index_bars_remain_readable_by_existing_dossier_export(tmp_path):
    from roll.v3.market_research import export_market_research

    days = trading_days("2026-06-01", 6)
    rows = [observation("index:000300.SH", day, {"close": 100 + i}, "点") for i, day in enumerate(days)]
    result = run_short(tmp_path, rows, days[-1])
    exported = export_market_research(tmp_path, "000300.SH", snapshot_id=result["snapshot_id"],
                                      start=days[0], end=days[-1])
    assert exported["securities"]["000300.SH"]["windows"]["5"]["return"] == pytest.approx(.05)


def test_research_uses_locally_registered_exchange_sessions_after_notice_horizon(tmp_path):
    from roll.v3.storage import database

    day = "2027-01-04"
    with database(tmp_path, write=True) as db:
        db.execute("CREATE TABLE market_inputs (series, symbol, trade_date)")
        db.execute("INSERT INTO market_inputs VALUES ('calendar','CN',?)", (day,))
    seen = []
    def acquire(request):
        seen.append(request["missing_sessions"]["index:000300.SH"])
        return {"observations": [observation("index:000300.SH", d, {"close": v}, "点")
                                 for d, v in [("2026-12-31", 100), (day, 103)]]}
    result = ResearchService(tmp_path, provider=acquire).run(
        target_type="market", target_id="CN", scenario_id="market_short", as_of=day + "T18:00:00+08:00")
    assert day in seen[0]
    assert result["precomputed_metrics"]["index_returns"]["000300.SH"]["1"] == pytest.approx(.03)
    assert result["public_input"]["snapshot"]["calendar_extension"] == [day]


def test_etf_flow_uses_adjacent_shares_same_day_nav_and_declared_wide_funds(tmp_path):
    days = trading_days("2026-06-04", 3)
    snapshots = [
        {"510300.SH": {"shares": 100}, "510050.SH": {"shares": 500}},
        {"510300.SH": {"shares": 230, "split_ratio": 2, "nav": 4},
         "510050.SH": {"shares": 505, "nav": 10}},
        {"510300.SH": {"shares": 235, "nav": 3}, "510050.SH": {"shares": 508},
         "510230.SH": {"shares": 10, "nav": 100}},
    ]
    rows = [observation("index:000300.SH", day, {"close": 100}, "点") for day in days]
    for day, funds in zip(days, snapshots):
        rows.append(observation("market:etf_flow", day, {
            "wide_index_funds": ["510300.SH", "510050.SH", "159919.SZ"],
            "funds": funds, "flows_cny": {"510300.SH": 999, "510230.SH": 500, "159919.SZ": -3}},
            "份、元/份、元"))
    report = run_short(tmp_path, rows, days[-1])
    flows = report["precomputed_metrics"]["etf_flow"]
    assert flows["windows"]["1"] == {"amount_cny": 12, "fund_count": 2}
    assert flows["windows"]["5"] == {"amount_cny": None, "fund_count": 0}
    raw_ids = {r["period_date"]: r["id"] for r in report["public_input"]["observations"]
               if r["series"] == "market:etf_flow"}
    assert flows["source_refs"][days[-1]]["510300.SH"] == [raw_ids[days[-2]], raw_ids[days[-1]]]
    previous = run_short(tmp_path, rows, days[-2])
    assert previous["precomputed_metrics"]["etf_flow"]["windows"]["1"] == {"amount_cny": 167, "fund_count": 3}

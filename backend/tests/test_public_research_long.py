from datetime import date, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from roll.market.calendar import is_session
from roll.v3.cli import run
from roll.v3.research_scenarios import OfflineExecutor
from roll.v3.web import create_app


class LongHistory:
    def __init__(self):
        self.now = "2025-12-31T19:00:00+08:00"
        self.days = []
        for year in range(2014, 2026):
            for month in range(1, 13):
                day = date(year, month, 28)
                while not is_session(day):
                    day -= timedelta(days=1)
                self.days.append(day.isoformat())
        self.failed_year = None

    def request(self, req):
        params = req.url.params
        self.now = "2025-12-31T19:01:00+08:00"
        if req.url.host == "fred.stlouisfed.org":
            code = params["id"]
            return httpx.Response(200, text=f"observation_date,{code}\n")
        if req.url.host == "www.csindex.com.cn":
            assert params["indexCode"] == "000300"
            first, last = (date.fromisoformat(params[key]).isoformat() for key in ("startDate", "endDate"))
            data = [{"tradeDate": d.replace("-", ""), "indexCode": "000300", "peg": 25 if
                     (d < "2019" or d == self.days[-1]) else 20, "close": 4068.1}
                    for d in self.days if first <= d <= last]
            return httpx.Response(200, json={"code": "200", "data": data})
        assert req.url.host == "yield.chinabond.com.cn"
        first, last = params["startDate"], params["endDate"]
        if self.failed_year and first[:4] <= self.failed_year <= last[:4]:
            return httpx.Response(429)
        rows = []
        for day in self.days:
            if first <= day <= last:
                level = "1.5" if day == self.days[-1] else "2.0"
                for curve, val in (("中债国债收益率曲线", level), ("中债商业银行普通债收益率曲线(AAA)", "9")):
                    rows.append(f"<tr><td>{curve}</td><td>{day}</td><td>1.3</td><td>{val}</td></tr>")
        return httpx.Response(200, text="<table><tr><th>曲线名称</th><th>日期</th><th>7年</th>"
                              "<th>10年</th></tr>" + "".join(rows) + "</table>")

    def options(self):
        return dict(clock=lambda: self.now, transport=httpx.MockTransport(self.request),
                    scenario_executor=OfflineExecutor())


def test_long_market_web_freezes_two_public_histories_and_cli_replays(tmp_path, monkeypatch):
    monkeypatch.setenv("ROLL_ENV", "production")
    history = LongHistory()
    app = create_app(tmp_path, **history.options())
    with TestClient(app) as client:
        receipt = client.post("/api/research/run", json=dict(target_type="market", target_id="CN",
                                                           question="长期股债估值")).json()
        layer = receipt["layers"]["market_long"]
        if layer.get("attempt_id"):
            app.state.research_service.wait(layer["attempt_id"])
        view = client.get("/api/research/results", params={"include_history": True}).json()
        result = run(["research", "replay", view["followups"][0]["result_id"]], data_dir=tmp_path)
    erp = result["precomputed_metrics"]["erp"]
    assert [erp[key] for key in ("current", "change", "delta_ep", "negative_delta_y10y")] == pytest.approx(
        [.025, -.005, -.010, .005])
    assert erp["seven_years"] == dict(start=history.days[-84], end=history.days[-1], covered_months=84,
                                      expected_months=84, percentile=pytest.approx(1/84))
    assert erp["full_history"] == dict(start=history.days[0], end=history.days[-1], covered_months=144,
                                       expected_months=144, percentile=pytest.approx(61/144))
    rows = result["public_input"]["observations"]
    assert len(rows) == 288
    assert {r["unit"] for r in rows} == {"倍", "小数"}
    assert all(r["disclosed_at"] is None and datetime.fromisoformat(r["received_at"]) ==
               datetime.fromisoformat(history.now) for r in rows)
    assert all(r["locator"].startswith("https://") for r in rows)


def cli_long(path, history, *args):
    return run(["research", "run", "market", "CN", "--scenario", "market_long", *args],
               data_dir=path, **history.options())


def test_history_page_failure_recovers_from_cli_and_previous_result_stays_frozen(tmp_path, monkeypatch):
    monkeypatch.setenv("ROLL_ENV", "production")
    history = LongHistory()
    history.failed_year = "2021"
    partial = cli_long(tmp_path, history)
    previous = partial["precomputed_metrics"]["erp"]["full_history"]
    assert previous["covered_months"] < 144
    assert sum(r["series"] == "valuation:000300.SH:pe_ttm" for r in partial["public_input"]["observations"]) == 144
    assert any(g["series"] == "macro:cn10y" and g["reason"] == "fetch_failed" and "2021" in g["required_evidence"]
               for g in partial["gaps"])
    history.failed_year = None
    recovered = cli_long(tmp_path, history)
    assert recovered["precomputed_metrics"]["erp"]["full_history"]["covered_months"] == 144
    assert recovered["result_id"] != partial["result_id"]
    replay = run(["research", "replay", partial["result_id"]], data_dir=tmp_path)
    assert replay["precomputed_metrics"]["erp"]["full_history"] == previous

    day = history.days[-1]
    following_day = date.fromisoformat(day) + timedelta(days=1)
    historical = ("--as-of", str(following_day) + "T00:00:00+08:00", "--refresh-range", day, day)
    strict = cli_long(tmp_path, history, "--purpose", "STRICT_HISTORICAL_AS_OF", *historical)
    assert strict["public_input"]["observations"] == []
    history.now = "2025-12-31T19:00:00+08:00"
    rebuilt = cli_long(tmp_path, history, "--purpose", "RECONSTRUCTED_RESEARCH", *historical)
    assert rebuilt["precomputed_metrics"]["erp"]["period_date"] == day
    for row in rebuilt["public_input"]["observations"]:
        assert row["approved_window"] == [day, day] and row["availability_assumption"]
        assert datetime.fromisoformat(row["received_at"]) == datetime.fromisoformat(history.now)


def test_incremental_refresh_requests_only_missing_sessions_and_explicit_window(tmp_path, monkeypatch):
    monkeypatch.setenv("ROLL_ENV", "production")
    history = LongHistory()
    history.days = ["2025-12-24", "2025-12-25", "2025-12-29", "2025-12-30", "2025-12-31"]
    first = cli_long(tmp_path, history)
    history.days.insert(2, "2025-12-26")
    requests = []
    original = history.request

    def capture(req):
        requests.append(tuple(date.fromisoformat(req.url.params[k]).isoformat() for k in ("startDate", "endDate")))
        return original(req)

    history.request = capture
    latest = cli_long(tmp_path, history)
    assert latest["result_id"] != first["result_id"]
    assert set(requests) == {("2025-12-26", "2025-12-26")}
    requests.clear()
    repeated = cli_long(tmp_path, history)
    assert repeated["result_id"] == latest["result_id"] and requests == []
    cli_long(tmp_path, history, "--refresh-range", "2025-12-24", "2025-12-25")
    assert set(requests) == {("2025-12-24", "2025-12-25")}


def test_history_stops_at_basis_break_and_reports_unpaired_latest_observation(tmp_path):
    from test_pipeline_horizons import observation

    rows = []
    for date_, pe_basis, yield_date in [
        ("2025-01-24", "A", "2025-01-24"),
        ("2025-02-24", "B", "2025-02-24"),
        ("2025-03-24", "A", "2025-03-24"),
        ("2025-04-24", "A", "2025-04-25"),
        ("2025-05-26", "A", "2025-05-26"),
        ("2025-06-24", "A", "2025-06-25"),
    ]:
        rows.extend([observation("valuation:000300.SH:pe_ttm", date_, 20, "倍", pe_basis),
                     observation("macro:cn10y", yield_date, 2, "%")])
    result = run(["research", "run", "market", "CN", "--scenario", "market_long",
                  "--as-of", "2025-06-30T19:00:00+08:00"], data_dir=tmp_path,
                 research_provider=lambda _: {"observations": rows}, scenario_executor=OfflineExecutor())
    erp = result["precomputed_metrics"]["erp"]
    assert erp["period_date"] == "2025-05-26"
    assert erp["change"] is None and erp["seven_years"]["percentile"] is None
    assert erp["full_history"] == dict(start="2025-03-24", end="2025-05-26", covered_months=2,
                                       expected_months=3, percentile=1)
    gaps = result["gaps"]
    assert any(g["reason"] == "incomparable_basis" for g in gaps)
    assert any("2025-06-25" in g["required_evidence"] and "同日" in g["required_evidence"] for g in gaps)
    assert any("2/3" in g["required_evidence"] for g in gaps)


def test_workbench_sync_returns_and_replays_while_long_page_is_pending(tmp_path, monkeypatch):
    from threading import Event

    monkeypatch.setenv("ROLL_ENV", "production")
    history = LongHistory()
    history.days = history.days[-2:]
    previous = cli_long(tmp_path, history)
    started, release = Event(), Event()
    original = history.request

    def slow(request):
        if request.url.path == "/csindex-home/perf/index-perf":
            started.set()
            if not release.wait(10):
                raise AssertionError("顶栏同步等待了长期网络请求")
        if request.url.host in ("www.csindex.com.cn", "yield.chinabond.com.cn"):
            return original(request)
        return httpx.Response(503)

    history.request = slow
    app = create_app(tmp_path, **history.options())
    with TestClient(app) as client:
        try:
            receipt = client.post("/api/research/sync", json={}).json()
            assert receipt["acquisition"]["status"] == "running"
            assert started.wait(5)
            replay = client.get("/api/research/results", params={"result_id": previous["result_id"]}).json()
            assert replay["snapshot_id"] == previous["snapshot_id"]
        finally:
            release.set()
    final = app.state.research_service.sync_receipt(receipt["request_id"], include_rechecks=True)
    assert final["acquisition"]["status"] == "done"

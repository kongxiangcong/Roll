import httpx
from fastapi.testclient import TestClient

from roll.v3.research_scenarios import OfflineExecutor
from roll.v3.web import create_app
from test_v3_research_pipeline import CUTOFF, index_observation


def test_web_freezes_default_at_completion_and_cli_replays_without_fetch(tmp_path):
    from roll.v3.cli import run

    later = "2026-11-20T19:01:00+08:00"
    now = [CUTOFF]
    calls = []

    def provider(request):
        calls.append(request["scenario_id"])
        now[0] = later
        return {"observations": [{**index_observation(), "received_at": later}]}

    app = create_app(tmp_path, clock=lambda: now[0], research_provider=provider, scenario_executor=OfflineExecutor())
    with TestClient(app) as client:
        receipt = client.post("/api/research/run", json={"target_type": "market", "target_id": "CN",
                                                         "question": "短期资金"}).json()
        layer = receipt["layers"]["market_short"]
        assert layer["attempt_id"]
        app.state.research_service.wait(layer["attempt_id"])
        current = client.get("/api/research/results", params={"include_history": True}).json()
        result_id = current["followups"][0]["result_id"]
        replay = run(["research", "replay", result_id], data_dir=tmp_path, research_provider=provider)
        assert replay["public_input"]["observations"][0]["value"]["close"] == 100
        historical = run(["research", "run", "market", "CN", "--scenario", "market_short", "--as-of", CUTOFF],
                         data_dir=tmp_path, research_provider=provider, clock=lambda: now[0], scenario_executor=OfflineExecutor())
        assert historical["public_input"]["observations"] == []
        assert calls == ["market_short", "market_short"]


def test_production_cli_collects_both_index_windows_and_retains_short_on_margin_challenge(tmp_path, monkeypatch):
    from datetime import datetime
    from roll.market.calendar import lookback_sessions
    from roll.v3.cli import run

    monkeypatch.setenv("ROLL_ENV", "development")
    monkeypatch.setenv("FUYAO_API_KEY", "fixture")
    days = lookback_sessions("2026-11-27", 23)
    members = ["600000.SH", "601288.SH", "601398.SH", "601939.SH", "601988.SH"]
    seen = []

    def source(req):
        seen.append(req)
        q = req.url.params
        if req.url.host == "fuyao.aicubes.cn" and req.url.path.endswith("/prices/historical"):
            symbol = q["thscode"]
            is_index = symbol in ("000300.SH", "000852.SH")
            assert ("/a-share-index/" in req.url.path) == is_index
            rows = []
            for i, day in enumerate(days):
                stamp = int(datetime.fromisoformat(day + "T12:00:00+08:00").timestamp() * 1000)
                if not int(q["start"]) <= stamp <= int(q["end"]):
                    continue
                close = 100 + i if symbol == "000300.SH" else 100
                if symbol in members and day == days[-1]:
                    close = [110, 90, 100, 100, 100][members.index(symbol)]
                if symbol == members[-1] and day == days[-2]:
                    close = None
                rows.append({"date_ms": stamp, "open_price": close, "close_price": close,
                             "high_price": close, "low_price": close, "turnover": 1000 + i, "volume": 12,
                             "trading_status": "suspended" if symbol == members[3] and day == days[-1] else "trading"})
            # The source can cap a requested date window at its latest ten records.
            return httpx.Response(200, json={"code": 0, "data": {"item": rows[-10:]}})
        if req.url.path.endswith("/adjustment-factors"):
            return httpx.Response(200, json={"code": 0, "data": {"item": []}})
        if req.url.path == "/commonQuery.do":
            day = q["STAT_DATE"]
            return httpx.Response(200, json={"result": [
                {"SEC_CODE": "510300", "STAT_DATE": day, "TOT_VOL": "101" if day == days[-1] else "100"}]})
        if req.url.path.endswith("/performance/nav"):
            data = [{"nav_date": int(datetime.fromisoformat(day + "T12:00:00+08:00").timestamp() * 1000),
                     "unit_nav": "2.50"} for day in days] if q["thscode"] == "510300.SH" else []
            return httpx.Response(200, json={"code": 0, "data": {"item": data}})
        return httpx.Response(403, text="challenge")

    result = run(["research", "run", "market", "CN", "--scenario", "market_short"], data_dir=tmp_path,
                 clock=lambda: "2026-11-27T19:00:00+08:00", transport=httpx.MockTransport(source),
                 scenario_executor=OfflineExecutor())
    metrics = result["precomputed_metrics"]
    assert metrics["etf_flow"]["windows"]["1"] == {"amount_cny": 25000, "fund_count": 1}
    assert abs(metrics["amount_change_20d"]["000300.SH"] - (1022 / 1012.5 - 1)) < 1e-10
    for count in (1, 5):
        assert abs(metrics["style_spread"][str(count)] - (122 / (122 - count) - 1)) < 1e-10
    assert abs(metrics["style_spread"]["20"] - (122 / 102 - 1)) < 1e-10
    assert metrics["breadth"]["expected_count"] == 5 and metrics["breadth"]["effective_count"] == 3
    assert metrics["breadth"]["advancing_share"] == metrics["breadth"]["declining_share"] == 1 / 3
    assert any(g["series"] == "market:margin_buy" and g["reason"] == "fetch_failed" for g in result["gaps"])
    assert len([r for r in seen if r.url.path.endswith("queryMargin.do")]) == 1


def test_topbar_public_acquisition_returns_before_fetch_and_updates_receipt(tmp_path, monkeypatch):
    from threading import Event

    monkeypatch.setenv("ROLL_ENV", "production")
    entered, release = Event(), Event()
    calls = []

    def source(req):
        calls.append(req.url.host)
        entered.set()
        assert release.wait(4)
        return httpx.Response(403)

    app = create_app(tmp_path, transport=httpx.MockTransport(source), clock=lambda: CUTOFF,
                     scenario_executor=OfflineExecutor())
    with TestClient(app) as client:
        assert client.get("/api/research/results").is_success
        assert not calls
        try:
            receipt = client.post("/api/research/sync", json={}).json()
            assert receipt["acquisition"]["status"] == "running"
            assert entered.wait(2)
        finally:
            release.set()
    with TestClient(create_app(tmp_path)) as client:
        receipt = client.get("/api/research/results", params={"request_id": receipt["request_id"]}).json()
        assert receipt["acquisition"]["status"] == "done", receipt["acquisition"]
        assert "watchlist" in receipt and all(layer["check_id"] for layer in receipt["layers"].values())


def test_margin_uses_same_bank_pool_and_preceding_sessions_then_replays_as_of(tmp_path, monkeypatch):
    from datetime import datetime
    from roll.market.calendar import lookback_sessions
    from roll.v3.cli import run

    monkeypatch.setenv("ROLL_ENV", "production")
    monkeypatch.setenv("FUYAO_API_KEY", "fixture")
    now = [CUTOFF]
    trading_days = lookback_sessions("2026-11-20", 25)
    latest, prior = trading_days[-1], trading_days[-2]
    members = ("600000", "601288", "601398", "601939", "601988")
    requested = []
    small_index_pages = []
    damaged = [True]

    def source(req):
        q = req.url.params
        if req.url.path.endswith("queryMargin.do"):
            day = q["detailsDate"]
            requested.append(day)
            result = [{"stockCode": m, "opDate": day, "rzmre": "20"} for m in members] if day in {
                d.replace("-", "") for d in trading_days} else []
            if damaged[0] and day == trading_days[-4].replace("-", ""):
                if q["pageHelp.pageNo"] == "2":
                    from roll.v3.market import available_dates
                    committed = available_dates(tmp_path, series="market:margin_buy", symbol="CN",
                                                start=trading_days[-4], end=latest, as_of=now[0], use_mode="LIVE_RUN")
                    assert committed == {trading_days[-3]}
                    raise httpx.ReadTimeout("offline detail page", request=req)
                return httpx.Response(200, json={"result": result[:2], "pageHelp": {"pageCount": 2}})
            return httpx.Response(200, json={"result": result})
        if req.url.path.endswith("/prices/historical"):
            rows = []
            if q["thscode"] == "000852.SH":
                small_index_pages.append((q["start"], q["end"]))
            for day in trading_days:
                if q["thscode"] == "000852.SH" and day in (trading_days[-10], trading_days[-5]):
                    continue
                ms = int(datetime.fromisoformat(day + "T12:00:00+08:00").timestamp() * 1000)
                if int(q["start"]) <= ms <= int(q["end"]):
                    high = None if damaged[0] and day in (latest, prior) and q["thscode"] == "600000.SH" else 100
                    rows.append(dict(date_ms=ms, close_price=100, high_price=high, low_price=100,
                                     open_price=100, turnover=100, volume=1,
                                     trading_status="unknown" if damaged[0] and day == latest
                                     and q["thscode"] == "601398.SH" else "trading"))
            return httpx.Response(200, json={"code": 0, "data": {"item": rows}})
        if req.url.path.endswith("adjustment-factors"):
            return httpx.Response(200, json={"code": 0, "data": {"item": []}})
        return httpx.Response(503)

    opts = dict(data_dir=tmp_path, transport=httpx.MockTransport(source), clock=lambda: now[0],
                scenario_executor=OfflineExecutor())
    command = ["research", "run", "market", "CN", "--scenario", "market_short"]
    partial = run(command, **opts)["precomputed_metrics"]
    assert partial["breadth"]["expected_count"] == 5 and partial["breadth"]["effective_count"] == 3
    assert partial["financing"]["period_date"] == trading_days[-3]
    assert len(small_index_pages) == 2
    requested.clear()
    damaged[0] = False
    first = run(command, **opts)
    assert trading_days[-3].replace("-", "") not in requested
    assert trading_days[-4].replace("-", "") in requested
    assert first["precomputed_metrics"]["breadth"]["effective_count"] == 5
    financing = first["precomputed_metrics"]["financing"]
    assert financing["period_date"] == prior and financing["buy_share"] == .2
    assert financing["members"] == [member + ".SH" for member in members]
    assert financing["pool_version"] == first["precomputed_metrics"]["breadth"]["pool_version"]
    assert financing["turnover"] == 500
    assert financing["covered_sessions"] == 24
    assert latest.replace("-", "") not in requested
    now[0] = "2026-11-23T17:00:00+08:00"
    second = run(command, **opts)
    assert second["precomputed_metrics"]["financing"]["period_date"] == latest
    old = run(["research", "replay", first["result_id"]], **opts)
    assert old["precomputed_metrics"]["financing"] == financing


def test_test_mode_both_entry_points_are_local_including_topbar_jobs(tmp_path):
    from roll.v3.cli import run

    calls = []

    def forbidden(req):
        calls.append(req.url)
        raise AssertionError("unexpected public acquisition")

    transport = httpx.MockTransport(forbidden)
    opts = dict(transport=transport, clock=lambda: "2026-11-27T18:00:00+08:00", scenario_executor=OfflineExecutor())
    with TestClient(create_app(tmp_path, **opts)) as browser:
        fallback = browser.post("/api/research/run", json={
            "target_type": "market", "target_id": "CN", "scenario_id": "market_short",
            "refresh_range": ["2026-11-26", "2026-11-27"]}).json()
        assert set(fallback["layers"]) == {"market_short"}
        sync = browser.post("/api/research/sync", json={"etf": {"trade_date": "2026-11-26", "refresh": True}}).json()
        assert sync["ingestion"]["appended"] == 0 and "etf_sync" not in sync
    result = run(["research", "run", "market", "CN", "--scenario", "market_short"], data_dir=tmp_path, **opts)
    assert result["status"] == "insufficient_evidence"
    assert not calls


def test_timeout_or_malformed_quotes_end_the_fuyao_batch(tmp_path, monkeypatch):
    from roll.v3.cli import run
    monkeypatch.setenv("FUYAO_API_KEY", "fixture")
    monkeypatch.setenv("ROLL_ENV", "production")
    for failure in ("timeout", "malformed", "wrong_data_type"):
        calls = []
        def source(req):
            if req.url.host == "fuyao.aicubes.cn":
                calls.append(req.url.path)
                if failure == "timeout":
                    raise httpx.ReadTimeout("offline timeout", request=req)
                if failure == "wrong_data_type":
                    return httpx.Response(200, json={"code": 0, "data": []})
                return httpx.Response(200, text="<title>验证码</title>")
            return httpx.Response(403)
        result = run(["research", "run", "market", "CN", "--scenario", "market_short"],
                     data_dir=tmp_path/failure, clock=lambda: "2026-11-27T19:00:00+08:00", transport=httpx.MockTransport(source),
                     scenario_executor=OfflineExecutor())
        assert result["status"] == "insufficient_evidence"
        if failure == "wrong_data_type":
            assert any(path.endswith("/performance/nav") for path in calls), calls
        else:
            assert len(calls) == 1, calls


def test_explicit_market_refresh_stops_fuyao_after_factor_challenge(tmp_path, monkeypatch):
    from roll.v3.market_sources import sync_daily_market

    monkeypatch.setenv("FUYAO_API_KEY", "fixture")
    calls = []
    def source(request):
        calls.append(request.url.path)
        return httpx.Response(403, text="fixture")

    with httpx.Client(transport=httpx.MockTransport(source)) as client:
        report = sync_daily_market(tmp_path, symbols=["600362.SH", "600000.SH"], client=client,
                                   start="2026-11-19", end="2026-11-20")
    assert len(calls) == 1
    assert {g["symbol"] for g in report["failures"]} == {"600362.SH", "600000.SH"}
    assert "fixture" not in str(report["failures"])


def test_global_sync_preserves_native_overview_history(tmp_path, monkeypatch):
    from roll.v3.public_research import PublicResearchProvider
    from roll.v3.storage import instant

    monkeypatch.setenv("FUYAO_API_KEY", "offline")
    requested = []
    def source(req):
        requested.append(req)
        if req.url.host == "proxy.finance.qq.com":
            return httpx.Response(200, json={"data": {"sh512400": {"day": [
                ["2020-01-02", "1", "1", "1", "1", "100", "0", "0", "1"]]}}})
        if req.url.path.endswith("prices/historical"):
            return httpx.Response(200, json={"code": 0, "data": {"item": [
                {"date_ms": 1577944800000, "open_price": 1, "close_price": 1, "high_price": 1,
                 "low_price": 1, "turnover": 100, "volume": 10}]}})
        return httpx.Response(200, json={"code": 0, "data": {"item": []}})

    provider = PublicResearchProvider(tmp_path, lambda: instant(CUTOFF), httpx.MockTransport(source))
    result = provider(dict(target_type="market", target_id="CN", as_of=CUTOFF, purpose="LIVE_RUN",
                           native_series=["daily_bar"], dependencies=[{"series": "index:000300.SH"}],
                           watch_symbols=["600362.SH"], missing_sessions={}))
    rows = [r for r in result["native_observations"] if r["series"] == "daily_bar"]
    assert {(r["symbol"], r["trade_date"]) for r in rows} == {
        (symbol, "2020-01-02") for symbol in ("600362.SH", "000300.SH", "512400.SH")}
    assert all(r.url.params.get("thscode") != "512400.SH" for r in requested)


def test_margin_scope_limits_requests_to_published_sessions(tmp_path):
    from roll.v3.public_short import collect_short

    queried = []

    def respond(req):
        queried.append(req.url.params["detailsDate"])
        return httpx.Response(200, json={"result": []})

    request = dict(as_of="2026-11-27", target_id="CN", target_type="market", purpose="live_run",
                   dependencies=[dict(series="market:margin_buy")], missing_sessions={},
                   scope=[dict(series="market:margin_buy", symbol="CN", start="2026-11-25", end="2026-11-28")])
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        collect_short(request, client=client, clock=lambda: request["as_of"], data_dir=tmp_path)
    assert queried == ["20261126", "20261125"]


def test_margin_refresh_keeps_stored_coverage_when_turnover_is_missing(tmp_path, monkeypatch):
    from datetime import datetime
    from test_verify_sources import verify

    monkeypatch.setenv("FUYAO_API_KEY", "fixture")
    day = "2026-11-25"
    members = ("600000", "601288", "601398", "601939", "601988")
    damaged = False

    def upstream(req):
        if req.url.path.endswith("queryMargin.do"):
            listed = members if req.url.params["detailsDate"] == day.replace("-", "") else []
            return httpx.Response(200, json={"result": [
                dict(stockCode=m, opDate=day, rzmre=10) for m in listed]})
        if req.url.path.endswith("/prices/historical"):
            sample = dict(date_ms=int(datetime.fromisoformat(day + "T12:00:00+08:00").timestamp() * 1000),
                          close_price=100, high_price=101, low_price=99, open_price=100,
                          turnover=100, volume=1, trading_status="trading")
            absent = damaged and req.url.params["thscode"] == "600000.SH"
            return httpx.Response(200, json={"code": 0, "data": {"item": [] if absent else [sample]}})
        if req.url.path.endswith("adjustment-factors"):
            return httpx.Response(200, json={"code": 0, "data": {"item": []}})
        raise AssertionError(req.url)

    args = ("--source", "margin", "--start", day, "--end", day)
    first = verify(tmp_path, upstream, *args)
    assert first["sources"]["market:margin_buy"]["status"] == "obtained"
    mixed = verify(tmp_path, upstream, "--source", "margin", "--start", day, "--end", "2026-11-27")
    receipt = mixed["sources"]["market:margin_buy"]
    assert receipt["status"] == "partial"
    assert receipt["attempts"][0]["pending_periods"] == ["2026-11-26", "2026-11-27"]
    damaged = True
    retry = verify(tmp_path, upstream, *args)["sources"]["market:margin_buy"]
    attempt = retry["attempts"][0]
    assert attempt["committed_periods"] == [] and attempt["covered_periods"] == [day]
    assert attempt["failures"] == [dict(date=day, reason="missing_turnover")]
    assert retry["status"] == "partial"

"""The top bar shares the same two-stage sync and persisted request checks as HTTP."""
from fastapi.testclient import TestClient

from roll.v3.web import create_app
from test_pipeline_horizons import months, observation
from test_pipeline_upstream import CREDIT, TrackingExecutor
from test_v3_decision_flow import clock

CUTOFF = "2026-02-20T18:00:00+08:00"
STOCK, OTHER = "600362.SH", "600150.SH"



def test_sync_returns_committed_reports_and_persistent_checks(tmp_path):
    rows = [observation("index:000300.SH", "2026-02-13", {"close": 100}, "点")]
    app = create_app(tmp_path, research_provider=lambda _: {"observations": rows}, clock=lambda: CUTOFF)
    with TestClient(app) as client:
        response = client.post("/api/research/sync", json={})
        assert response.status_code == 200, response.text
        receipt = response.json()
        assert receipt["target_id"] == "CN" and receipt["purpose"] == "LIVE_RUN"
        assert receipt["as_of"].startswith("2026-02-20") and receipt["ingestion"]["appended"] == 1
        assert {"watchlist", "industry", "etf", "conditions", "followups", "stock_status"} <= receipt.keys()
        assert set(receipt["layers"]) == {"market_long", "market_mid", "market_short"}
        historic = client.get("/api/research/results", params={"request_id": receipt["request_id"]}).json()
        assert historic["request_id"] == receipt["request_id"]
        assert historic["layers"] == receipt["layers"]


def test_every_view_submits_only_the_topbar_sync_and_preserves_etf_context(tmp_path, monkeypatch):
    import json
    from threading import Event
    import httpx
    from playwright.sync_api import expect
    from roll.v3.cli import run
    from roll.v3.etf_basket_versions import get_fixed_basket
    from workbench_browser import workbench_browser

    day = "2026-11-25"
    basket = get_fixed_basket()
    members = [{**basket["members"][0], "known_at": CUTOFF}]
    basket_path = tmp_path / "basket.json"
    basket_path.write_text(json.dumps({**basket, "members": members, "member_count": 1,
                                       "version": "selected", "known_at": CUTOFF}))
    run(("market", "etf", "import-basket", str(basket_path)), data_dir=tmp_path)
    release = Event()
    def source(request):
        assert release.wait(12)
        return httpx.Response(503)
    monkeypatch.setenv("ROLL_ENV", "test")
    monkeypatch.setenv("FUYAO_API_KEY", "fixture")
    app = create_app(tmp_path, research_provider=lambda _: {}, transport=httpx.MockTransport(source),
                     clock=lambda: "2026-11-27T18:00:00+08:00")
    with workbench_browser(app) as (page, _):
        for view in ("overview", "decision/600362.SH", "lab", "market/watchlist", "market/industry", "market/etf"):
            page.goto("http://roll.test/#" + view)
            if view == "market/etf":
                page.get_by_label("观察交易日").fill(day)
                page.get_by_label("固定对照篮子版本").select_option("selected")
                page.get_by_label("复查已有输入").check()
            expect(page.get_by_role("button", name="同步", exact=False)).to_have_count(1, timeout=2500)
            with page.expect_response(lambda r: r.url.endswith("/api/research/sync"), timeout=3000) as sent:
                page.get_by_role("button", name="同步数据").click()
            response = sent.value
            assert response.ok and response.json()["as_of"].startswith("2026-11-27")
            body = response.request.post_data_json
            if view != "market/etf":
                assert not body.get("etf")
        try:
            assert body["etf"] == {"trade_date": day, "basket_version": "selected", "refresh": True}
            expect(page.get_by_text("后台同步中", exact=True)).to_be_visible()
        finally:
            release.set()
        page.get_by_text("同步缺项（", exact=False).click(timeout=12000)
        expect(page.locator(".etf-sync-gaps")).to_contain_text(day)
        expect(page.get_by_label("复查已有输入")).to_be_checked()
        expect(page.get_by_label("固定对照篮子版本")).to_have_value("selected")
        expect(page.get_by_label("观察交易日")).to_have_value(day)
        page.get_by_text("保存与回看", exact=True).click()
        page.get_by_role("button", name="保存当前报表").click()
        expect(page.locator(".etf-replay")).to_contain_text("已保存")
        expect(page.get_by_label("已保存报表")).not_to_have_value("")



def test_credit_sync_keeps_old_brief_and_ledger_usable_during_execution(tmp_path, clock):
    from time import monotonic, sleep
    from playwright.sync_api import expect
    from roll.v3.storage import database
    from test_v3_review import DECISION, cli, seed_trend
    from workbench_browser import workbench_browser

    strategy = seed_trend(tmp_path)
    registration = cli(tmp_path, "review", "register", "--mode", "rehearsal", "--now", DECISION,
                       "--strategy-version", strategy, "--price-only")
    rows = [{**observation("daily_bar", "2026-11-26", {"close": 100}, {"price": "CNY"}), "symbol": OTHER},
            *months(CREDIT, range(12), start=2025),
            observation("index:000300.SH", "2026-11-26", {"close": 100}, "点"),
            observation("valuation:000300.SH:pe_ttm", "2026-11-26", 20, "倍"),
            observation("macro:cn10y", "2026-11-26", 2)]
    catalog = []
    engine = TrackingExecutor()
    app = create_app(tmp_path, research_provider=lambda _: {"observations": rows, "materials": catalog},
                     scenario_executor=engine, clock=lambda: DECISION)
    with workbench_browser(app) as (page, client):
        client.post("/api/watchlist", json={"symbol": OTHER})
        for kind, symbol in [("market", "CN"), ("stock", STOCK), ("stock", OTHER)]:
            submitted = client.post("/api/research/run", json={"target_type": kind, "target_id": symbol}).json()
            for item in submitted["layers"].values():
                assert item["attempt_id"], (kind, symbol, item["scenario_id"], item["decision_reason"])
                path = "/api/research/attempts/" + item["attempt_id"]
                deadline = monotonic() + 4
                while monotonic() < deadline and client.get(path).json()["status"] in {"pending", "running"}:
                    sleep(0.02)
                assert client.get(path).json()["status"] == "delivered"
        original = client.get("/api/research/results").json()["layers"]
        engine.scenarios.clear()
        engine.pause = "market_mid"
        rows.append(observation(CREDIT, "2026-01-01", 15))
        page.goto("http://roll.test/#overview")
        mid = page.locator('[data-scenario="market_mid"]')
        try:
            start = monotonic()
            with page.expect_response(lambda r: r.url.endswith("/api/research/sync"), timeout=3000) as first:
                page.get_by_role("button", name="同步数据").click()
            receipt = first.value.json()
            assert monotonic() - start < 3 and engine.started.wait(2)
            assert receipt["ingestion"]["appended"] == 1
            assert receipt["stock_status"][STOCK]["stale_by_upstream"]
            assert not receipt["stock_status"][OTHER]["stale_by_upstream"]
            assert not receipt["stock_status"][OTHER]["new_disclosure"]
            assert receipt["layers"]["market_mid"]["precomputed_metrics"]["series"][CREDIT]["current"] == 15
            for name in ("market_long", "market_short"):
                old = original[name]["current"]
                expect(page.locator('[data-scenario="' + name + '"]')).to_contain_text("沿用" + old["basis_date"])
            old = original["market_mid"]["current"]
            expect(mid).to_contain_text("正在基于今日数据更新")
            expect(mid).to_contain_text(old["payload"]["headline"])
            expect(mid).to_contain_text(old["basis_date"])
            expect(mid).to_contain_text("11%")
            assert client.get("/api/market/watchlist").json()["rows"]
            assert client.get("/api/market/industry").is_success and client.get("/api/market/etf").is_success
            page.get_by_role("link", name="研究与决策", exact=True).click()
            page.locator(".stages a").filter(has_text="决策与执行").click()
            page.get_by_text("录入委托、成交或撤销确认").click()
            page.get_by_label("录入类型").select_option("BUY")
            page.get_by_label("下单时的计划").select_option("")
            page.get_by_label("券商流水标识").fill("before-release")
            page.get_by_label("发生时间").fill(DECISION)
            page.get_by_label("实际股数").fill("100")
            page.get_by_label("成交价", exact=True).fill("11")
            page.get_by_role("button", name="保存账户事实").click()
            expect(page.locator("#toast")).to_contain_text("已登记")
            assert client.get("/api/account").json()["cash"] == "1100"
            page.locator(".stages a").filter(has_text="复盘").click()
            page.get_by_placeholder("说明（未执行/拒绝必填）").fill("中期更新期间核对")
            page.get_by_role("button", name="保存结果").click()
            expect(page.locator("#toast")).to_contain_text("已记录实际结果")
            assert client.get("/api/reviews/" + registration["registration_id"]).json()["plans"][0]["actual"]["status"] == "CONFIRMED"
        finally:
            engine.release.set()
        page.get_by_role("link", name="今日", exact=True).click()
        expect(mid).not_to_have_attribute("data-result-id", old["result_id"])
        expect(mid).to_contain_text("15%")
        page.reload()
        expect(mid).to_contain_text("15%")
        new_head = mid.get_attribute("data-result-id")
        def counts():
            with database(tmp_path) as db:
                return (db.execute("SELECT count(*) FROM observation").fetchone()[0],
                        db.execute("SELECT count(*) FROM research_attempt").fetchone()[0])
        before = counts()
        repeated = client.post("/api/research/sync", json={}).json()
        assert repeated["ingestion"]["appended"] == 0 and counts() == before
        log = client.get("/api/research/results", params={"request_id": repeated["request_id"]}).json()["layers"]
        for name, check in log.items():
            assert check["result_id"] == (new_head if name == "market_mid" else original[name]["current"]["result_id"])
            assert check["decision_reason"] == "reused" and check["basis_date"] and not check["attempt_id"]
        catalog.append(dict(kind="directory", symbol=OTHER, title="公告", locator="目录行1", source="交易所",
                            document_id="notice:1", disclosed_at=DECISION, received_at=DECISION, available_at=DECISION))
        notice = client.post("/api/research/sync", json={}).json()
        assert notice["stock_status"][OTHER]["new_disclosure"] and not notice["stock_status"][OTHER]["stale_by_upstream"]
        assert engine.scenarios == ["market_mid"]
        engine.fail = True
        rows.append(observation(CREDIT, "2026-02-01", 18))
        page.get_by_role("button", name="同步数据").click()
        expect(mid).to_contain_text("模拟故障")
        expect(mid).to_have_attribute("data-result-id", new_head)
        expect(mid).to_contain_text("15%")
        assert client.get("/api/market/etf").is_success
        engine.fail = False
        page.get_by_role("button", name="同步数据").click()
        expect(mid).to_contain_text("18%")
        assert engine.scenarios == ["market_mid"] * 3


def test_sync_starts_native_quotes_for_unwatched_holdings_and_saves_receipt(tmp_path):
    from threading import Event
    from roll.v3.account import AccountLedger, PositionLot

    AccountLedger(tmp_path).initialize("real", cash="2000", available_cash="2000",
        lots=[PositionLot(symbol=OTHER, lot_id="held", quantity=100, known_sellable=100)],
        effective_at="2025-01-01", known_at="2025-01-01")
    requested = []
    started = Event()
    def quotes(path, *, symbols, start, refresh):
        requested.extend(symbols)
        started.set()
        return {"appended": 0}
    app = create_app(tmp_path, market_sync_fn=quotes, clock=lambda: CUTOFF)
    with TestClient(app) as client:
        receipt = client.post("/api/research/sync", json={}).json()
        assert started.wait(2) and OTHER in requested
        assert client.get("/api/research/results", params={"request_id": receipt["request_id"]}).json() == receipt


def test_native_quotes_and_etf_index_finish_one_click_research(tmp_path, monkeypatch):
    from threading import Event
    from time import monotonic, sleep

    from roll.v3 import etf_sync
    from roll.v3.market import append_observations

    now = ["2026-11-27T18:00:00+08:00"]
    quotes, indexes = Event(), Event()
    calls = []

    def source(name, gate, price):
        def fetch(path, **options):
            calls.append(name)
            assert gate.wait(8)
            record = dict(series="daily_bar", symbol="000300.SH", trade_date="2026-11-26",
                          source="fixture", received_at=now[0], payload={"close": price})
            return {**append_observations(path, [record]), "failures": []}
        return fetch

    monkeypatch.setattr(etf_sync, "sync_etf_market", lambda *a, **kw: dict(appended=0, fields={}, failures=[]))
    monkeypatch.setattr(etf_sync, "sync_daily_market", source("etf", indexes, 120))
    app = create_app(tmp_path, clock=lambda: now[0], market_sync_fn=source("market", quotes, 110))
    with TestClient(app) as client:
        try:
            first = client.post("/api/research/sync", json={"etf": {"trade_date": "2026-11-26", "refresh": True}}).json()
            assert all(layer["decision_reason"] == "insufficient_evidence" for layer in first["layers"].values())
            for minute, release, price in ((1, quotes, 110), (2, indexes, 120)):
                now[0] = f"2026-11-27T18:0{minute}:00+08:00"
                release.set()
                deadline = monotonic() + 4
                while monotonic() < deadline:
                    layers = client.get("/api/research/results").json()["layers"]
                    short = layers["market_short"]["current"]
                    if short:
                        replay = client.get("/api/research/results", params={"result_id": short["result_id"]}).json()
                        if any(r["value"] == {"close": price} for r in replay["public_input"]["observations"]):
                            break
                    sleep(0.02)
                else:
                    raise AssertionError(f"原生采集的 {price} 未进入短期研究")
                assert all(layers[key]["latest_check"]["decision_reason"] == "insufficient_evidence"
                           for key in ("market_long", "market_mid"))
            log = client.get("/api/research/results", params={"request_id": first["request_id"]}).json()
            assert log["layers"] == first["layers"]
            checks = [check for check in log["subsequent_checks"] if check["scenario_id"] == "market_short"]
            assert [entry["request"]["as_of"][11:16] for entry in checks] == ["18:01", "18:02"]
            assert sorted(calls) == ["etf", "market"]
        finally:
            quotes.set()
            indexes.set()


def test_late_acquisition_keeps_explicit_cutoff_and_purpose(tmp_path):
    from threading import Event
    from roll.v3.market import append_observations

    release = Event()
    now = ["2026-11-27T18:00:00+08:00"]
    def native(path, **options):
        assert release.wait(5)
        return append_observations(path, [dict(series="daily_bar", symbol="000300.SH", trade_date="2026-11-26",
            source="fixture", received_at=now[0], available_at=now[0], available_evidence="公告",
            payload={"close": 110, "disclosed_at": "2026-11-26"})])

    cutoff = now[0]
    app = create_app(tmp_path, market_sync_fn=native, clock=lambda: now[0])
    with TestClient(app) as client:
        purpose = "STRICT_HISTORICAL_AS_OF"
        receipt = client.post("/api/research/sync", json={"as_of": cutoff, "purpose": purpose}).json()
        now[0] = "2026-11-27T18:01:00+08:00"
        release.set()
    # Graceful shutdown completes the native check before closing the research worker.
    checks = [entry for entry in app.state.research_service.sync_log()
              if entry["request"]["request_id"] == receipt["request_id"]]
    assert len(checks) == 6
    assert all(entry["request"]["as_of"] == receipt["as_of"] and entry["purpose"] == purpose
               and entry["decision_reason"] == "insufficient_evidence" for entry in checks)


def test_overview_shows_late_native_quote_without_refresh(tmp_path):
    from threading import Event
    from playwright.sync_api import expect
    from roll.v3.market import append_observations
    from workbench_browser import workbench_browser

    release = Event()
    def native(path, **options):
        assert release.wait(10)
        return append_observations(path, [dict(series="daily_bar", symbol="000300.SH", trade_date="2026-11-26",
            source="fixture", received_at="2026-11-27T18:00:00+08:00", payload={"close": 110})])

    app = create_app(tmp_path, market_sync_fn=native, clock=lambda: "2026-11-27T18:00:00+08:00")
    with workbench_browser(app) as (page, _):
        page.goto("http://roll.test/#overview")
        short = page.locator('[data-scenario="market_short"]')
        try:
            page.get_by_role("button", name="同步数据").click()
            expect(short).to_contain_text("资料不足")
        finally:
            release.set()
        expect(short).to_contain_text("今日更新", timeout=10000)
        expect(short).to_contain_text("2026-11-26")


def test_sync_saves_each_nbs_attempt_and_freezes_recovered_article(tmp_path, monkeypatch):
    import httpx
    from roll.v3.market import available_dates
    from roll.v3.public_research import research_service
    from roll.v3.research_scenarios import OfflineExecutor

    now = "2026-11-27T18:00:00+08:00"
    recovered = False
    series = "macro:cpi_yoy"

    def upstream(req):
        if req.url.host != "www.stats.gov.cn":
            return httpx.Response(403)
        if req.url.path.endswith("/index.html"):
            body = ('<a href="oct.html">2026年10月居民消费价格同比上涨</a>'
                    '<a href="sep.html">2026年9月居民消费价格同比上涨</a>')
        elif req.url.path.endswith("/oct.html"):
            body = "全国居民消费价格同比上涨0.5%。"
        elif req.url.path.endswith("/sep.html"):
            covered = available_dates(tmp_path, series=series, symbol="CN", start="2026-09-01",
                                      end="2026-10-31", as_of=now, use_mode="LIVE_RUN")
            assert "2026-10-31" in covered
            body = "全国居民消费价格同比上涨0.3%。" if recovered else "全国居民消费价格指数"
        else:
            return httpx.Response(404)
        return httpx.Response(200, text=body)

    monkeypatch.setenv("ROLL_ENV", "production")
    def service():
        return research_service(tmp_path, clock=lambda: now, transport=httpx.MockTransport(upstream),
                                executor=OfflineExecutor())

    first = service().sync()
    prior = next(r for r in first["source_receipts"] if r["series"] == series)
    assert prior["committed_periods"] == ["2026-10-31"]
    assert prior["status"] == "partial" and "2026-09-30" in prior["remaining_periods"]
    assert any(f["locator"].endswith("/sep.html") and f["period"] == "2026-09-30" for f in prior["failures"])
    recovered = True
    restart = service()
    second = restart.sync()
    latest = next(r for r in second["source_receipts"] if r["series"] == series)
    assert "2026-09-30" in latest["covered_periods"] and not latest["failures"]
    assert second["layers"]["market_mid"]["precomputed_metrics"]["series"][series]["previous"] == 0.3
    old = restart.sync_receipt(first["request_id"])
    assert old["source_receipts"] == first["source_receipts"]


def test_sync_acquires_tracked_historical_membership_with_token(tmp_path, monkeypatch):
    import json
    import httpx
    from roll.v3.public_research import PublicResearchProvider
    from roll.v3.research_pipeline import ResearchService

    monkeypatch.setenv("TUSHARE_TOKEN", "not-in-a-receipt")
    sources = []

    def respond(request):
        if request.url.host != "api.tushare.pro":
            if request.url.path.endswith("/current/"):
                assert request.url.params["indextype"] == "一级行业"
            return httpx.Response(403)
        sources.append(request.url.host)
        assert json.loads(request.content)["params"]["ts_code"] == STOCK
        return httpx.Response(200, json={"code": 0, "data": {
            "fields": ["ts_code", "name", "l2_code", "l2_name", "in_date", "out_date"],
            "items": [[STOCK, "江西铜业", "801055.SI", "工业金属", "20200102", None]]}})

    clock = lambda: CUTOFF
    provider = PublicResearchProvider(tmp_path, clock, httpx.MockTransport(respond))
    report = ResearchService(tmp_path, provider=provider, clock=clock).sync()
    assert sources and "not-in-a-receipt" not in str(report)
    membership, = [r for r in report["source_receipts"] if r["series"] == "industry_membership"]
    assert membership["symbol"] == STOCK and membership["status"] == "obtained"

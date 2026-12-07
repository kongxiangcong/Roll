import json

import httpx
import pytest

from roll.v3.cli import run

PE = "valuation:000300.SH:pe_ttm"
RATE = "macro:cn10y"
NOW = "2026-11-27T17:30:00+08:00"


def verify(path, handler, *args):
    return run(["research", "verify-sources", *args], data_dir=path,
               clock=lambda: NOW, transport=httpx.MockTransport(handler))


def test_scoped_retry_records_real_response_and_delivered_input(tmp_path):
    requests = []

    def upstream(request):
        assert request.url.host == "www.csindex.com.cn"
        requests.append(dict(request.url.params))
        return httpx.Response(200, json={"data": [
            {"tradeDate": "20240123", "indexCode": "000300", "peg": 20}]})

    report = verify(tmp_path, upstream, "--source", PE, "--start", "2024-01-01", "--end", "2024-01-31")
    assert requests and all(p["startDate"] == "20240101" and p["endDate"] == "20240131" for p in requests)
    assert set(report["sources"]) == {PE}
    receipt = report["sources"][PE]
    assert receipt["http"][0]["status_code"] == 200
    assert receipt["http"][0]["sha256"]
    assert receipt["parsed"]["sample"]["unit"] == "倍"
    assert receipt["parsed"]["sample"]["value"] == 20
    assert receipt["parsed"]["coverage"] == ["2024-01-23", "2024-01-23"]
    assert receipt["deliveries"][0]["selected_count"] == 1
    assert receipt["deliveries"][0]["snapshot_id"]
    assert report["status"] == "passed"
    assert report["long_pair_status"] == "not_passed"
    assert report["idempotence"]["unchanged"]
    assert not list(tmp_path.glob("*.sqlite*"))


@pytest.mark.parametrize("fault,code", [("timeout", None), ("unreachable", None), ("rate_limit", 429),
                                        ("challenge", 200), ("malformed", 200)])
def test_partial_failure_preserves_other_source_and_retry_can_recover(tmp_path, fault, code):
    hosts = []

    def upstream(request):
        hosts.append(request.url.host)
        if request.url.host == "www.csindex.com.cn":
            day = request.url.params["startDate"]
            return httpx.Response(200, json={"data": [{"tradeDate": day, "indexCode": "000300", "peg": 20}]})
        assert request.url.host == "yield.chinabond.com.cn"
        if fault == "timeout":
            raise httpx.ReadTimeout("very-secret-token", request=request)
        if fault == "unreachable":
            raise httpx.ConnectError("very-secret-token", request=request)
        if fault == "rate_limit":
            return httpx.Response(429, text="very-secret-token")
        if fault == "challenge":
            return httpx.Response(200, text="<html>验证码 very-secret-token</html>")
        return httpx.Response(200, text="<table><tr><td>very-secret-token</td></tr></table>")

    dates = ["--start", "2026-10-01", "--end", "2026-10-31"]
    report = verify(tmp_path, upstream, "--source", "csindex", "--source", "chinabond", *dates)
    assert "very-secret-token" not in json.dumps(report)
    assert report["sources"][RATE]["status"] == "fetch_failed"
    assert report["sources"][RATE]["http"][0]["status_code"] == code
    assert report["sources"][RATE]["gaps"][0]["required_evidence"]
    assert report["sources"][PE]["parsed"]["count"] == 1
    assert report["status"] == "not_passed"
    if fault in {"rate_limit", "challenge"}:
        assert hosts.count("yield.chinabond.com.cn") == 1

    def recovered(request):
        assert request.url.host == "yield.chinabond.com.cn"
        return httpx.Response(200, text="<table><tr><th>曲线名称</th><th>日期</th><th>10年</th></tr>"
                              "<tr><td>中债国债收益率曲线</td><td>2026-10-01</td><td>2</td></tr></table>")

    retry = verify(tmp_path, recovered, "--source", RATE, *dates)
    assert retry["sources"][RATE]["parsed"]["sample"]["value"] == .02
    assert retry["long_pair"]["covered_months"] == 1
    assert retry["status"] == "passed"
    assert retry["long_pair_status"] == "not_passed"


def test_disclosure_retry_scopes_stock_and_publication_interval(tmp_path):
    from urllib.parse import parse_qs

    posts = []

    def upstream(request):
        if request.url.path.endswith("/szse_stock.json"):
            return httpx.Response(200, json={"stockList": [{"code": "600000", "orgId": "org-1"}]})
        assert request.url.path.endswith("/hisAnnouncement/query")
        fields = parse_qs(request.content.decode())
        assert fields["stock"] == ["600000,org-1"]
        posts.append(fields["seDate"])
        return httpx.Response(200, json={"announcements": [], "hasMore": False})

    report = verify(tmp_path, upstream, "--source", "disclosure", "--symbol", "600000.SH",
                    "--start", "2025-09-01", "--end", "2025-09-30")
    assert posts and all(window == ["2025-09-01~2025-09-30"] for window in posts)
    assert report["sources"]["stock:financial_disclosure"]["deliveries"]
    assert report["status"] == "not_passed"


def test_full_cli_acquisition_total_loss_keeps_every_result_and_optional_gap(tmp_path, monkeypatch):
    monkeypatch.setenv("FUYAO_API_KEY", "sample-api-credential")
    monkeypatch.setenv("TUSHARE_TOKEN", "sample-post-credential")
    calls = []

    def upstream(request):
        calls.append(request)
        return httpx.Response(403, json={"error": "sample-api-credential sample-post-credential"})

    report = verify(tmp_path, upstream, "--start", "2026-11-24", "--end", "2026-11-26")
    assert report["status"] == "not_passed"
    assert set(report["idempotence"]["passes"][0]["results"]) == {
        "market_short", "market_mid", "market_long", "stock_initial", "stock_recheck"}
    assert "sample-api-credential" not in json.dumps(report)
    assert "sample-post-credential" not in json.dumps(report)
    assert next(r for r in calls if r.url.host == "api.tushare.pro").content.count(b"sample-post-credential")
    assert report["sources"]["macro:us10y"]["status"] == "source_unconnected"
    assert any(event["inputs"].get("thscode") for rec in report["sources"].values() for event in rec["http"])
    assert report["sources"]["daily_bar"]["stopped_sources"]
    assert report["sources"]["daily_bar"]["deliveries"][0]["selected_count"] == 0
    assert "daily_bar" in report["required_failures"]


def test_future_release_cannot_claim_consumption_from_cached_earlier_period(tmp_path):
    key = "macro:cpi_yoy"
    publication = ["2026-09-12"]
    value = [0.2]
    def upstream(req):
        assert req.url.host == "www.stats.gov.cn"
        if req.url.path.endswith("/index.html"):
            return httpx.Response(200, text='<a href="aug.html">2026年8月份居民消费价格同比上涨</a>')
        if req.url.path.endswith("aug.html"):
            return httpx.Response(200, text=f'<meta name="PubDate" content="{publication[0]}">'
                                  f'全国居民消费价格同比上涨{value[0]}%。')
        return httpx.Response(404)

    args = ("--source", key, "--start", "2026-08-01", "--end", "2026-08-31")
    first = verify(tmp_path, upstream, *args)
    assert first["sources"][key]["deliveries"][0]["selected_count"] == 1
    publication[0], value[0] = "2026-11-30", 0.9
    retry = verify(tmp_path, upstream, *args)
    receipt = retry["sources"][key]
    assert receipt["parsed"]["sample"]["value"] == .9
    assert receipt["deliveries"][0]["latest_selected"] == "2026-08-31"
    assert receipt["deliveries"][0]["selected_count"] == 0
    assert receipt["status"] == "not_yet_published"


def test_scoped_pair_passes_when_full_seven_years_are_consumed(tmp_path):
    from test_public_research_long import LongHistory

    history = LongHistory()
    report = verify(tmp_path, history.request, "--source", "csindex", "--source", "chinabond",
                    "--start", "2018-01-01", "--end", "2025-12-31")
    assert report["status"] == "passed"
    assert report["long_pair"]["covered_months"] == 84
    assert report["sources"][PE]["parsed"]["count"] == 96
    assert any(r["cited_count"] > 0 for r in report["sources"][PE]["deliveries"])
    assert report["idempotence"]["unchanged"]
    narrow = verify(tmp_path, history.request, "--source", "csindex", "--source", "chinabond",
                    "--start", "2025-12-01", "--end", "2025-12-31")
    assert narrow["status"] == "not_passed"
    assert narrow["long_pair"]["covered_months"] == 1
    assert narrow["delivered_long_pair"]["covered_months"] == 84


def test_console_unconnected_source_has_json_receipt_and_failing_exit_status(tmp_path, capsys, monkeypatch):
    from roll.v3.cli import main

    monkeypatch.setenv("ROLL_ENV", "production")
    status = main(["--data-dir", str(tmp_path), "research", "verify-sources", "--source", "risk:epu"])
    assert json.loads(capsys.readouterr().out)["status"] == "not_passed"
    assert status != 0


def test_stock_recheck_consumes_newly_readable_material_then_reuses_result(tmp_path, monkeypatch):
    from roll.v3.storage import instant

    monkeypatch.setenv("FUYAO_API_KEY", "fixture-credential")
    read = []
    def upstream(req):
        path = req.url.path
        if path.endswith("adjustment-factors"):
            return httpx.Response(200, json={"code": 0, "data": {"item": []}})
        if path.endswith("/prices/historical"):
            return httpx.Response(200, json={"code": 0, "data": {"item": [
                dict(date_ms=int(instant(day).timestamp()*1000), open_price=10, high_price=11,
                     low_price=9, close_price=10, turnover=3000, volume=50)
                for day in ("2026-11-25", "2026-11-26")]}})
        if path.endswith("szse_stock.json"):
            return httpx.Response(200, json={"stockList": [{"code": "600362", "orgId": "org"}]})
        if path.endswith("/hisAnnouncement/query"):
            return httpx.Response(200, json={"hasMore": False, "announcements": [
                dict(secCode="600362", announcementId="jc", announcementTitle="2026年第三季度报告",
                     announcementTime=int(instant("2026-11-25").timestamp()*1000), adjunctUrl="jc.html?access_token=temporary-download-credential")]})
        if path == "/api/qt/stock/kline/get":
            return httpx.Response(200, json={"rc": 0, "data": {"market": 1, "code": "600362", "klines": []}})
        assert path == "/jc.html"
        read.append(path)
        markup = "<table><tr><th>分产品</th><th>营业收入（万元）</th></tr><tr><td>自产精矿</td><td>123</td></tr></table>"
        return httpx.Response(200, text="%PDF-1.4" if len(read) == 1 else markup)

    report = verify(tmp_path, upstream, "--source", "daily_bar", "--source", "disclosure",
                    "--start", "2026-11-25", "--end", "2026-11-26")
    assert "temporary-download-credential" not in json.dumps(report)
    assert report["sources"]["daily_bar"]["status"] == "obtained"
    deliveries = report["sources"]["stock:financial_disclosure"]["deliveries"]
    assert deliveries[0]["scenario"] == "stock_initial"
    assert not deliveries[0]["selected_count"]
    assert any(d["scenario"] == "stock_recheck" and d["selected_count"] == 1 for d in deliveries)
    assert report["idempotence"]["unchanged"]


def test_historical_margin_retry_queries_requested_session_with_current_receipt_time(tmp_path):
    from roll.v3.etf_sources import BROWSER

    queried = []
    def upstream(req):
        assert req.headers["User-Agent"] == BROWSER
        assert req.extensions["timeout"]["read"] == 20
        assert req.url.host == "query.sse.com.cn"
        queried.append(req.url.params["detailsDate"])
        return httpx.Response(200, json={"result": []})

    verify(tmp_path, upstream, "--source", "margin", "--start", "2024-01-23", "--end", "2024-01-23")
    assert set(queried) == {"20240123"}


def test_test_environment_requires_injected_transport_before_http_or_sqlite(tmp_path):
    with pytest.raises(ValueError, match="ROLL_ENV=test"):
        run(["research", "verify-sources", "--source", "csindex"], data_dir=tmp_path)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("code, expected", [(3002, "obtained"), (0, "obtained"), (5001, "fetch_failed"),
                                            (None, "fetch_failed")])
def test_factor_receipt_requires_a_successfully_parsed_event_window(tmp_path, monkeypatch, code, expected):
    monkeypatch.setenv("FUYAO_API_KEY", "fixture")
    key = "adjustment_factor"

    def upstream(req):
        if req.url.path.endswith("/adjustment-factors"):
            assert req.url.params["thscode"] == "600362.SH"
            return httpx.Response(200, json={"code": code, "data": {"item": []}})
        return httpx.Response(200, json={"code": 0, "data": {"item": []}})

    # A weekend-only window has no requested trading sessions.
    start, end = ("2026-11-21", "2026-11-22") if code is None else ("2026-10-01", "2026-11-26")
    report = verify(tmp_path, upstream, "--source", key, "--start", start, "--end", end)
    receipt = report["sources"][key]
    assert bool(receipt["http"]) == (code is not None)
    assert receipt["status"] == expected
    assert receipt["parsed"]["count"] == 0
    if expected == "obtained":
        assert report["status"] == "passed"
        assert receipt["gaps"] == []


def test_nbs_receipt_names_internal_missing_month_and_timeout_page(tmp_path):
    from roll.v3.research_pipeline import ResearchService

    repaired = False

    def upstream(req):
        page = req.url.path.split("/")[-1]
        if page == "index.html":
            return httpx.Response(200, text="".join(
                f'<a href="cpi{m}.html">2026年{m}月居民消费价格同比上涨</a>' for m in ((10, 9, 8) if repaired else (10, 8))))
        if page.startswith("cpi"):
            return httpx.Response(200, text="全国居民消费价格同比上涨0.5%。")
        if repaired:
            return httpx.Response(404)
        raise httpx.ReadTimeout("private-value", request=req)

    report = verify(tmp_path, upstream, "--source", "macro:cpi_yoy", "--start", "2026-08-01", "--end", "2026-10-31")
    receipt = report["sources"]["macro:cpi_yoy"]
    assert receipt["status"] == "partial"
    attempt = receipt["attempts"][0]
    assert attempt["committed_periods"] == ["2026-08-31", "2026-10-31"]
    assert attempt["remaining_periods"] == ["2026-09-30"]
    assert attempt["failures"][0]["reason"] == "timeout"
    assert attempt["failures"][0]["locator"].endswith("/index_1.html")
    assert "private-value" not in str(report)

    repaired = True
    recovered = verify(tmp_path, upstream, "--source", "macro:cpi_yoy", "--start", "2026-08-01", "--end", "2026-10-31")
    latest = recovered["sources"]["macro:cpi_yoy"]["attempts"][0]
    assert latest["status"] == "obtained"
    service = ResearchService(tmp_path / "verify-sources")
    history = [r for check in service.sync_log() for r in check["request"].get("source_receipts", [])]
    assert attempt in history and latest in history


def test_margin_verification_reports_unpublished_session_without_source_requests(tmp_path):
    def upstream(req):
        pytest.fail(f"交易日自身的两融明细尚未到 T+1 披露边界 {req.url}")

    report = verify(tmp_path, upstream, "--source", "margin", "--start", "2026-11-27", "--end", "2026-11-27")
    receipt = report["sources"]["market:margin_buy"]
    assert receipt["status"] == "not_yet_published"
    assert receipt["attempts"][0]["pending_periods"] == ["2026-11-27"]


def test_verification_keeps_non_shenwan_host_on_default_trust(tmp_path, monkeypatch):
    from shenwan_tls import CERTS, HOST, offline_publisher

    with offline_publisher(monkeypatch, tmp_path, hosts=(HOST, "api.tushare.pro")):
        # The same certificate is valid for both hosts, signed by the private publisher CA.
        monkeypatch.setenv("TUSHARE_TOKEN", "isolated-history-token")
        monkeypatch.setenv("ROLL_SHENWAN_CA_FILE", str(CERTS / "ca.pem"))
        report = run(["research", "verify-sources", "--source", "industry"], data_dir=tmp_path, clock=lambda: NOW)
    receipt = report["sources"]["industry_membership"]
    events = receipt["http"]
    assert any(e["locator"].startswith("https://api.tushare.pro") and e.get("error") == "ConnectError" for e in events)
    assert any(e["locator"].startswith("https://" + HOST) and e["status_code"] == 200 for e in events)
    assert "isolated-history-token" not in str(report)


def test_verify_prefers_historical_membership_covering_requested_dates(tmp_path, monkeypatch):
    monkeypatch.setenv("TUSHARE_TOKEN", "")
    monkeypatch.delenv("TUSHARE_TOKEN")
    config = tmp_path / ".env"
    config.write_text("TUSHARE_TOKEN=historical-access-token\n")
    monkeypatch.setenv("ROLL_ENV_FILE", str(config))
    requested = []

    def respond(req):
        requested.append(req.url.path)
        if req.url.host == "api.tushare.pro":
            params = json.loads(req.content)["params"]
            rows = [["600362.SH", "江西铜业", "801055.SI", "工业金属", "20200102", "20251128"]]
            return httpx.Response(200, json={"code": 0, "data": {
                "fields": ["ts_code", "name", "l2_code", "l2_name", "in_date", "out_date"],
                "items": rows if params["is_new"] == "N" else []}})
        return httpx.Response(200, json={"code": 200, "data": []})

    report = verify(tmp_path, respond, "--source", "industry", "--start", "2025-11-20", "--end", "2025-11-27")
    assert not any("/current/" in path for path in requested)
    sample = report["sources"]["industry_membership"]["parsed"]["sample"]
    assert sample["value"]["effective_end"] == "2025-11-27"
    assert "historical-access-token" not in str(report)


@pytest.mark.parametrize("old_end,expected,missing", [
    ("20251122", "partial", [["2025-11-22", "2025-11-24"]]),
    ("20240101", "fetch_failed", [["2025-11-20", "2025-11-27"]]),
])
def test_historical_membership_reports_uncovered_intervals(tmp_path, monkeypatch, old_end, expected, missing):
    monkeypatch.setenv("TUSHARE_TOKEN", "fixture")
    publisher_calls = []

    def respond(req):
        if req.url.host == "api.tushare.pro":
            old = json.loads(req.content)["params"]["is_new"] == "N"
            start, end = ("20200102", old_end) if old else ("20251125" if expected == "partial" else "20260101", None)
            return httpx.Response(200, json={"code": 0, "data": {
                "fields": ["ts_code", "name", "l2_code", "l2_name", "in_date", "out_date"],
                "items": [["600362.SH", "江西铜业", "801055.SI", "工业金属", start, end]]}})
        publisher_calls.append(req.url.path)
        if req.url.path.endswith("/current/"):
            rows = [dict(swindexcode="801055", swindexname="工业金属")]
        elif req.url.path.endswith("component_stocks/"):
            rows = [dict(stockcode="600362", stockname="江西铜业", beginningdate="2026-01-01")]
        else:
            return httpx.Response(200, json={"code": 200, "data": []})
        return httpx.Response(200, json={"code": 200, "data": {"count": 1, "results": rows}})

    result = verify(tmp_path, respond, "--source", "industry", "--start", "2025-11-20", "--end", "2025-11-27")
    receipt = result["sources"]["industry_membership"]
    assert receipt["status"] == expected
    assert any(path.endswith("/current/") for path in publisher_calls)
    assert all(attempt["remaining_intervals"] == missing for attempt in receipt["attempts"])
    assert missing[0][0] in receipt["gaps"][-1]["required_evidence"]


@pytest.mark.parametrize("fault", ["directory", "article"])
def test_nbs_timeout_and_scheduled_month_share_one_scoped_receipt(tmp_path, fault):
    def upstream(req):
        path = req.url.path
        if path.endswith("/bnxxfb/"):
            body = ('2026年国家统计局主要统计信息发布日程表<table><tr><td>5</td><td>居民消费价格指数月度报告</td>'
                    + '<td>28/六</td>' * 12 + '</tr><tr>' + '<td>9:30</td>' * 12 + '</tr></table>')
        elif path.endswith("/index.html"):
            body = '<a href="sep.html">2026年9月份居民消费价格同比上涨</a>'
            if fault == "article":
                body += '<a href="aug.html">2026年8月份居民消费价格同比上涨</a>'
        elif path.endswith("/sep.html"):
            body = "全国居民消费价格同比上涨0.5%。"
        else:
            raise httpx.ReadTimeout("private-value", request=req)
        return httpx.Response(200, text=body)

    for end, pending in [("2026-10-31", ["2026-10-31"]), ("2026-09-30", [])]:
        report = verify(tmp_path / end, upstream, "--source", "macro:cpi_yoy", "--start", "2026-08-01", "--end", end)
        receipt = report["sources"]["macro:cpi_yoy"]
        attempt = receipt["attempts"][0]
        assert receipt["status"] == "partial"
        assert attempt["pending_periods"] == pending
        assert attempt["committed_periods"] == ["2026-09-30"]
        assert attempt["remaining_periods"] == ["2026-08-31", *pending]
        assert attempt["failures"][0]["reason"] == "timeout"
        assert bool([gap for gap in receipt["gaps"] if gap["reason"] == "not_yet_published"]) == bool(pending)

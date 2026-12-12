"""The researcher's public evidence interface, including cost and failure boundaries."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json

import httpx
import pytest

from roll.v3.public_evidence import acquire_evidence
from roll.v3.public_fetch import PublicFetch
from roll.v3.research_changes import compare
from roll.v3.storage import instant


NOW = instant("2026-12-12T16:30:00+08:00")
STOCK = "600150.SH"
VENDOR = "https://data-api.investoday.net/data"


def announcement(identifier="101", **fields):
    return {**dict(secCode="600150", announcementTitle="公司重大合同公告", announcementId=identifier,
                   announcementTime=int((NOW - timedelta(days=1)).timestamp()) * 1000,
                   adjunctUrl=f"finalpage/{identifier}.PDF"), **fields}


def cninfo(calls, catalog, *, status=200, body=b"%PDF-1.7"):
    def respond(req):
        calls.append((str(req.url), req.content.decode()))
        assert "apiKey" not in req.headers
        if req.url.path.endswith("szse_stock.json"):
            return httpx.Response(200, json={"stockList": [dict(code="600150", orgId="org")]})
        if req.url.path.endswith("/query"):
            return httpx.Response(status, json=dict(hasMore=False, announcements=catalog))
        assert req.url.host == "static.cninfo.com.cn"
        return httpx.Response(200, content=body)
    return httpx.MockTransport(respond)


def query(tmp_path, transport, **args):
    return acquire_evidence(tmp_path, symbol=STOCK, clock=lambda: NOW, transport=transport,
                            as_of=NOW.isoformat(), **args)


def test_only_specific_failed_public_requests_use_vendor_and_no_repeat(tmp_path, monkeypatch):
    monkeypatch.setenv("INVESTODAY_API_KEY", "mock-private")
    for key in ("DAILY_REQUESTS", "SYMBOLS", "SCOPES"):
        monkeypatch.delenv("ROLL_INVESTODAY_" + key, raising=False)
    requests = []

    def respond(req):
        if req.url.host != "data-api.investoday.net":
            assert "apiKey" not in req.headers
            if req.url.path.endswith("szse_stock.json"):
                return httpx.Response(200, json={"stockList": [dict(code="600150", orgId="org")]})
            return httpx.Response(500)
        assert req.headers["apiKey"] == "mock-private"
        assert "原油轮" not in str(dict(req.url.params))
        requests.append(req.url.path)
        if req.url.path.endswith("/content"):
            data = dict(announcementId="12", content="原油轮合同已签订")
        else:
            assert req.url.params["stockCode"] == "600150"
            data = dict(stockCode="600150", title="重大合同公告", date="2026-12-11", announcementId="12")
        return httpx.Response(200, json=dict(code=0, data=[data]))

    transport = httpx.MockTransport(respond)
    query(tmp_path, transport, kind="contract", catalog_only=True)
    query(tmp_path, transport, document_id="cninfo:101", page=1)
    assert requests == []
    for _ in range(2):
        result = query(tmp_path, transport, kind="contract", keyword="原油轮")
        assert result["status"] == "partial"
        material, = result["materials"]
        assert "原油轮" in material["content"] and "Investoday" in material["source"]
        assert "#page" not in material["locator"] and "mock-private" not in str(result)
    assert requests == ["/data/announcements", "/data/announcements/content"]
    monkeypatch.setenv("ROLL_INVESTODAY_DAILY_REQUESTS", "0")
    query(tmp_path / "off", transport, kind="contract", keyword="原油轮")
    assert len(requests) == 2


@pytest.mark.parametrize("plain,keyword", [("", "原油轮"), ("毛利率", "毛利率")])
def test_unreadable_page_or_missing_table_can_use_positioned_mineru_output(tmp_path, monkeypatch, plain, keyword):
    from types import SimpleNamespace
    monkeypatch.setattr("roll.v3.public_evidence.PdfReader", lambda _: SimpleNamespace(
        pages=[SimpleNamespace(extract_text=lambda **_: plain)]))
    calls = []

    def parse(client, response, deadline):
        calls.append(response.request.url.host)
        return dict(provider="local-mineru", page_count=1, received_at=NOW.isoformat(),
                    pages={"1": "原油轮<table><tr><td>毛利率</td><td>10%</td></tr></table>"})

    monkeypatch.setattr("roll.v3.public_evidence.parse_public_pdf", parse)
    transport = cninfo([], [announcement()])
    query(tmp_path, transport, catalog_only=True)
    assert not calls
    data = query(tmp_path, transport, document_id="cninfo:101", page=1, keyword=keyword)
    material, = data["materials"]
    assert material["parser"] == "local-mineru" and material["locator"].endswith("#page=1")
    assert "10%" in material["content"] and calls == ["static.cninfo.com.cn"]


def test_no_table_is_explicit_and_absent_word_in_readable_text_does_not_call_ocr(tmp_path, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr("roll.v3.public_evidence.PdfReader", lambda _: SimpleNamespace(
        pages=[SimpleNamespace(extract_text=lambda **_: "毛利率变化参见下表")]))
    calls = []
    monkeypatch.setattr("roll.v3.public_evidence.parse_public_pdf", lambda *args: calls.append(1))
    transport = cninfo([], [announcement()])
    assert not query(tmp_path, transport, kind="contract", keyword="现金流量表")["materials"]
    assert not calls
    data = query(tmp_path, transport, kind="contract", keyword="毛利率")
    assert data["status"] == "partial" and data["materials"][0]["unverified_table"]
    assert data["gaps"][0]["reason"] == "missing_table" and calls == [1]


def test_vendor_echoing_secret_is_not_cached_or_published(tmp_path, monkeypatch):
    monkeypatch.setenv("ROLL_INVESTODAY_DAILY_REQUESTS", "1")
    monkeypatch.setenv("ROLL_INVESTODAY_SCOPES", "report")
    monkeypatch.setenv("ROLL_INVESTODAY_SYMBOLS", STOCK)
    token = "fixture-sensitive-key"
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=dict(code=0, data=[dict(content=token)])))
    with httpx.Client(transport=transport) as client:
        reader = PublicFetch(tmp_path, client, lambda: NOW, symbol=STOCK)
        with pytest.raises(ValueError):
            reader.get(VENDOR + "/announcements", headers={"apiKey": token})
        assert token.encode() not in reader.path.read_bytes() and token not in str(reader.receipts)


def test_local_search_pages_and_origin_cache(tmp_path, monkeypatch):
    class Page:
        def __init__(self, text):
            self.text = text

        def extract_text(self, extraction_mode):
            assert extraction_mode == "layout"
            return self.text

    class Reader:
        def __init__(self, _):
            self.pages = [Page("表头 单位为万元"), Page("合同原油轮生效"), Page("附注 暂未审核。"), Page("")]

    monkeypatch.setattr("roll.v3.public_evidence.PdfReader", Reader)
    calls = []
    transport = cninfo(calls, [announcement(), announcement("102", secCode="000001"),
                                announcement("103", announcementTime=int((NOW + timedelta(hours=2)).timestamp()) * 1000)])
    catalog = query(tmp_path, transport, kind="contract", catalog_only=True)
    assert catalog["status"] == "obtained" and not catalog["materials"]
    assert [item["document_id"] for item in catalog["documents"]] == ["cninfo:101"]
    assert len(calls) == 2
    found = query(tmp_path, transport, kind="contract", keyword="原油轮")
    material, = found["materials"]
    assert material["locator"].endswith("#page=2")
    assert all(text in material["content"] for text in ("单位为万元", "合同原油轮生效", "暂未审核"))
    assert len(material["original_sha256"]) == 64 and material["symbol"] == STOCK
    more, = query(tmp_path, transport, document_id="cninfo:101", page=3)["materials"]
    assert more["locator"].endswith("#page=3")
    assert more["original_sha256"] == material["original_sha256"] and more["sha256"] != material["sha256"]
    scanned = query(tmp_path, transport, document_id="cninfo:101", page=4)
    assert not scanned["materials"] and "扫描件" in str(scanned["gaps"])
    assert sum(url.endswith(".PDF") for url, _ in calls) == 1
    assert "原油轮" not in str(calls)


def test_stale_or_tampered_origins_never_turn_into_clean_scans(tmp_path):
    calls = []
    result = query(tmp_path, cninfo(calls, [announcement(adjunctUrl="https://example.org/forged.pdf")]))
    assert result["status"] == "fetch_failed" and not result["materials"] and len(calls) == 2
    failure = query(tmp_path / "other", cninfo(calls, [], status=500), catalog_only=True)
    assert failure["status"] == "fetch_failed" and "HTTP 500" in str(failure["gaps"])
    assert query(tmp_path / "empty", cninfo(calls, []), catalog_only=True)["status"] == "empty"


def test_inaccessible_report_uses_unambiguous_mirror_but_never_for_page_numbers(tmp_path):
    def respond(req):
        if req.url.path.endswith("szse_stock.json"):
            return httpx.Response(200, json={"stockList": [dict(code="600150", orgId="org")]})
        if req.url.path.endswith("/query"):
            return httpx.Response(200, json=dict(hasMore=False, announcements=[
                announcement(announcementTitle="2026年半年度报告")]))
        if req.url.host == "static.cninfo.com.cn":
            return httpx.Response(500)
        if req.url.path.endswith(".phtml"):
            return httpx.Response(200, text='2026-12-11 <a href="/corp/view/vCB_AllBulletinDetail.php?stockid=600150&id=5">2026年半年度报告</a>')
        return httpx.Response(200, text="<p>订单原文</p>")

    transport = httpx.MockTransport(respond)
    data = query(tmp_path, transport, kind="report", keyword="订单")
    assert data["status"] == "partial"
    mirror, = data["materials"]
    assert mirror["document_id"] == "cninfo:101" and "镜像" in mirror["locator"]
    assert "original_sha256" not in mirror and mirror["mirror_sha256"]
    assert not query(tmp_path, transport, page=2, document_id="cninfo:101")["materials"]


@pytest.mark.parametrize("fields", [
    {"document_id": "file:///C:/user"}, {"document_id": "https://example.org"},
    {"page": -3}, {"page": True, "document_id": "cninfo:1"}, {"keyword": "x" * 100},
    {"kind": "shell"}, {"start": "2010-01-01"},
])
def test_invalid_public_calls_stop_before_network(tmp_path, fields):
    calls = []
    with pytest.raises(ValueError):
        query(tmp_path, cninfo(calls, []), **fields)
    assert calls == []


def test_meter_requires_scope_symbol_and_shared_quota(tmp_path, monkeypatch):
    calls = []

    def respond(req):
        calls.append(req.url.path)
        return httpx.Response(200, json=dict(data=[{"value": 10}], code=0))

    monkeypatch.setenv("INVESTODAY_API_KEY", "test-private")
    for key in ("DAILY_REQUESTS", "SYMBOLS", "SCOPES"):
        monkeypatch.delenv("ROLL_INVESTODAY_" + key, raising=False)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        reader = PublicFetch(tmp_path, client, lambda: NOW, symbol=STOCK)
        url = VENDOR + "/announcements"
        assert reader.limit("report") == 4 and reader.limit("industry") == 0
        monkeypatch.setenv("ROLL_INVESTODAY_DAILY_REQUESTS", "0")
        with pytest.raises(ValueError):
            reader.get(url)
        monkeypatch.setenv("ROLL_INVESTODAY_DAILY_REQUESTS", "1")
        monkeypatch.setenv("ROLL_INVESTODAY_SCOPES", "report,industry")
        monkeypatch.setenv("ROLL_INVESTODAY_SYMBOLS", "600362.SH")
        with pytest.raises(ValueError):
            reader.get(url)
        assert not calls
        monkeypatch.setenv("ROLL_INVESTODAY_SYMBOLS", STOCK)
        assert reader.get(url, headers={"apiKey": "test-private"}).json()["code"] == 0
        other = PublicFetch(tmp_path, client, lambda: NOW, symbol=STOCK)
        assert other.get(url).json()["code"] == 0
        with pytest.raises(ValueError):
            other.get(VENDOR + "/industries")
        assert calls == ["/data/announcements"]
        assert "test-private" not in json.dumps(reader.receipts)
        assert b"test-private" not in reader.path.read_bytes()


def test_network_failure_costs_one_request_and_parallel_attempts_are_coalesced(tmp_path, monkeypatch):
    monkeypatch.setenv("ROLL_INVESTODAY_DAILY_REQUESTS", "2")
    monkeypatch.setenv("ROLL_INVESTODAY_SCOPES", "industry")
    calls = []

    def failed(req):
        calls.append(req.url.path)
        return httpx.Response(503)

    def check(fetch):
        with pytest.raises(httpx.HTTPError):
            fetch.get(VENDOR + "/industries")

    with httpx.Client(transport=httpx.MockTransport(failed)) as client:
        fetches = [PublicFetch(tmp_path, client, lambda: NOW) for _ in range(4)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(check, fetches))
        assert len(calls) == 1
        fetches[0].revision = "fresh"
        check(fetches[0])
        assert len(calls) == 2


def test_distinct_industry_levels_and_multiple_pages_have_no_self_revision():
    rows = [dict(series="industry_membership", period_date="2021-12-13", source="申万",
                 locator="原表", unit="代码", basis_version=1, disclosed_at=None, available_at=None,
                 value=dict(level=level, index_symbol=code))
            for level, code in [(1, "801740.SI"), (2, "801744.SI")]]
    pages = [dict(document_id="cninfo:1", title="报告", source="巨潮", locator=str(i), sha256=str(i))
             for i in range(1, 3)]
    previous = dict(public_input=dict(observations=rows, materials=pages))
    assert compare(previous, rows[::-1], {}, pages[::-1])[1] == []
    other = {**pages[0], "source": "已核实镜像", "sha256": "mirror"}
    changes = compare(previous, rows, {}, [other])[1]
    assert "来源切换" in str(changes) and "公告更正" not in str(changes)
    revised = {**pages[0], "document_id": "cninfo:9", "correction_of": "cninfo:1"}
    assert "公告更正" in str(compare(previous, rows, {}, [revised])[1])


def test_stock_can_read_public_material_without_any_price_request(tmp_path):
    from roll.v3.research_series import ensure_series_ready
    args = dict(target_type="stock", target_id=STOCK, as_of=NOW.isoformat(), requested_at=NOW.isoformat(),
                purpose="LIVE_RUN", scenario_id="stock_initial")
    doc = dict(source="交易所", title="经营简报", locator="第8页", document_id="cninfo:1",
               received_at=NOW.isoformat(), excerpt="待核原始合同。")
    calls = []

    def provider(request):
        assert request["dependencies"] == []
        calls.append(request["target_id"])
        return {"materials": [doc]}

    for mode in ("disclosures_only", "evidence_only"):
        _, rows, _, response = ensure_series_ready(tmp_path, [], {**args, mode: True}, provider)
        assert not rows and response["materials"][0]["content"] == doc["excerpt"]
    assert calls == [STOCK]


def test_product_fee_is_question_specific_and_reuses_the_same_publication(tmp_path, monkeypatch):
    from roll.v3.public_stock import collect_stock

    monkeypatch.setenv("INVESTODAY_API_KEY", "fake-private")
    monkeypatch.setenv("ROLL_INVESTODAY_SYMBOLS", STOCK)
    monkeypatch.setenv("ROLL_INVESTODAY_SCOPES", "products")
    monkeypatch.setenv("ROLL_INVESTODAY_DAILY_REQUESTS", "3")
    calls = []
    catalog = [announcement(announcementTitle="2026年半年度报告", adjunctUrl="finalpage/101.html")]

    def respond(req):
        calls.append(str(req.url))
        if req.url.path.endswith("szse_stock.json"):
            return httpx.Response(200, json={"stockList": [dict(code="600150", orgId="org")]})
        if req.url.path.endswith("/query"):
            return httpx.Response(200, json=dict(hasMore=False, announcements=catalog))
        if req.url.host == "static.cninfo.com.cn":
            return httpx.Response(200, text="<p>主要经营情况</p><p>业务集中在主营造船板块。</p>")
        assert req.url.path.endswith("/chain/com-main-pro")
        return httpx.Response(200, json={"code": 0, "data": [dict(stockCode="600150", productName="货船",
                              publishDate="2026-12-11", reportDateEnd="2026-06-30", productIncome=100)]})

    def collect(question, now):
        request = dict(as_of=now.isoformat(), target_id=STOCK, target_type="stock", question=question,
                       dependencies=[], missing_sessions={}, disclosures_only=True)
        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            return collect_stock(request, client=client, clock=lambda: now, data_dir=tmp_path)

    collect("合同生效了吗", NOW)
    assert not any("investoday" in url for url in calls)
    a = collect("产品收入的构成", NOW)
    b = collect("产品收入是否集中", NOW + timedelta(days=1))
    assert sum("investoday" in url for url in calls) == 1
    assert sum(url.endswith("101.html") for url in calls) == 1
    assert any(r.get("requested") for r in a["source_receipts"] if r["source"] == "Investoday")
    assert [r["transport_status"] for r in b["source_receipts"] if r["source"] == "Investoday"] == ["cached"]
    assert "fake-private" not in str(a)


def test_product_endpoint_cannot_fill_currency_and_industry_header():
    from roll.v3.investoday_disclosure import supplement

    doc = dict(kind="directory", period_date="2026-06-30", document_id="cninfo:1", disclosed_at="2026-08-30")
    report = {**doc, "kind": "report", "sections": [dict(kind="segment", title="主营业务分产品",
              columns=["产品", "营业收入"], rows=[["造船", "100"]], unit="")] }
    assert supplement(None, "never-used", STOCK, {"as_of": NOW.isoformat()}, [doc, report], lambda: NOW) == ([], [])

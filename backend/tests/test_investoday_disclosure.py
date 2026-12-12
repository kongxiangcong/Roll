import json

import httpx

from roll.v3.investoday_disclosure import supplement
from roll.v3.research_materials import material_records
from roll.v3.storage import instant


def test_data_enters_stock_materials_and_resolves_only_matching_directory():
    now = "2026-12-08T20:00:00+08:00"
    request = dict(target_type="stock", target_id="600150.SH", as_of=now, requested_at=now)
    doc = dict(kind="directory", symbol="600150.SH", document_id="cninfo:1", title="中国船舶2026年半年度报告",
               period_date="2026-06-30", disclosed_at="2026-08-31", received_at=now)
    calls = []

    def respond(req):
        calls.append(req.url.path)
        assert req.headers["apiKey"] == "test"
        if req.url.path.endswith("/announcements"):
            assert req.url.params["stockCode"] == "600150"
            rows = [dict(stockCode="600150", date="2026-08-31", title="中国船舶:" + doc["title"], announcementId=5)]
        elif req.url.path.endswith("/content"):
            assert req.url.params["announcementId"] == "5"
            rows = [dict(announcementId=5, content="本期经营活动现金流增加。")]
        else:
            assert json.loads(req.content)["stockCodes"] == ["600150"]
            row = dict(stockCode="600150", productName="货船", publishDate="2026-08-31",
                       reportDateEnd="2026-06-30", productIncome=120, productIncomeRatio=0.6)
            rows = [row, {**row, "stockCode": "000001", "productName": "其他公司"},
                    {**row, "publishDate": "2026-12-10", "productName": "未来披露"}]
        return httpx.Response(200, json=dict(code=0, data=rows))

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        docs, receipts = supplement(client, "test", "600150.SH", request, [doc], lambda: instant(now))
    other = {**doc, "document_id": "cninfo:2", "title": "未取得正文的更正公告"}
    _, rows, gaps = material_records(request, dict(materials=[doc, *docs, other]))
    assert len(rows) == 2 and len(calls) == 3
    assert [g["question"] for g in gaps] == [other["title"]]
    assert all(r["status"] == "obtained" for r in receipts)
    product, = [r["payload"] for r in rows if "主营产品" in r["source"]]
    assert "货船 | 120 | 0.6" in product["content"]
    assert all(term not in product["content"] for term in ("其他公司", "未来披露"))


def test_http_success_with_business_error_does_not_create_materials():
    def respond(req):
        return httpx.Response(200, json={"code": 40008, "data": []})
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        docs, receipts = supplement(client, "test", "600150.SH", {"as_of": "2026-12-08"}, [], instant)
    assert not docs
    assert all(r["status"] == "fetch_failed" and r["business_code"] == 40008 for r in receipts)


def test_one_disclosure_with_multiple_renderings_remains_in_stock_snapshot(tmp_path):
    from roll.v3.market import append_observations, read_snapshot
    from roll.v3.research_series import _selection

    now = "2026-12-08T20:00:00+08:00"
    request = dict(target_type="stock", target_id="600150.SH", as_of=now, requested_at=now, purpose="LIVE_RUN")
    doc = dict(document_id="cninfo:1", title="2026年半年度报告", period_date="2026-06-30",
               disclosed_at="2026-08-31", received_at=now, available_at=now)
    items = [{**doc, "source": source, "locator": source, "excerpt": body} for source, body in (
        ("Investoday 公告原文摘录", "简短正文"), ("巨潮资讯", "原始正文"),
        ("巨潮资讯、新浪财经公开报告正文", "原始正文与可读分部表"))]
    series, records, _ = material_records(request, {"materials": items})
    append_observations(tmp_path, records)
    scope = [dict(series=series, symbol=request["target_id"], start="2026-01-01", end=now[:10])]
    snapshot = _selection(tmp_path, request, scope)
    row, = read_snapshot(tmp_path, snapshot, series=series)["observations"]
    assert row["payload"]["content"] == "原始正文与可读分部表"

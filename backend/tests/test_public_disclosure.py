import httpx
import pytest

from roll.v3.storage import instant


def test_catalog_links_readable_tables_to_the_same_security_announcement_and_period():
    from roll.v3.public_disclosure import disclosures

    received = "2026-11-27T16:01:00+08:00"
    notice = dict(secCode="600362", announcementId="123", announcementTitle="2025年年度报告",
                  announcementTime=1774540800000, adjunctUrl="finalpage/2026-03-27/123.html")
    table = "<table><tr><td>分产品</td><td>营业收入</td><td>营业成本</td><td>毛利率（%）</td></tr>" \
            "<tr><td>自产铜精矿</td><td>320</td><td>200</td><td>37.5</td></tr></table>"
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if request.url.path.endswith("szse_stock.json"):
            return httpx.Response(200, json={"stockList": [{"code":"600362","orgId":"gssh0600362"}]})
        if request.url.path.endswith("/query"):
            return httpx.Response(200, json={"announcements": [notice], "hasMore": False})
        return httpx.Response(200, text="<html><p>主要经营情况</p><p>冶炼毛利承压。</p>"
                              "<p>主营业务分产品情况</p><p>单位：万元 币种：人民币</p>" + table + "</html>")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        request = dict(as_of=received, target_id="600362.SH", target_type="stock", scenario_id="stock_recheck")
        docs = disclosures(client, request, "600362.SH", clock=lambda: instant(received), body=True)
        item = next(d for d in docs if "sections" in d)
        assert item["period_date"] == "2025-12-31"
        assert item["document_id"] == "cninfo:123" and item["symbol"] == "600362.SH"
        section = next(s for s in item["sections"] if s["kind"] == "segment")
        assert section["rows"] == [["自产铜精矿", "320", "200", "37.5"]]
        assert "万元" in section["unit"] and "人民币" in section["unit"]
        assert any("冶炼毛利承压" in s.get("markdown","") for s in item["sections"])
        calls.clear()
        only_catalog = list(disclosures(client, request, "600362.SH", clock=lambda: instant(received), body=False))
        assert all(d["kind"] == "directory" for d in only_catalog)
        assert not any(path.endswith(".html") for path in calls)


def test_download_locator_and_binary_streams_do_not_displace_readable_sections():
    from roll.v3.research_materials import freeze_disclosure
    received = "2026-11-27T17:00:00+08:00"
    doc = dict(title="报告", source="交易所", document_id="a", locator="报告", received_at=received)
    material = freeze_disclosure({**doc, "sections": [
        dict(kind="financial", locator="下载", title="附件", markdown="https://example.org/file.pdf"),
        dict(kind="financial", locator="附件", title="PDF", markdown=b"%PDF-1.7"),
        dict(kind="operations", locator="三", title="经营", markdown="冶炼毛利承压。"),
    ]}, received)
    assert [s["kind"] for s in material["sections"]] == ["operations"]


def test_fetch_failure_is_visible_as_stock_disclosure_gap_alongside_quotes(tmp_path):
    from roll.v3.research_pipeline import ResearchService
    from test_pipeline_stock import AS_OF, STOCK, observation

    def acquired(request):
        return {"observations": [observation("daily_bar", "2026-11-26", {"close": 100})],
                "gaps": [dict(series="stock:financial_disclosure", reason="fetch_failed",
                              required_evidence="重新核验巨潮 HTTP 429")]}
    result = ResearchService(tmp_path, provider=acquired).run(target_type="stock", target_id=STOCK, as_of=AS_OF)
    gap, = [g for g in result["gaps"] if g["series"] == "stock:financial_disclosure"]
    assert gap["reason"] == "fetch_failed" and "HTTP 429" in gap["required_evidence"]


def test_grouped_tables_and_plain_text_report_keep_original_headers_and_units():
    from roll.v3.public_disclosure import report_sections

    url = "https://static.cninfo.com.cn/report.html"
    sections = report_sections("""<pre>第三节 管理层讨论与分析
自产铜精矿毛利增长，外购精矿冶炼利润受压。
主营业务分行业、分产品情况
单位：千元    币种：人民币
分行业\t营业收入\t营业成本\t毛利率（%）
铜矿采选\t1,200\t900\t25
分产品\t营业收入\t营业成本\t毛利率（%）
阴极铜\t850\t833\t2
</pre>""", url)
    tables = [s for s in sections if s["kind"] == "segment"]
    assert [(s["title"], s["rows"]) for s in tables] == [
        ("主营业务分行业", [["铜矿采选", "1,200", "900", "25"]]),
        ("主营业务分产品", [["阴极铜", "850", "833", "2"]])]
    assert all("千元" in s["unit"] and s["columns"][-1] == "毛利率（%）" for s in tables)
    assert any("外购精矿冶炼利润受压" in s.get("markdown", "") for s in sections)


@pytest.mark.parametrize("duplicate_original", [False, True])
def test_pdf_catalog_original_and_correction_keep_distinct_readable_bulletins(duplicate_original):
    from roll.v3.public_disclosure import disclosures

    day = "2026-03-27"
    titles = ["2025年年度报告", "2025年年度报告（修订版）"]
    def respond(req):
        if req.url.path.endswith("szse_stock.json"):
            return httpx.Response(200, json={"stockList": [{"code": "600362", "orgId": "org"}]})
        if req.url.path.endswith("/query"):
            return httpx.Response(200, json=dict(hasMore=False, announcements=[
                dict(secCode="600362", announcementId=i, announcementTitle="江西铜业股份有限公司" + title,
                     announcementTime=int(instant(day).timestamp()*1000), adjunctUrl=f"{i}.pdf")
                for i, title in enumerate(titles)]))
        if req.url.path.endswith(".phtml"):
            assert req.url.host == "vip.stock.finance.sina.com.cn"
            mirror_titles = ["2025年年度报告", "2025年年度报告（更正版）", "2025年年度报告摘要",
                             "2024年年度报告", "2025年半年度报告"]
            if duplicate_original:
                mirror_titles.append("2025年年度报告")
            links = []
            for i, title in enumerate(mirror_titles):
                host = "https://money.finance.sina.com.cn" if i == 1 else ""
                url = f"{host}/corp/view/vCB_AllBulletinDetail.php?stockid=600362&id={i}"
                links.append(f'<tr><td>{day}</td><td><a href="{url}">江西铜业：{title}</a></td></tr>')
            return httpx.Response(200, text="<table>" + "".join(links) + "</table>")
        if req.url.path.endswith(".pdf"):
            return httpx.Response(404)
        version = req.url.params["id"]
        assert req.url.host == ("money.finance.sina.com.cn" if version == "1" else "vip.stock.finance.sina.com.cn")
        return httpx.Response(200, text=f"<p>管理层讨论与分析</p><p>自产铜精矿毛利增长版本{version}。</p>")
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        docs = list(disclosures(client, {"as_of": day}, "600362.SH", clock=lambda: instant(day), body=True))
    reports = {d["document_id"]: d for d in docs if d["kind"] == "report"}
    expected = [1] if duplicate_original else [0, 1]
    assert set(reports) == {f"cninfo:{i}" for i in expected}
    for i in expected:
        title = titles[i]
        doc = reports[f"cninfo:{i}"]
        assert doc["title"] == "江西铜业股份有限公司" + title
        assert "新浪财经" in doc["source"] and "巨潮" in doc["source"]
        assert doc["url"].endswith(f"{i}.pdf") and f"id={i}" in doc["locator"]
        assert f"版本{i}" in doc["sections"][-1]["markdown"]


def test_challenged_mirror_stops_while_other_original_report_remains_readable(tmp_path, monkeypatch):
    from roll.v3.public_stock import collect_stock

    monkeypatch.delenv("TUSHARE_TOKEN", raising=False)
    requests = []
    def respond(req):
        if req.url.host == "www.swsresearch.com":
            return httpx.Response(503)
        if req.url.path.endswith("szse_stock.json"):
            return httpx.Response(200, json={"stockList": [{"code": "600362", "orgId": "org"}]})
        if req.url.path.endswith("/query"):
            return httpx.Response(200, json=dict(hasMore=False, announcements=[
                dict(secCode="600362", announcementId=i, announcementTitle=title,
                     announcementTime=int(instant("2026-10-30").timestamp()*1000), adjunctUrl=f"{i}.{ext}")
                for i, (title, ext) in enumerate([("2026年第三季度报告", "pdf"), ("2026年半年度报告", "pdf"),
                                                   ("2025年年度报告", "html")])]))
        if req.url.host == "vip.stock.finance.sina.com.cn":
            requests.append(req.url)
            return httpx.Response(200, text="<title>安全验证</title>")
        return httpx.Response(200, text="<p>管理层讨论与分析</p><p>自产铜精矿毛利增长。</p>")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        batch = collect_stock(dict(as_of="2026-11-27", target_id="600362.SH", target_type="stock",
                                   dependencies=[{"series":"industry_membership"}], missing_sessions={}),
                              client=client, clock=lambda: instant("2026-11-27"), data_dir=tmp_path)
    assert len(requests) == 1
    assert [d["document_id"] for d in batch["materials"] if d["kind"] == "report"] == ["cninfo:2"]
    assert any(g["series"] == "stock:financial_disclosure" for g in batch["gaps"])


def test_shared_header_is_reused_under_each_named_segment_without_absorbing_other_tables():
    from roll.v3.public_disclosure import report_sections

    rows = [
        ["项目", "营业收入", "营业成本", "毛利率（%）"], ["分行业"], ["铜矿采选", "200", "140", "30"],
        ["分产品"], ["铜精矿", "150", "110", "26.7"], ["分地区"], ["国内", "100", "70", "30"]]
    html = "<p>主营业务分行业、分产品、分地区情况</p><p>单位：万元 币种：人民币</p><table>"
    html += "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows) + "</table>"
    sections = report_sections(html, "https://example.org/report")
    assert [(s["title"], s["rows"]) for s in sections] == [
        ("主营业务分行业", [["铜矿采选", "200", "140", "30"]]),
        ("主营业务分产品", [["铜精矿", "150", "110", "26.7"]])]


def test_incomplete_segment_reports_identify_missing_columns_unit_and_currency(tmp_path, monkeypatch):
    from roll.v3.public_stock import collect_stock
    monkeypatch.delenv("TUSHARE_TOKEN", raising=False)
    def respond(req):
        if req.url.path.endswith("/current/"):
            return httpx.Response(503)
        if req.url.path.endswith("szse_stock.json"):
            return httpx.Response(200, json={"stockList": [{"code": "600362", "orgId": "org"}]})
        if req.url.path.endswith("/query"):
            return httpx.Response(200, json=dict(hasMore=False, announcements=[
                dict(secCode="600362", announcementId="123", announcementTitle="2025年年度报告",
                     announcementTime=1774540800000, adjunctUrl="123.html")]))
        return httpx.Response(200, text="<table><tr><th>分产品</th><th>营业收入</th></tr>"
                                        "<tr><td>自产铜</td><td>100</td></tr></table>")
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        batch = collect_stock(dict(as_of="2026-11-27",target_id="600362.SH",target_type="stock",
                                   dependencies=[dict(series="industry_membership")],missing_sessions={}),
                              client=client, clock=lambda: instant("2026-11-27"), data_dir=tmp_path)
    report, = [d for d in batch["materials"] if d["kind"] == "report"]
    assert report["sections"][0]["rows"] == [["自产铜", "100"]]
    details = " ".join(g["required_evidence"] for g in batch["gaps"] if g["series"] == "stock:financial_disclosure")
    assert all(missing in details for missing in ["营业成本", "毛利率", "金额单位", "币种", "分行业", "cninfo:123"])


def test_failed_catalog_page_preserves_readable_first_page():
    from roll.v3.public_disclosure import disclosures
    from urllib.parse import parse_qs

    def respond(req):
        if req.url.path.endswith("szse_stock.json"):
            return httpx.Response(200, json={"stockList": [{"code": "600362", "orgId": "org"}]})
        if req.url.path.endswith("/query"):
            if parse_qs(req.content.decode())["pageNum"] == ["2"]:
                return httpx.Response(503)
            return httpx.Response(200, json=dict(hasMore=True, announcements=[
                dict(secCode="600362", announcementId="123", announcementTitle="2025年年度报告",
                     announcementTime=1774540800000, adjunctUrl="123.html")]))
        return httpx.Response(200, text="<p>主要经营情况</p><p>自产铜精矿的毛利增长。</p>")

    docs = []
    with httpx.Client(transport=httpx.MockTransport(respond)) as client, pytest.raises(httpx.HTTPStatusError):
        docs.extend(disclosures(client, {"as_of":"2026-11-27"}, "600362.SH",
                                clock=lambda: instant("2026-11-27"), body=True))
    assert [doc["kind"] for doc in docs] == ["directory", "report"]


def test_catalog_preserves_after_hours_publication_time():
    from roll.v3.public_disclosure import disclosures
    published = instant("2026-03-27T19:30:00+08:00")
    def respond(req):
        if req.url.path.endswith("szse_stock.json"):
            return httpx.Response(200, json={"stockList": [{"code":"600362", "orgId":"org"}]})
        return httpx.Response(200, json=dict(hasMore=False, announcements=[
            dict(secCode="600362", announcementId="123", announcementTitle="2025年年度报告",
                 announcementTime=int(published.timestamp()*1000), adjunctUrl="123.pdf")]))
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        item, = disclosures(client, {"as_of": str(published.date())}, "600362.SH", clock=lambda: published, body=False)
    assert instant(item["available_at"]) == published


def test_table_of_contents_cannot_become_evidence_and_chapter_four_keeps_its_text():
    from roll.v3.public_disclosure import report_sections
    index = "<p>目 录</p><p>第四节 管理层讨论与分析………………23</p><p>第五节 公司治理………………66</p>"
    assert report_sections(index, "report") == []
    content = index + "<h3>第四节 管理层讨论与分析</h3><p>公司自有矿山的产量增加。</p><h3>第五节 公司治理</h3><p>董事任职情况。</p>"
    assert [s["markdown"] for s in report_sections(content, "report")] == ["公司自有矿山的产量增加。"]


def test_mirror_cannot_identify_two_catalog_ids_with_same_title_and_date():
    from roll.v3.public_disclosure import disclosures
    def respond(req):
        if req.url.path.endswith("szse_stock.json"):
            return httpx.Response(200, json={"stockList": [{"code":"600362", "orgId":"org"}]})
        if req.url.path.endswith("/query"):
            return httpx.Response(200, json=dict(hasMore=False, announcements=[
                dict(secCode="600362", announcementId=i, announcementTitle="2025年年度报告",
                     announcementTime=int(instant("2026-03-27").timestamp()*1000), adjunctUrl=f"{i}.pdf")
                for i in ["111", "222"]]))
        if req.url.path.endswith(".phtml"):
            return httpx.Response(200, text='2026-03-27 <a href="/corp/view/vCB_AllBulletinDetail.php?stockid=600362&id=3">2025年年度报告</a>')
        return httpx.Response(200, text="<p>主要经营情况</p><p>不能确定这个摘录对应哪个公告。</p>")
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        docs = list(disclosures(client, {"as_of":"2026-11-27"}, "600362.SH",
                                clock=lambda: instant("2026-11-27"), body=True))
    assert [d["kind"] for d in docs] == ["directory", "directory"]

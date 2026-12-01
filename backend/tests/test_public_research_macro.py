import httpx
import pytest

from roll.v3.cli import run
from roll.v3.research_scenarios import OfflineExecutor


@pytest.fixture(autouse=True)
def enable_public_provider(monkeypatch):
    monkeypatch.delenv("ROLL_ENV", raising=False)


def research(path, handler, now, *options):
    return run(["research", "run", "market", "CN", "--scenario", "market_mid", *options],
               data_dir=path, transport=httpx.MockTransport(handler),
               clock=now if callable(now) else lambda: now, scenario_executor=OfflineExecutor())


def test_official_credit_and_manufacturing_orders_are_separate(tmp_path):
    def upstream(request):
        path = request.url.path
        if path.endswith("/116225/index.html"):
            body = '<a href="oct/index.html">2025年10月金融统计数据报告</a>'
        elif path.endswith("/oct/index.html"):
            body = """文章来源：<span id="shijian">2025-11-13 17:00:19</span>
            前十个月社会融资规模增量累计为30.9万亿元。
            2025年10月末社会融资规模存量为437.72万亿元，同比增长8.5%。
            狭义货币(M1)余额112万亿元，同比增长6.2%。"""
        elif path == "/sj/zxfb/index.html":
            body = '<a href="./202510/t20251031_1961740.html">2025年10月中国采购经理指数运行情况</a>'
        elif path.endswith("1961740.html"):
            body = """<meta name="PubDate" content="2025/10/31 09:30">一、中国制造业采购经理指数运行情况
            10月份，制造业采购经理指数（PMI）为49.0%。
            新订单指数为48.8%，比上月下降0.9个百分点。
            二、中国非制造业采购经理指数运行情况 新订单指数为47.2%。
            三、中国综合PMI产出指数运行情况"""
        else:
            return httpx.Response(404)
        return httpx.Response(200, text=body)

    result = research(tmp_path, upstream, "2025-11-14T15:05:00+08:00")
    rows = {row["series"]: row for row in result["public_input"]["observations"]}
    assert rows["macro:tsf_yoy"]["value"] == 8.5
    assert rows["macro:pmi_new_orders"]["value"] == 48.8
    assert rows["macro:m1_yoy"]["value"] == 6.2
    assert {row["period_date"] for row in rows.values()} == {"2025-10-31"}
    assert rows["macro:tsf_yoy"]["disclosed_at"] == "2025-11-13T17:00:19+08:00"


def test_prices_require_matched_visible_national_year_over_year_releases(tmp_path):
    urls = {
        "cpi.html": ("居民消费价格同比上涨", "全国居民消费价格同比上涨0.2%。其中，城市上涨0.4%。"),
        "ppi.html": ("工业生产者出厂价格同比下降", "全国工业生产者出厂价格同比下降2.1%，环比上涨0.1%。"),
    }
    ppi_published = [False]
    next_cpi = [False]

    def prices(request):
        path = request.url.path
        if path == "/sj/zxfb/index.html":
            links = "".join(f'<a href="{url}">2025年10月份{title}</a>' for url, (title, _) in urls.items()
                            if url == "cpi.html" or ppi_published[0])
            if next_cpi[0]:
                links += '<a href="nov.html">2025年11月份居民消费价格同比上涨</a>'
            return httpx.Response(200, text=links)
        if path.endswith("/nov.html"):
            return httpx.Response(200, text="全国居民消费价格同比上涨0.5%。")
        name = path.rsplit("/", 1)[-1]
        if name in urls:
            # PPI has no publication timestamp. Receipt is the first evidenced availability.
            meta = '<meta name="PubDate" content="2025-11-09">' if name == "cpi.html" else ""
            return httpx.Response(200, text=meta + urls[name][1])
        return httpx.Response(404)

    early = research(tmp_path, prices, "2025-11-09T15:04:00+08:00")
    assert not early["public_input"]["observations"]
    assert any(g["series"] == "macro:cpi_yoy" and g["reason"] == "not_yet_published" for g in early["gaps"])
    one = research(tmp_path, prices, "2025-11-09T15:05:00+08:00")
    row, = one["public_input"]["observations"]
    assert (row["value"], row["disclosed_at"]) == (0.2, "2025-11-09")
    assert row["received_at"].startswith("2025-11-09T07:04"), "相同月报须保留初次取得时刻"
    assert one["precomputed_metrics"]["cpi_minus_ppi"] is None
    ppi_published[0] = True
    both = research(tmp_path, prices, "2025-11-12T16:00:00+08:00")
    assert round(both["precomputed_metrics"]["cpi_minus_ppi"]["percentage_points"], 2) == 2.3
    ppi = next(r for r in both["public_input"]["observations"] if r["series"] == "macro:ppi_yoy")
    assert ppi["disclosed_at"] is None and ppi["available_at"] == ppi["received_at"]
    strict = research(tmp_path, prices, "2025-11-12T16:01:00+08:00", "--purpose", "STRICT_HISTORICAL_AS_OF")
    assert {r["series"] for r in strict["public_input"]["observations"]} == {"macro:cpi_yoy"}
    earlier = research(tmp_path, prices, "2025-11-12T16:01:00+08:00", "--as-of", "2025-11-11T18:00:00+08:00")
    assert earlier["precomputed_metrics"]["cpi_minus_ppi"] is None
    next_cpi[0] = True
    unmatched = research(tmp_path, prices, "2025-12-10T16:00:00+08:00")
    assert unmatched["precomputed_metrics"]["cpi_minus_ppi"] is None
    assert unmatched["precomputed_metrics"]["series"]["macro:cpi_yoy"]["current"] == 0.5
    assert unmatched["precomputed_metrics"]["series"]["macro:ppi_yoy"]["current"] == -2.1


def test_m1_restated_month_enters_only_after_dated_official_backcast(tmp_path):
    amended = [False]

    def money(request):
        path = request.url.path
        if path.endswith("/116225/index.html"):
            body = ('<a href="jan.html">2025年1月金融统计数据报告</a>'
                    '<a href="dec.html">2024年金融统计数据报告</a>')
        elif path.endswith("/dec.html"):
            body = '<meta name="PubDate" content="2025-01-14">狭义货币(M1)余额67.1万亿元，同比下降1.4%。'
        elif path.endswith("/jan.html"):
            body = '<meta name="PubDate" content="2025-02-14">狭义货币(M1)余额112.45万亿元，同比增长0.4%。'
            if amended[0]:
                body = body.replace("2025-02-14", "2025-02-17")
                body += """按可比口径回溯后，2024年各月末M1可比余额和增速分别为：
                <table><tr><td></td><td>2024年11月</td><td>2024年12月</td></tr>
                <tr><td>余额（亿元）</td><td>1076379</td><td>1113069</td></tr>
                <tr><td>同比增速</td><td>-0.7%</td><td>1.2%</td></tr></table>"""
        else:
            return httpx.Response(404)
        return httpx.Response(200, text=body)

    old = research(tmp_path, money, "2025-02-14T18:00:00+08:00")
    metric = old["precomputed_metrics"]["series"]["macro:m1_yoy"]
    assert metric["break_reason"] == "incomparable_basis" and metric["previous"] is None
    amended[0] = True
    new = research(tmp_path, money, "2025-02-17T18:00:00+08:00")
    metric = new["precomputed_metrics"]["series"]["macro:m1_yoy"]
    assert metric["break_reason"] is None and metric["previous"] == 1.2
    december = next(r for r in new["public_input"]["observations"] if r["period_date"] == "2024-12-31")
    november = next(r for r in new["public_input"]["observations"] if r["period_date"] == "2024-11-30")
    assert november["value"] == -0.7 and november["basis_version"] == december["basis_version"]
    assert december["disclosed_at"] == "2025-02-17"
    assert "2024-11" in december["locator"] and "2024-12" in december["locator"]
    historical = research(tmp_path, money, "2025-02-18T18:00:00+08:00", "--as-of", "2025-02-15T12:00:00+08:00")
    assert historical["precomputed_metrics"]["series"]["macro:m1_yoy"]["break_reason"] == "incomparable_basis"


def test_late_receipt_for_reconstruction_records_scenario_window_and_assumption(tmp_path):
    now = ["2025-11-25T16:00:00+08:00"]

    def upstream(request):
        if request.url.path.endswith("/116225/index.html"):
            return httpx.Response(200, text='<a href="report.html">2025年10月金融统计数据报告</a>')
        if request.url.path.endswith("/report.html"):
            now[0] = "2025-11-25T16:01:00+08:00"
            return httpx.Response(200, text='<meta name="PubDate" content="2025-11-13">'
                                  '10月末社会融资规模存量为437.7万亿元，同比增长8.5%。')
        return httpx.Response(404)

    options = ("--purpose", "RECONSTRUCTED_RESEARCH", "--as-of", "2025-11-14T16:00:00+08:00")
    strict = research(tmp_path, upstream, "2025-11-25T16:00:00+08:00",
                      "--purpose", "STRICT_HISTORICAL_AS_OF", "--as-of", "2025-11-14T16:00:00+08:00")
    assert not strict["public_input"]["observations"]
    now[0] = "2025-11-25T16:00:00+08:00"
    rebuilt = research(tmp_path, upstream, lambda: now[0], *options)
    row, = rebuilt["public_input"]["observations"]
    assert row["approved_window"] == ["2022-10-21", "2025-11-14"]
    assert row["availability_assumption"] and row["received_at"].startswith("2025-11-25T08:01:")


def test_public_revision_old_result_and_next_credit_sync(tmp_path):
    from fastapi.testclient import TestClient
    from roll.v3.web import create_app
    from test_pipeline_upstream import TrackingExecutor, stock_row

    engine = TrackingExecutor()
    stock = "600362.SH"
    now = ["2026-01-18T17:00:00+08:00"]
    reports = {f"2025-{i:02}": [float(i), "2026-01-15"] for i in range(1, 13)}
    offline = [False]

    def releases(request):
        assert not offline[0], "回放发起了网络请求"
        path = request.url.path
        if path.endswith("/116225/index.html"):
            body = "".join(f'<a href="{month}.html">{month[:4]}年{int(month[5:])}月金融统计数据报告</a>'
                           for month in sorted(reports, reverse=True))
        elif (month := path.split("/")[-1][:-5]) in reports:
            value, disclosed = reports[month]
            body = (f'<meta name="PubDate" content="{disclosed}">'
                    f'{int(month[5:])}月末社会融资规模存量为450万亿元，同比增长{value}%。')
        else:
            return httpx.Response(404)
        return httpx.Response(200, text=body)

    # Seed a previously delivered stock hypothesis via the same CLI research interface.
    run(["research", "run", "stock", stock], data_dir=tmp_path, clock=lambda: now[0],
        research_provider=lambda _: {"observations": [stock_row(stock)]}, scenario_executor=engine)
    app = create_app(tmp_path, transport=httpx.MockTransport(releases), clock=lambda: now[0], scenario_executor=engine)
    with TestClient(app) as client:
        receipt = client.post("/api/research/run", json={"target_type": "market", "target_id": "CN"}).json()
        attempt = app.state.research_service.wait(receipt["layers"]["market_mid"]["attempt_id"], timeout=10)
        original = client.get("/api/research/results", params={"result_id": attempt["result_id"]}).json()
    assert original["status"] == "delivered"
    assert any("传导待核验" in f["statement"] for f in original["payload"]["findings"])
    reports["2025-11"] = [14.0, "2026-01-19"]
    now[0] = "2026-01-19T17:00:00+08:00"
    revised = research(tmp_path, releases, now[0], "--refresh-range", "2025-11-01", "2025-12-31")
    assert revised["precomputed_metrics"]["series"]["macro:tsf_yoy"]["comparable_months"] == 12
    assert revised["precomputed_metrics"]["series"]["macro:tsf_yoy"]["previous"] == 14
    assert "2025-11-30" in str(revised["payload"]["diff_from_previous"]["changed_points"])
    repeat = research(tmp_path, releases, now[0])
    assert repeat["result_id"] == revised["result_id"]
    assert repeat["public_input"]["snapshot"]["max_seq"] == revised["public_input"]["snapshot"]["max_seq"]

    engine.scenarios.clear()
    now[0] = "2026-02-17T17:00:00+08:00"
    reports["2026-01"] = [15.0, "2026-02-16"]
    app = create_app(tmp_path, transport=httpx.MockTransport(releases), clock=lambda: now[0], scenario_executor=engine)
    with TestClient(app) as client:
        request_id = client.post("/api/research/sync", json={}).json()["request_id"]
    offline[0] = True
    with TestClient(app) as client:
        sync = client.get("/api/research/results", params={"request_id": request_id}).json()
        assert sync["stock_status"][stock]["stale_by_upstream"]
        assert engine.scenarios == ["market_mid"]
        replay = client.get("/api/research/results", params={"result_id": original["result_id"]}).json()
        assert replay["precomputed_metrics"]["series"]["macro:tsf_yoy"]["previous"] == 11
        november = next(r for r in replay["public_input"]["observations"] if r["period_date"] == "2025-11-30")
        assert november["locator"].endswith("2025-11.html") and len(november["content_hash"]) == 64


def test_separate_credit_report_survives_malformed_money_and_demand(tmp_path):
    def releases(request):
        path = request.url.path
        if path.endswith("/116225/index.html"):
            body = ('<a tagname="/diaochatongjisi/116219/116225/11871-2.html">下一页</a>'
                    '<a href="nov.html">2024年11月金融统计数据报告</a>')
        elif path.endswith("11871-2.html"):
            body = '<a href="stock.html">2024年11月社会融资规模存量统计数据报告</a>'
        elif path.endswith("/nov.html"):
            body = "广义货币(M2)余额为311万亿元，同比增长7.1%。"
        elif path.endswith("/stock.html"):
            body = "11月末社会融资规模存量为405万亿元，同比增长7.8%。"
        else:
            return httpx.Response(429)
        return httpx.Response(200, text=body)

    result = research(tmp_path, releases, "2024-12-15T09:00:00+08:00")
    row, = result["public_input"]["observations"]
    assert (row["series"], row["value"]) == ("macro:tsf_yoy", 7.8)
    failures = {g["series"] for g in result["gaps"] if g["reason"] == "fetch_failed"}
    assert "macro:m1_yoy" in failures and "macro:pmi_new_orders" in failures
    assert "macro:tsf_yoy" not in failures


def test_manufacturing_table_revises_prior_month_with_latest_month_fixed(tmp_path):
    previous = ["48.5"]

    def releases(request):
        if request.url.path == "/sj/zxfb/index.html":
            body = ('<a href="orders.html">2025年3月中国采购经理指数运行情况</a>'
                    '<a href="feb.html">2025年2月中国采购经理指数运行情况</a>')
        elif request.url.path.endswith("feb.html"):
            body = '<meta name="PubDate" content="2025/02/28 09:30">一、中国制造业采购经理指数运行情况 新订单指数为47.0%。'
        elif request.url.path.endswith("orders.html"):
            body = f"""<meta name="PubDate" content="2025/03/31 09:30">
            一、中国制造业采购经理指数运行情况 新订单指数为51.8%。
            <table><tr><td></td><td>PMI</td><td></td></tr>
            <tr><td>生产</td><td>新订单</td><td>原材料库存</td><td>从业人员</td><td>供应商配送时间</td></tr>
            <tr><td>2025年2月</td><td>50.2</td><td>51.1</td><td>{previous[0]}</td><td>48.1</td><td>48.2</td><td>50.3</td></tr></table>
            二、中国非制造业采购经理指数运行情况
            <table><tr><td>商务活动</td><td>新订单</td></tr>
            <tr><td>2025年2月</td><td>50.2</td><td>45.1</td></tr></table>"""
        else:
            return httpx.Response(404)
        return httpx.Response(200, text=body)

    first = research(tmp_path, releases, "2025-04-01T16:00:00+08:00")
    metric = first["precomputed_metrics"]["series"]["macro:pmi_new_orders"]
    assert (metric["previous"], metric["current"]) == (48.5, 51.8)
    repeated = research(tmp_path, releases, "2025-04-01T17:00:00+08:00")
    assert repeated["public_input"]["snapshot"]["max_seq"] == first["public_input"]["snapshot"]["max_seq"]
    previous[0] = "49.3"
    now = research(tmp_path, releases, "2025-04-02T16:00:00+08:00")
    replay = run(["research", "replay", first["result_id"]], data_dir=tmp_path)
    assert replay["precomputed_metrics"]["series"]["macro:pmi_new_orders"]["previous"] == 48.5
    assert now["precomputed_metrics"]["series"]["macro:pmi_new_orders"]["previous"] == 49.3
    previous[0] = "48.5"
    corrected = research(tmp_path, releases, "2025-04-03T16:00:00+08:00")
    assert corrected["precomputed_metrics"]["series"]["macro:pmi_new_orders"]["previous"] == 48.5
    revised = run(["research", "replay", now["result_id"]], data_dir=tmp_path)
    assert revised["precomputed_metrics"]["series"]["macro:pmi_new_orders"]["previous"] == 49.3


@pytest.mark.parametrize("failure", ["timeout", "challenge"])
def test_denied_bank_archive_stops_and_keeps_nbs_data(tmp_path, failure):
    bank_docs = []

    def upstream(request):
        path = request.url.path
        if path.endswith("/116225/index.html"):
            body = ('<a href="one.html">2025年2月金融统计数据报告</a>'
                    '<a href="two.html">2025年1月金融统计数据报告</a>')
        elif request.url.host == "www.pbc.gov.cn":
            bank_docs.append(path)
            if failure == "timeout":
                raise httpx.ReadTimeout("credential-shaped-fixture", request=request)
            body = "<title>安全验证</title><p>请完成验证码</p>"
        elif path == "/sj/zxfb/index.html":
            body = '<a href="ppi.html">2025年2月份工业生产者出厂价格同比下降</a>'
        elif path.endswith("/ppi.html"):
            body = "全国工业生产者出厂价格和购进价格同比均下降2.3%，环比均下降0.1%。"
        else:
            return httpx.Response(404)
        return httpx.Response(200, text=body)

    result = research(tmp_path, upstream, "2025-03-20T17:00:00+08:00")
    assert len(bank_docs) == 1
    assert result["precomputed_metrics"]["series"]["macro:ppi_yoy"]["current"] == -2.3
    assert "credential-shaped-fixture" not in str(result)


def test_nbs_archive_reaches_36_months_through_pages_without_macro_releases(tmp_path):
    from datetime import date

    def upstream(request):
        if request.url.host != "www.stats.gov.cn":
            return httpx.Response(404)
        name = request.url.path.split("/")[-1]
        if name.startswith("index"):
            page = int(name[6:-5]) if "_" in name else 0
            year, month = divmod(2026 * 12 + 9 - page // 2, 12)
            day = date(year, month + 1, 15).strftime("%Y%m%d")
            title = "流通领域生产资料价格变动" if page % 2 == 0 else f"{year}年{month+1}月中国采购经理指数运行情况"
            body = f'<a href="./{day[:6]}/t{day}_{page}.html">{title}</a>'
        else:
            body = "一、中国制造业采购经理指数运行情况 新订单指数为51.2%。"
        return httpx.Response(200, text=body)

    result = research(tmp_path, upstream, "2026-11-14T16:00:00+08:00")
    metric = result["precomputed_metrics"]["series"]["macro:pmi_new_orders"]
    assert metric["comparable_months"] == 36
    assert metric["period_date"] == "2026-10-31"


def test_missing_price_release_uses_only_the_official_schedule(tmp_path):
    def releases(request):
        path = request.url.path
        if path == "/sj/zxfb/index.html":
            body = '<a href="./202610/t20261015_1960000.html">2026年9月份居民消费价格同比上涨</a>'
        elif path.endswith("1960000.html"):
            body = '<meta name="PubDate" content="2026/10/15 09:30">全国居民消费价格同比上涨0.4%。'
        elif path == "/sj/fbrc/bnxxfb/":
            body = ('2026年国家统计局主要统计信息发布日程表<table><tr><td>5</td><td>居民消费价格指数月度报告</td>'
                    + '<td>9/一</td>' * 12 + '</tr><tr>' + '<td>9:30</td>' * 12 + '</tr></table>')
        else:
            return httpx.Response(404)
        return httpx.Response(200, text=body)

    result = research(tmp_path, releases, "2026-11-08T16:00:00+08:00")
    cpi = next(g for g in result["gaps"] if g["series"] == "macro:cpi_yoy")
    assert cpi["reason"] == "not_yet_published" and cpi["latest_period"] == "2026-09-30"
    assert "2026-11-09T09:30" in cpi["expected_release_window"]
    assert "/sj/fbrc/bnxxfb/" in cpi["expected_release_window"]


def test_reconstruction_explicit_window_limits_statistical_months(tmp_path):
    def report(req):
        if req.url.path.endswith("/116225/index.html"):
            return httpx.Response(200, text=''.join(f'<a href="{m}.html">2025年{m}月金融统计数据报告</a>'
                                                     for m in (9, 10, 11)))
        if req.url.host == "www.pbc.gov.cn":
            return httpx.Response(200, text='<meta name="PubDate" content="2025-12-13">'
                                  '社会融资规模存量为400万亿元，同比增长8%。')
        return httpx.Response(404)
    result = research(tmp_path, report, "2026-03-02T15:30:00+08:00", "--purpose", "RECONSTRUCTED_RESEARCH",
                      "--as-of", "2026-01-01T17:00:00+08:00", "--refresh-range", "2025-10-01", "2025-10-31")
    rows = result["public_input"]["observations"]
    assert [(r["period_date"], r["approved_window"]) for r in rows] == [
        ("2025-10-31", ["2025-10-01", "2025-10-31"])]


def test_recovered_older_month_is_acquired_outside_latest_three_revisions(tmp_path):
    repaired = [False]
    def archive(req):
        if req.url.path.endswith("/116225/index.html"):
            return httpx.Response(200, text="".join(
                f'<a href="{m}.html">2025年{m}月社会融资规模存量统计数据报告</a>' for m in range(9, 0, -1)))
        if req.url.host == "www.pbc.gov.cn":
            if req.url.path.endswith("/2.html") and not repaired[0]:
                return httpx.Response(404)
            return httpx.Response(200, text="社会融资规模存量为400万亿元，同比增长8%。")
        return httpx.Response(404)
    first = research(tmp_path, archive, "2025-11-01T17:00:00+08:00")
    assert len(first["public_input"]["observations"]) == 8
    repaired[0] = True
    second = research(tmp_path, archive, "2025-11-02T17:00:00+08:00")
    assert "2025-02-28" in {r["period_date"] for r in second["public_input"]["observations"]}


def test_page_timeout_leaves_prior_articles_committed_and_resumes_older_months(tmp_path):
    from roll.v3.market import available_dates

    now = "2025-11-20T18:00:00+08:00"
    timed_out = True
    articles = []

    def upstream(req):
        if req.url.host != "www.stats.gov.cn":
            return httpx.Response(404)
        page = req.url.path.split("/")[-1]
        if page == "index.html":
            months = [10, 9, 8, 7, 5]
        elif page == "index_1.html":
            stored = available_dates(tmp_path, series="macro:cpi_yoy", symbol="CN", start="2025-01-01",
                                     end="2025-11-20", as_of=now, use_mode="LIVE_RUN")
            assert {"2025-05-31", "2025-07-31", "2025-10-31"} <= stored
            if timed_out:
                raise httpx.ReadTimeout("offline", request=req)
            months = [6, 4]
        elif page.startswith("cpi"):
            articles.append(page)
            return httpx.Response(200, text="全国居民消费价格同比上涨0.5%。")
        else:
            return httpx.Response(404)
        return httpx.Response(200, text="".join(
            f'<a href="cpi{m}.html">2025年{m}月居民消费价格同比上涨</a>' for m in months))

    research(tmp_path, upstream, now)
    timed_out = False
    articles.clear()
    result = research(tmp_path, upstream, now)
    assert set(articles) == {f"cpi{m}.html" for m in [10, 9, 8, 6, 4]}
    assert len(result["public_input"]["observations"]) == 7


def test_nbs_bounded_directory_walk_resumes_after_pages_move(tmp_path):
    pages = []
    moved = False

    def archive(req):
        if req.url.host != "www.stats.gov.cn":
            return httpx.Response(404)
        name = req.url.path.rsplit("/", 1)[-1]
        if name.startswith("index"):
            page = int(name[6:-5]) if "_" in name else 0
            pages.append(page)
            if page == 0 and moved:
                html = '<a href="new.html">2025年10月居民消费价格同比上涨</a>'
            elif page == (103 if moved else 102):
                html = '<a href="old.html">2025年4月居民消费价格同比上涨</a>'
            elif page < 104:
                html = f'<a href="./202505/t20250501_{page}.html">其他发布</a>'
            else:
                return httpx.Response(404)
        elif name in ("old.html", "new.html"):
            html = "全国居民消费价格同比上涨0.5%。"
        else:
            return httpx.Response(404)
        return httpx.Response(200, text=html)

    now = "2025-11-20T18:00:00+08:00"
    research(tmp_path, archive, now)
    assert max(pages) < 102
    moved = True
    pages.clear()
    second = research(tmp_path, archive, now)
    assert {r["period_date"] for r in second["public_input"]["observations"]} == {"2025-04-30", "2025-10-31"}


def test_one_directory_page_per_run_recovers_after_saved_next_link_disappears(tmp_path, monkeypatch):
    monkeypatch.setattr("roll.v3.public_macro.NBS_PAGES_PER_SYNC", 1)
    moved = False
    pages = []
    def archive(req):
        if req.url.host != "www.stats.gov.cn":
            return httpx.Response(404)
        name = req.url.path.rsplit("/", 1)[-1]
        if name == "index.html":
            next_page = "new.html" if moved else "old.html"
            html = (f'<a href="{next_page}">下一页</a>'
                    '<a href="./202505/t20250501_0.html">其他发布</a>')
        elif name == "new.html":
            html = '<a href="apr.html">2025年4月居民消费价格同比上涨</a>'
        elif name == "apr.html":
            return httpx.Response(200, text="全国居民消费价格同比上涨0.5%。")
        else:
            return httpx.Response(404)
        pages.append(name)
        return httpx.Response(200, text=html)

    now = "2025-11-20T18:00:00+08:00"
    research(tmp_path, archive, now)
    moved = True
    for _ in range(3):
        result = research(tmp_path, archive, now)
    assert pages == ["index.html", "index.html", "new.html"]
    assert {r["period_date"] for r in result["public_input"]["observations"]} == {"2025-04-30"}


def test_cpi_receipt_distinguishes_saved_article_from_visible_period(tmp_path):
    from roll.v3.public_macro import CPI, collect_macro

    def upstream(request):
        path = request.url.path
        if path.endswith("/index.html"):
            return httpx.Response(200, text='<a href="oct.html">2025年10月份居民消费价格同比上涨</a>')
        if path.endswith("/oct.html"):
            return httpx.Response(200, text='<meta name="PubDate" content="2025-11-09">全国居民消费价格同比上涨0.2%。')
        return httpx.Response(404)

    for minute, status, pending in [(4, "not_yet_published", ["2025-10-31"]), (5, "obtained", [])]:
        cutoff = f"2025-11-09T15:{minute:02}:00+08:00"
        with httpx.Client(transport=httpx.MockTransport(upstream)) as client:
            batch = collect_macro(dict(as_of=cutoff, scope=[dict(series=CPI, start="2025-10-01", end="2025-10-31")]),
                                  client=client, clock=lambda: cutoff, data_dir=tmp_path)
        receipt, = batch["source_receipts"]
        assert receipt["committed_periods"] == ["2025-10-31"]
        assert receipt["status"] == status and receipt["pending_periods"] == pending
        assert receipt["covered_periods"] == ([] if pending else ["2025-10-31"])

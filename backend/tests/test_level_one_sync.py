"""Level-one acquisition and watchlist comparisons through their public entry points."""
import httpx
import pytest

from roll.market.calendar import lookback_sessions
from roll.v3.industry_sources import CLASSIFICATION, SW2021_START
from roll.v3.market import append_observations
from roll.v3.overview import build_market_watchlist
from roll.v3.public_research import PublicResearchProvider
from roll.v3.storage import instant
from roll.v3.watchlist import add_watchlist

AS_OF = "2021-12-14T17:00:00+08:00"


def test_global_provider_retries_interior_holes_and_preserves_other_industries(tmp_path, monkeypatch):
    monkeypatch.delenv("INVESTODAY_API_KEY", raising=False)
    codes = [str(801000 + i) for i in range(31)]
    failed = codes[-1]
    repair = False
    trends = []
    cross_sections = []

    def publisher(req):
        code = req.url.params.get("swindexcode")
        path = req.url.path
        if path.endswith("/current/"):
            assert req.url.params["indextype"] == "一级行业"
            data = dict(count=31, results=[dict(swindexcode=c, swindexname=c) for c in codes])
        elif path.endswith("/trend/"):
            trends.append(code)
            days = [SW2021_START, "2021-12-14"] if repair or code != failed else ["2021-12-14"]
            data = [dict(swindexcode=code, bargaindate=d, openindex=10, maxindex=12, minindex=9,
                         closeindex=11, bargainamount=50, bargainsum=72) for d in days]
        elif path.endswith("/history/"):
            day = req.url.params["end_date"]
            cross_sections.append(day)
            data = dict(count=len(codes), results=[dict(swindexcode=c, bargaindate=day, openindex=10, maxindex=12,
                        minindex=9, closeindex=11, bargainamount=50, bargainsum=72) for c in codes])
        elif path.endswith("/index_analysis_report/"):
            return httpx.Response(503)
        else:
            assert path.endswith("/component_stocks/")
            data = dict(count=1, results=[dict(stockcode="600" + code[-3:], stockname=code, beginningdate="2020-01-01")])
        return httpx.Response(200, json=dict(code=200, data=data))

    provider = PublicResearchProvider(tmp_path, lambda: instant(AS_OF), httpx.MockTransport(publisher))
    request = dict(dependencies=[], native_series=["industry_index"], target_type="market", as_of=AS_OF)
    def sync():
        batch = provider(request)
        return append_observations(tmp_path, batch["native_observations"])["appended"], batch

    added, first = sync()
    assert added == 31 * 4 - 1
    receipt, = [r for r in first["source_receipts"] if r.get("symbol") == failed+".SI" and r["series"] == "daily_bar"]
    assert receipt["remaining_periods"] == [SW2021_START]
    assert all(row["payload"]["effective_start"] == SW2021_START for row in first["native_observations"]
               if row["series"] == "industry_membership")
    repair = True
    trends.clear()
    assert sync()[0] == 1 and trends == [failed]
    trends.clear()
    assert sync()[0] == 0 and trends == []
    request["as_of"] = "2021-12-15T17:00:00+08:00"
    provider.clock = lambda: instant(request["as_of"])
    assert sync()[0] == 62  # 31 new bars and 31 extended membership evidence intervals.
    assert cross_sections == ["2021-12-15"] and trends == []


def test_watchlist_uses_effective_peer_and_exact_sessions(tmp_path):
    end = "2026-11-26"
    days = lookback_sessions(end, 21)
    cutoff = end + "T18:00:00+08:00"
    rows = []

    def put(series, symbol, day, payload):
        rows.append(dict(series=series, symbol=symbol, trade_date=day, received_at=cutoff, source="shenwan",
                         source_ref="publisher", payload=payload))

    for stock, index, gain in [("600362.SH", "801050.SI", 2), ("601398.SH", "801780.SI", 3)]:
        add_watchlist(tmp_path, stock)
        put("industry_index", index, SW2021_START, dict(level=1, name=index, classification=CLASSIFICATION,
            classification_ref="publisher", effective_start=SW2021_START))
        put("industry_membership", stock, days[-2], dict(index_symbol=index, classification=CLASSIFICATION,
            effective_start=days[-2], effective_end=end))
        for i, day in enumerate(days):
            put("daily_bar", stock, day, dict(close=100+i))
            put("daily_bar", index, day, dict(close=100+gain*i))
    append_observations(tmp_path, rows)

    def watch(day):
        return {r["symbol"]: r for r in build_market_watchlist(tmp_path, trade_date=day, as_of=cutoff)["rows"]}

    selected = watch(end)
    assert selected["600362.SH"]["metrics"]["rel_industry_20d"] == pytest.approx(-0.2)
    assert selected["601398.SH"]["metrics"]["rel_industry_20d"] == pytest.approx(-0.4)
    assert watch(days[-3])["600362.SH"]["industry"]["gap"] == "缺少有效一级行业归属"
    append_observations(tmp_path, [{**rows[-1], "trade_date": days[5], "withdrawn": True}])
    assert watch(end)["601398.SH"]["industry"]["gap"] == "缺少同期21个交易日可比行情"


def test_authorized_gap_fill_uses_vendor_index_mapping_and_exact_date(tmp_path, monkeypatch):
    from roll.v3.industry import build_industry_report

    monkeypatch.setenv("INVESTODAY_API_KEY", "test-key")
    codes = [str(801000 + i) for i in range(31)]

    def respond(req):
        path = req.url.path
        if req.url.host == "data-api.investoday.net":
            assert req.headers["apiKey"] == "test-key"
            if path.endswith("/industries"):
                data = [dict(industryCode="110000", indexCode=codes[0], industryLevel=1,
                             industryType="INDUS4_CL")]
            else:
                data = [dict(industryCode="110000", date=SW2021_START, openPrice=9, closePrice=10,
                             highPrice=11, lowPrice=8, volume=12345, tradingAmountCny=67890)]
            return httpx.Response(200, json=dict(code=0, totalCount=len(data), data=data))
        code = req.url.params.get("swindexcode")
        if path.endswith("/current/"):
            data = dict(count=31, results=[dict(swindexcode=c, swindexname=c) for c in codes])
        elif path.endswith("/trend/"):
            data = []
        elif path.endswith("/index_analysis_report/"):
            data = dict(count=1, results=[dict(swindexcode=code, bargaindate=SW2021_START, closeindex=10)])
        else:
            data = dict(count=0, results=[])
        return httpx.Response(200, json=dict(code=200, data=data))

    provider = PublicResearchProvider(tmp_path, lambda: instant(AS_OF), httpx.MockTransport(respond))
    request = dict(dependencies=[], native_series=["industry_index"], target_type="market", as_of=AS_OF)
    batch = provider(request)
    append_observations(tmp_path, batch["native_observations"])
    report = build_industry_report(tmp_path, trade_date=SW2021_START, as_of=AS_OF)
    bar = report["groups"][0]["rows"][0]["bar"]
    assert bar["source"] == "investoday" and bar["amount"] == "67890"
    assert "test-key" not in str(batch)
    repeat = provider(request)
    assert append_observations(tmp_path, repeat["native_observations"])["appended"] == 0

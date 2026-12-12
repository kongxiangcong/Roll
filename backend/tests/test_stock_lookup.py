"""A choice is never an instruction to add a stock or start research."""
from contextlib import closing
import sqlite3

from fastapi.testclient import TestClient
import httpx

from roll.v3.market import append_observations
from roll.v3.public_disclosure import SECURITIES
from roll.v3.stock_lookup import lookup_stocks
from roll.v3.watchlist import add_watchlist, list_watchlist
from roll.v3.web import create_app


def reject(req):
    raise AssertionError(f"unexpected lookup request: {req.url}")


def test_codes_and_bad_input_never_go_online_or_create_a_watchlist(tmp_path):
    def search(term):
        return lookup_stocks(tmp_path, term, transport=httpx.MockTransport(reject))["items"]

    for term in ("600150", " 600150.sh ", "中国船舶", "船舶"):
        assert search(term) == [{"symbol": "600150.SH", "name": "中国船舶"}]
    assert search("510300.SH") == [{"symbol": "510300.SH", "name": "沪深 300 ETF"}]
    for term, expected in [("000001", "000001.SZ"), ("300750.sz", "300750.SZ"),
                           ("688001", "688001.SH"), ("920001", "920001.BJ"), ("510310.SH", "510310.SH")]:
        assert search(term) == [dict(symbol=expected, name=expected, unverified=True)]
    for bad in ("", "ABC", "6001", "123456", "600150.SZ", "中国?token=1", "600150.A", "股" * 50):
        assert not search(bad)
    assert not list(tmp_path.iterdir())


def test_watchlist_alias_and_latest_local_membership_precede_remote_search(tmp_path):
    add_watchlist(tmp_path, "600150.SH", name="船舶观察")
    before = list_watchlist(tmp_path)
    append_observations(tmp_path, [
        dict(series="industry_membership", symbol="600519.SH", source="shenwan", trade_date="2026-01-01",
             received_at="2026-01-02T15:30:00+08:00", payload={"member_name": name})
        for name in ("曾用简称", "贵州茅台")
    ])
    with TestClient(create_app(tmp_path, transport=httpx.MockTransport(reject))) as web:
        def search(term):
            reply = web.get("/api/stock-lookup", params={"q": term})
            assert reply.status_code == 200
            return reply.json()["items"]

        assert search("600150") == [dict(symbol="600150.SH", name="船舶观察")]
        assert search("贵州茅台") == search("600519") == [dict(symbol="600519.SH", name="贵州茅台")]
        assert search("中国船舶") == [dict(symbol="600150.SH", name="中国船舶")]
    assert list_watchlist(tmp_path) == before


def test_explicit_search_fetches_only_free_directory_then_uses_local_cache(tmp_path):
    requests = []

    def directory(req):
        assert str(req.url) == SECURITIES and req.method == "GET"
        assert "apiKey" not in req.headers and not req.content
        assert req.extensions["timeout"]["read"] <= 2
        requests.append(req.url)
        rows = [dict(code=f"600{i:03}", zwjc=f"测试股份{i}", category="A股") for i in range(10)]
        rows += [rows[0], dict(code="300750", zwjc="测试", category="A股"),
                 dict(code="920001", zwjc="纬达光电", category="A股"),
                 dict(code="900010", zwjc="测试B", category="B股"),
                 dict(code="689009", zwjc="测试存托凭证", category="CDR"),
                 dict(code="invalid", zwjc="测试伪造", category="A股")]
        return httpx.Response(200, json={"stockList": rows})

    hits = lookup_stocks(tmp_path, "测试", transport=httpx.MockTransport(directory))["items"]
    assert len(hits) == len({r["symbol"] for r in hits}) == 8
    assert hits[0] == {"symbol": "300750.SZ", "name": "测试"}
    for term in ("纬达光电", "920001"):
        assert lookup_stocks(tmp_path, term, transport=httpx.MockTransport(reject))["items"] == [
            dict(symbol="920001.BJ", name="纬达光电")]
    assert not lookup_stocks(tmp_path, "测试存托凭证", transport=httpx.MockTransport(reject))["items"]
    assert len(requests) == 1
    assert not (tmp_path / "roll-v3.sqlite3").exists()
    with closing(sqlite3.connect(tmp_path / "public-research-cache.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM meter").fetchone()[0] == 0


def test_directory_unavailable_never_invents_a_match_or_submits_a_stock(tmp_path):
    def offline(req):
        raise httpx.ConnectTimeout("unavailable", request=req)

    with TestClient(create_app(tmp_path, transport=httpx.MockTransport(offline))) as web:
        response = web.get("/api/stock-lookup", params={"q": "未匹配公司"})
        assert response.status_code == 200 and response.json() == {"items": []}
        assert all(row["name"] != "未匹配公司" for row in web.get("/api/watchlist").json())

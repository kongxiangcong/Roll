import httpx

from roll.v3.etf_sources import sync_etf_market


def test_exchange_failure_stops_its_window_but_keeps_nav(tmp_path, monkeypatch):
    monkeypatch.setenv("FUYAO_API_KEY", "offline")
    calls = []

    def respond(request):
        calls.append(request.url.host)
        if request.url.host == "query.sse.com.cn":
            return httpx.Response(429)
        return httpx.Response(200, json={"code": 0, "data": {"item": [
            {"nav_date": 1795536000000, "unit_nav": "3.9718"},
            {"nav_date": 1795622400000, "unit_nav": "3.9741"},
        ]}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        report = sync_etf_market(tmp_path, symbols=["510300.SH"], start="2026-11-25",
                                 end="2026-11-26", client=client)
    assert calls == ["query.sse.com.cn", "fuyao.aicubes.cn"]
    assert report["fields"]["etf_nav"]["succeeded"] == 2
    assert all("429" in item["error"] for item in report["failures"])


def test_research_batch_uses_selected_basket_and_native_cached_inputs(tmp_path, monkeypatch):
    from roll.v3.etf_basket_versions import append_comparison_basket, get_fixed_basket
    from roll.v3.market import append_observations
    from roll.v3.public_etf import collect_etf
    from roll.v3.storage import instant

    monkeypatch.setenv("FUYAO_API_KEY", "offline")
    cutoff = "2026-11-27T17:00:00+08:00"
    basket = get_fixed_basket()
    member = next(m for m in basket["members"] if m["symbol"] == "510300.SH")
    append_comparison_basket(tmp_path, {**basket, "version": "only-510300", "members": [member],
                                        "member_count": 1})
    request = {"as_of": cutoff, "purpose": "LIVE_RUN", "missing_sessions": {
        "market:etf_flow": ["2026-11-26"]}}
    calls = []

    def respond(req):
        calls.append(req.url)
        if req.url.host == "fuyao.aicubes.cn":
            return httpx.Response(200, json={"code": 0, "data": {"item": [
                {"nav_date": 1795622400000, "unit_nav": "3.9741"}]}})
        day = req.url.params["STAT_DATE"]
        return httpx.Response(200, json={"result": [
            {"STAT_DATE": day, "SEC_CODE": "510300", "TOT_VOL": "5592468.77"}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        def collect():
            return collect_etf(request, data_dir=tmp_path, clock=lambda: instant(cutoff), client=client)

        batch = collect()
        assert batch["gaps"] == []
        rows = batch["native_observations"]
        assert [(r["series"], r["trade_date"], r["payload"]["value"]) for r in rows] == [
            ("etf_shares", "2026-11-25", "55924687700.00"),
            ("etf_shares", "2026-11-26", "55924687700.00"), ("etf_nav", "2026-11-26", "3.9741")]
        append_observations(tmp_path, rows)
        assert collect()["native_observations"] == []
        calls.clear()
        request["missing_sessions"]["market:etf_flow"].append("2026-11-27")
        request["etf"] = {"trade_date": "2026-11-25", "refresh": True, "basket_version": "only-510300"}
        collect()
        assert [u.params["STAT_DATE"] for u in calls if u.host == "query.sse.com.cn"] == [
            "2026-11-24", "2026-11-25", "2026-11-27"]

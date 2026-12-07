import httpx
import pytest
from roll.v3.storage import instant


def test_history_supplies_only_requested_stock_and_effective_intervals(tmp_path, monkeypatch):
    from roll.v3.public_stock import collect_stock
    monkeypatch.setenv("TUSHARE_TOKEN", "fixture")
    import json

    def respond(req):
        if req.url.host != "api.tushare.pro":
            return httpx.Response(403)
        args = json.loads(req.content)
        assert args["params"]["ts_code"] == "600362.SH"
        old = args["params"]["is_new"] == "N"
        return httpx.Response(200, json={"code": 0, "data": {
            "fields": ["ts_code","name","l2_code","l2_name","in_date","out_date"],
            "items": [["600362.SH","江西铜业","801055.SI" if not old else "801054.SI",
                       "工业金属" if not old else "小金属", "20251010" if not old else "20231201",
                       None if not old else "20251010"]]}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        batch = collect_stock(dict(as_of="2026-11-27", target_id="600362.SH", target_type="stock",
                                   scenario_id="stock_initial", dependencies=[{"series":"industry_membership"}],
                                   missing_sessions={}, scope=[]),
                              client=client, clock=lambda: instant("2026-11-27T16:00:00"), data_dir=tmp_path)
    values = sorted((obs["value"] for obs in batch["observations"]), key=lambda m: m["effective_start"])
    assert [(m["index_symbol"], m["effective_start"], m["effective_end"]) for m in values] == [
        ("801054.SI", "2023-12-01", "2025-10-09"), ("801055.SI", "2025-10-10", "2026-11-27")]
    assert "fixture" not in str(batch)


def test_workbench_freezes_late_report_and_industry_then_replays_original(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from roll.v3.cli import run
    from roll.v3.research_scenarios import OfflineExecutor
    from roll.v3.web import create_app

    monkeypatch.setenv("ROLL_ENV", "production")
    monkeypatch.setenv("FUYAO_API_KEY", "offline")
    monkeypatch.delenv("TUSHARE_TOKEN", raising=False)
    now = ["2026-11-26T16:00:00+08:00"]
    revision = [None]
    downloads = []
    securities = {"600362": ("801055", "工业金属", "自产铜精矿"), "600000": ("801192", "股份制银行", "对公银行")}
    days = ["2026-11-23", "2026-11-24", "2026-11-25", "2026-11-26"]

    def response(req):
        q, path = req.url.params, req.url.path
        if path.endswith("/prices/historical"):
            price = 20 if q["thscode"] == "600000.SH" else 10
            return httpx.Response(200, json={"code": 0, "data": {"item": [
                dict(date_ms=int(instant(day).timestamp()*1000), open_price=price+i, high_price=price+1+i,
                     low_price=price-1+i, close_price=price+i, turnover=3000, volume=50)
                for i, day in enumerate(days) if int(q["start"]) <= instant(day).timestamp()*1000 <= int(q["end"])]}})
        if path.endswith("adjustment-factors"):
            return httpx.Response(200, json={"code": 0, "data": {"item": []}})
        if path.endswith("/current/"):
            data = {"count": 2, "results": [dict(swindexcode=v[0], swindexname=v[1]) for v in securities.values()]}
        elif path.endswith("component_stocks/"):
            code = next(k for k,v in securities.items() if v[0] == q["swindexcode"])
            data = {"count": 1, "results": [dict(stockcode=code, stockname=code, beginningdate="2024-01-02")]}
        elif path.endswith("trend/"):
            data = [dict(swindexcode=q["swindexcode"], bargaindate=day, closeindex=100+i)
                    for i, day in enumerate(days)]
        elif path.endswith("szse_stock.json"):
            return httpx.Response(200, json={"stockList": [dict(code=k, orgId=k) for k in securities]})
        elif path.endswith("/hisAnnouncement/query"):
            from urllib.parse import parse_qs
            code = parse_qs(req.content.decode())["stock"][0].split(",")[0]
            versions = [0] if revision[0] is None else [123, 456] if revision[0] == 456 else [123]
            return httpx.Response(200, json=dict(hasMore=False, announcements=[
                dict(secCode=code, announcementId=f"{code}-{version}",
                     announcementTitle="2026年半年度报告" + ("（修订版）" if version == 456 else ""),
                     announcementTime=int(instant("2026-09-01" if version == 456 else "2026-08-30").timestamp()*1000),
                     adjunctUrl=f"finalpage/{code}-{version}.html") for version in versions]))
        elif req.url.host == "static.cninfo.com.cn":
            downloads.append(path)
            code, release = path.rsplit("/", 1)[-1].removesuffix(".html").split("-")
            if release == "0":
                return httpx.Response(200, content=b"%PDF-1.4")
            now[0] = f"2026-11-26T16:{2 if revision[0] == 123 else 3:02}:00+08:00"
            table = "<table><tr><th>分产品</th><th>营业收入（万元）</th></tr><tr><td>{}</td><td>{}</td></tr></table>"
            amount = int(release) if code == "600362" else 750
            operations = ""
            if code == "600362":
                smelting = "外购精矿加工费下降，冶炼利润受到挤压。" if amount == 123 else "外购精矿加工费未披露，冶炼利润受到挤压。"
                operations = f"<h3>经营情况讨论与分析</h3><p>自产铜精矿受益铜价上升，毛利增长。</p><p>{smelting}</p>"
            return httpx.Response(200, text=table.format(securities[code][2], amount) + operations)
        else:
            return httpx.Response(403)
        return httpx.Response(200, json={"code": 200, "data": data})

    app = create_app(tmp_path, transport=httpx.MockTransport(response), clock=lambda: now[0],
                     scenario_executor=OfflineExecutor())
    def research(client, code):
        submitted = client.post("/api/research/run", json=dict(target_type="stock",target_id=code+".SH")).json()
        layer, = submitted["layers"].values()
        app.state.research_service.wait(layer["attempt_id"])
        view = client.get("/api/research/results", params=dict(target_type="stock",target_id=code+".SH")).json()
        result = next(l["current"] for l in view["layers"].values() if l["current"])
        return run(["research","replay",result["result_id"]], data_dir=tmp_path)

    with TestClient(app) as client:
        from time import monotonic, sleep

        assert client.post("/api/watchlist", json={"symbol": "600362.SH"}).is_success
        assert client.post("/api/watchlist", json={"symbol": "600000.SH"}).is_success
        bank_initial = research(client, "600000")
        assert bank_initial["scenario_id"] == "stock_initial" and not bank_initial["public_input"]["materials"]
        first = research(client, "600362")
        assert first["precomputed_metrics"]["windows"]["1"]["industry"] is not None
        assert not first["public_input"]["materials"]
        for result, code, close in ((bank_initial, "600000.SH", 23), (first, "600362.SH", 13)):
            bars = [r for r in result["public_input"]["observations"] if r["series"] == "daily_bar"]
            assert {bar["symbol"] for bar in bars} == {code}
            assert float(max(bars, key=lambda r:r["period_date"])["value"]["close"]) == close
        revision[0] = 123
        old_downloads = list(downloads)
        receipt = client.post("/api/research/sync", json={}).json()
        deadline = monotonic() + 8
        while receipt["acquisition"]["status"] == "running" and monotonic() < deadline:
            sleep(0.03)
            receipt = client.get("/api/research/results", params={"request_id": receipt["request_id"]}).json()
        assert receipt["acquisition"]["status"] == "done"
        assert receipt["stock_status"]["600362.SH"]["new_disclosure"]
        assert receipt["stock_status"]["600000.SH"]["new_disclosure"]
        assert downloads == old_downloads
        second = research(client, "600362")
        assert second["scenario_id"] == "stock_recheck"
        assert "自产铜精矿 | 123" in second["public_input"]["materials"][0]["content"]
        material, = second["public_input"]["materials"]
        assert [h["status"] for h in second["payload"]["hypotheses"]] == ["supported", "weakened"]
        for topic, phrase in [("mine-margin", "自产铜精矿受益铜价上升"), ("smelting-margin", "冶炼利润受到挤压")]:
            assert any(topic in f.get("hypothesis_ids", []) and phrase in f["statement"]
                       and material["id"] in f["evidence_refs"] for f in second["payload"]["findings"])
        revision[0] = 456
        corrected = research(client, "600362")
        assert "自产铜精矿 | 456" in corrected["public_input"]["materials"][0]["content"] or any(
            "自产铜精矿 | 456" in item["content"] for item in corrected["public_input"]["materials"])
        assert {h["id"]: h["status"] for h in corrected["payload"]["hypotheses"]}["smelting-margin"] == "pending_evidence"
        historic = run(["research", "run", "stock", "600362.SH", "--as-of", "2026-11-26T16:00:00+08:00"],
                       data_dir=tmp_path, scenario_executor=OfflineExecutor(), transport=httpx.MockTransport(response), clock=lambda: now[0])
        assert not historic["public_input"]["materials"]
        other = research(client, "600000")
        assert other["scenario_id"] == "stock_recheck" and other["parent_result_id"] == bank_initial["result_id"]
        bank_report = other["public_input"]["materials"][0]
        assert "对公银行 | 750" in bank_report["content"] and "自产铜精矿" not in bank_report["content"]
        assert "600000" in bank_report["document_id"]
        assert other["precomputed_metrics"]["memberships"][0]["index_symbol"] == "801192.SI"
        for code in securities:
            assert client.get(f"/api/research/{code}.SH/dossiers").json() is None
    replay = run(["research","replay", second["result_id"]], data_dir=tmp_path)
    assert replay == second


def test_history_denial_retains_independent_public_current_membership(tmp_path, monkeypatch):
    from roll.v3.public_stock import collect_stock

    monkeypatch.setenv("TUSHARE_TOKEN", "fixture")
    history_calls = []
    def respond(req):
        if req.url.host == "api.tushare.pro":
            history_calls.append(req)
            return httpx.Response(403)
        if req.url.path.endswith("/current/"):
            rows = [dict(swindexcode="801055",swindexname="工业金属")]
        elif req.url.path.endswith("component_stocks/"):
            rows = [dict(stockcode="600362",stockname="江西铜业",beginningdate="2024-01-02")]
        else:
            return httpx.Response(403)
        return httpx.Response(200, json={"code": 200, "data": {"count": 1, "results": rows}})
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        batch = collect_stock(dict(as_of="2026-11-27", target_id="600362.SH",target_type="stock",
                                   dependencies=[dict(series="industry_membership")], missing_sessions={}),
                              client=client, clock=lambda: instant("2026-11-27"), data_dir=tmp_path)
    assert len(history_calls) == 1
    membership, = batch["observations"]
    assert membership["value"]["effective_start"] == "2024-01-02" and membership["source"] == "申万宏源研究"
    assert any("403" in gap["required_evidence"] for gap in batch["gaps"] if gap["series"] == "industry_membership")


def test_unknown_historical_membership_exposes_exact_gap_and_keeps_covered_windows(tmp_path):
    from roll.v3.research_pipeline import ResearchService
    from test_pipeline_stock import AS_OF, STOCK, market_fixture
    days, rows = market_fixture()
    rows[-2]["value"]["effective_end"] = days[-48]
    result = ResearchService(tmp_path, provider=lambda _: {"observations": rows}).run(
        target_type="stock", target_id=STOCK, as_of=AS_OF)
    metrics = result["precomputed_metrics"]["windows"]
    assert metrics["60"]["industry"] is None and metrics["20"]["industry"] is not None
    assert any(g["series"] == "industry_membership" and days[-47] in g["required_evidence"]
               and days[-42] in g["required_evidence"] for g in result["gaps"])


def test_watch_sync_missing_registry_entry_does_not_hide_other_stocks_notice(tmp_path):
    from roll.v3.public_stock import collect_stock
    def respond(req):
        if req.url.path.endswith("szse_stock.json"):
            return httpx.Response(200, json={"stockList": [{"code":"600362", "orgId":"org"}]})
        return httpx.Response(200, json=dict(hasMore=False, announcements=[
            dict(secCode="600362", announcementId="123", announcementTitle="2025年年度报告",
                 announcementTime=int(instant("2026-03-27").timestamp()*1000), adjunctUrl="123.pdf")]))
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        batch = collect_stock(dict(as_of="2026-11-27", target_id="market", target_type="market", dependencies=[],
                                   watch_symbols=["600000.SH","600362.SH"], native_series=["announcement"]),
                              client=client, clock=lambda: instant("2026-11-27"), data_dir=tmp_path)
    assert [(d["symbol"],d["kind"]) for d in batch["materials"]] == [("600362.SH","directory")]
    assert any("600000.SH" in gap["required_evidence"] for gap in batch["gaps"])


@pytest.mark.parametrize("entry", ["sync", "verify"])
@pytest.mark.parametrize("fault,expected", [
    ("issuer", "中间 CA"), ("expired", "过期"), ("wrong-host", "主机名"),
    ("missing-file", "ROLL_SHENWAN_CA_FILE 文件"), ("invalid-file", "ROLL_SHENWAN_CA_FILE 文件"),
    ("dns", "DNS"), ("timeout", "超时"), ("http", "HTTP 503"), ("default-trust", "obtained"),
    ("configured", "obtained"),
])
def test_shenwan_tls_receipts(tmp_path, monkeypatch, entry, fault, expected):
    import json
    from roll.v3.cli import run
    from roll.v3.public_research import research_service
    from shenwan_tls import CERTS, offline_publisher
    from test_verify_sources import NOW

    certificate = fault if fault in ("expired", "wrong-host") else "valid"
    with offline_publisher(monkeypatch, tmp_path, certificate, fault) as paths:
        monkeypatch.delenv("ROLL_SHENWAN_CA_FILE", raising=False)
        if fault == "default-trust":
            monkeypatch.setenv("SSL_CERT_FILE", str(CERTS / "ca.pem"))
        elif fault == "configured":
            (tmp_path / ".env").write_text(f"ROLL_SHENWAN_CA_FILE={CERTS / 'ca.pem'}\n")
        elif fault != "issuer":
            file = {"invalid-file": __file__, "missing-file": tmp_path / "missing"}.get(fault, CERTS / "ca.pem")
            monkeypatch.setenv("ROLL_SHENWAN_CA_FILE", str(file))
        if entry == "sync":
            report = research_service(tmp_path, clock=lambda: NOW).sync()
            source, = [s for s in report["source_receipts"] if s["series"] == "industry_membership"]
        else:
            report = run(["research", "verify-sources", "--source", "industry"], data_dir=tmp_path, clock=lambda: NOW)
            source = report["sources"]["industry_membership"]
        receipt = json.dumps(source, ensure_ascii=False)
        assert expected in receipt
        if expected == "obtained":
            assert source["status"] == expected and any("/trend/" in path for path in paths)
            if entry == "verify":
                assert all(event["status_code"] == 200 for event in source["http"])
        else:
            assert source["status"] == "fetch_failed"
            assert bool("TUSHARE_TOKEN" in receipt) == (fault == "issuer")
            if fault == "issuer":
                assert all(word in receipt for word in ("可信渠道", "中间 CA", "PEM", "ROLL_SHENWAN_CA_FILE"))
            if fault != "http":
                assert not paths

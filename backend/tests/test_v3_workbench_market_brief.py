"""Market research submitted and read through the packaged workbench."""
from threading import Event

from fastapi.testclient import TestClient

from roll.v3.research_scenarios import OfflineExecutor
from roll.v3.web import create_app
from test_v3_research_pipeline import CUTOFF, index_observation


MARKET = dict(target_type="market", target_id="CN", purpose="LIVE_RUN")


def test_market_run_returns_independent_immediate_and_background_decisions(tmp_path):
    release = Event()
    engine = OfflineExecutor()

    def execute(request):
        assert release.wait(5)
        return engine(request)

    app = create_app(tmp_path, research_provider=lambda _: {"observations": [index_observation()]},
                     scenario_executor=execute, clock=lambda: CUTOFF)
    with TestClient(app) as client:
        try:
            reply = client.post("/api/research/run", json={**MARKET, "question": "  "})
            assert reply.status_code == 200, reply.text
            layers = reply.json()["layers"]
            for scenario in ("market_long", "market_mid"):
                layer = layers[scenario]
                assert layer["scenario_id"] == scenario and layer["thread_kind"] == "canonical"
                assert layer["status"] == "insufficient_evidence" and layer["attempt_id"] is None
                assert layer["result"]["gaps"][0]["required_evidence"]
            short = layers["market_short"]
            assert short["status"] in ("running", "pending")
            assert client.get("/api/research/attempts/" + short["attempt_id"]).json()["status"] in ("running", "pending")
            view = client.get("/api/research/results", params=MARKET)
            assert view.status_code == 200, view.text
            columns = view.json()["layers"]
            assert columns["market_short"]["attempt"]["attempt_id"] == short["attempt_id"]
            assert columns["market_short"]["current"] is None
            assert columns["market_long"]["insufficient_result"]["result_id"] == layers["market_long"]["result_id"]
        finally:
            release.set()
    assert engine.calls == 1
    with TestClient(create_app(tmp_path, clock=lambda: CUTOFF)) as client:
        short = client.post("/api/research/run", json=MARKET).json()["layers"]["market_short"]
        assert short["status"] == "reused" and short["decision_reason"] == "reused"
        column = client.get("/api/research/results", params=MARKET).json()["layers"]["market_short"]
        assert column["current"]["result_id"] == short["result_id"] and column["attempt"] is None
        assert column["latest_check"]["decision_reason"] == "reused"
        assert "raw_reply" not in column["current"]
        assert "observations" not in column["current"].get("public_input", {})
        assert short["basis_date"] == "2026-11-20" and short["result_id"] and short["attempt_id"] is None


def test_market_and_overview_share_delivered_readings_changes_and_basis_gaps(tmp_path):
    from playwright.sync_api import expect
    from test_pipeline_horizons import months, observation
    from workbench_browser import workbench_browser

    day = "2024-12-06"
    rows = months("macro:tsf_yoy", [8] * 11 + [9])
    m1 = months("macro:m1_yoy", [1, 4, 6])
    m1[-1]["basis_version"] = "new_definition"
    rows.extend(m1)
    rows.extend([observation("valuation:000300.SH:pe_ttm", day, 20, "倍"),
                 observation("macro:cn10y", day, 2),
                 observation("market:breadth", day, {"pool": "本地池", "members": ["A", "B", "C"],
                             "bars": {"A": {"close": 2, "pre_close": 1}, "B": {"close": 2, "pre_close": 3}}}, "元")])
    for code, close in [("000300.SH", 105), ("000852.SH", 103)]:
        rows.extend([observation("index:" + code, "2024-12-05", {"close": 100, "amount": 100}, "点"),
                     observation("index:" + code, day, {"close": close, "amount": 100}, "点")])
    engine = OfflineExecutor()
    app = create_app(tmp_path, research_provider=lambda _: {"observations": rows}, scenario_executor=engine,
                     clock=lambda: day + "T21:00:00+08:00")
    with workbench_browser(app) as (page, client):
        page.goto("http://roll.test/#overview")
        page.get_by_role("button", name="生成 / 更新市场研判").click(timeout=3000)
        columns = page.locator(".market-brief [data-result-id]")
        expect(columns).to_have_count(3)
        ids = columns.evaluate_all("(nodes) => nodes.map(n => n.dataset.resultId)")
        expect(columns.nth(0)).to_contain_text("3.00%")
        expect(columns.nth(1)).to_contain_text("传导待核验")
        expect(columns.nth(2)).to_contain_text("有效 2 / 3 家")
        expect(columns.nth(2)).to_contain_text("2.00 个百分点")
        columns.nth(1).locator("summary").filter(has_text="未取得").click()
        expect(columns.nth(1)).to_contain_text("口径断点")
        expect(columns.nth(1)).to_contain_text("同口径的可比 M1")
        expect(page.locator(".brief-comparison")).to_contain_text("2024-12-01")
        page.get_by_role("navigation", name="主导航").get_by_role("link", name="市场").click()
        page.get_by_role("link", name="今日", exact=True).click()
        expect(page.get_by_text("盘后待办", exact=True)).to_be_visible()
        expect(columns).to_have_count(3)
        assert columns.evaluate_all("(nodes) => nodes.map(n => n.dataset.resultId)") == ids
        for column in columns.all():
            expect(column).to_contain_text("首版，无上版")
            expect(column).to_contain_text("依据所属期")
        rows.extend([{**r, "basis_version": "new_definition"} for r in m1[:-1]])
        page.get_by_role("button", name="生成 / 更新市场研判").click()
        expect(columns.nth(1)).not_to_have_attribute("data-result-id", ids[1])
        expect(columns.nth(1)).not_to_contain_text("口径断点")
        assert columns.nth(0).get_attribute("data-result-id") == ids[0]
        assert columns.nth(2).get_attribute("data-result-id") == ids[2]
        current = client.get("/api/research/results", params=MARKET).json()["layers"]["market_mid"]
        assert current["previous"]["precomputed_metrics"]["series"]["macro:m1_yoy"]["previous"] is None
        assert engine.calls == 4

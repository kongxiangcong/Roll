"""Reopen the original delivered month after a later official correction."""
from playwright.sync_api import expect

from roll.v3.research_scenarios import OfflineExecutor
from roll.v3.web import create_app
from test_pipeline_horizons import months, observation
from workbench_browser import workbench_browser


def test_revision_and_offline_history_in_one_market_column(tmp_path):
    now = ["2024-12-06T20:00:00+08:00"]
    credit = "macro:tsf_yoy"
    rows = months(credit, [7] * 11 + [8])
    rows.extend([observation("valuation:000300.SH:pe_ttm", "2024-12-06", 20, "倍"),
                 observation("macro:cn10y", "2024-12-06", 2),
                 observation("index:000300.SH", "2024-12-06", {"close": 100}, "点")])
    requests = []
    engine = OfflineExecutor()
    offline = False

    def provide(request):
        requests.append(request)
        assert not offline
        return {"observations": rows}

    def execute(request):
        assert not offline
        return engine(request)

    with workbench_browser(create_app(tmp_path, research_provider=provide, scenario_executor=execute,
                                      clock=lambda: now[0])) as (page, client):
        page.goto("http://roll.test/#overview")
        page.get_by_role("button", name="生成 / 更新市场研判").click()
        columns = page.locator(".brief-column[data-result-id]")
        expect(columns).to_have_count(3)
        first = columns.nth(1).get_attribute("data-result-id")
        replay = lambda: client.get("/api/research/results", params={"result_id": first}).json()
        original = replay()
        assert original["raw_reply"]["headline"] == "离线模板 · 中期市场环境简报"
        assert original["gaps"] and original["parent_result_id"] is None
        mid = page.locator('[data-scenario="market_mid"]')
        mid.get_by_label("历史版本").select_option(first)
        expect(mid.get_by_role("button", name="导出当时的完整研究记录")).to_be_visible()
        now[0] = "2024-12-09T20:00:00+08:00"
        rows[:] = [dict(rows[11], value=9, received_at=now[0], available_at=now[0],
                        disclosed_at=now[0], locator="社融统计表勘误")]
        with page.expect_response(lambda r: r.url.endswith("/api/research/sync")) as sync:
            page.get_by_role("button", name="同步数据").click()
        receipt = sync.value.json()
        checks = client.get("/api/research/results", params={"request_id": receipt["request_id"]}).json()["layers"]
        assert {k: v["decision_reason"] for k, v in checks.items()} == {
            "market_long": "reused", "market_mid": "revised_rerun", "market_short": "reused"}
        assert any("2024-12-01 修订 8 → 9" in change for change in checks["market_mid"]["changed_points"])
        assert checks["market_mid"]["precomputed_metrics"]["series"][credit]["current"] == 9
        expect(mid.get_by_label("历史版本").locator("option")).to_have_count(3)
        expect(mid.get_by_label("历史版本")).to_have_value(first)
        expect(mid).to_contain_text("8%")
        offline = True
        count = len(requests)
        mid.get_by_label("历史版本").select_option("")
        expect(mid).to_contain_text("9%")
        mid.get_by_text("看全文", exact=True).click()
        mid.get_by_text("相对上版变化").click()
        expect(mid).to_contain_text("2024-12-01 修订 8 → 9")
        expect(mid).to_contain_text("连续可比 12 月")
        before = client.get("/api/research/results", params={"include_history": True}).json()
        assert {h["result_id"] for h in before["history"] if h["scenario_id"] == "market_mid"} == {
            first, before["layers"]["market_mid"]["current"]["result_id"]}
        mid.get_by_label("历史版本").select_option(first)
        with page.expect_download() as download:
            mid.get_by_role("button", name="导出当时的完整研究记录").click()
        from pathlib import Path
        import json
        exported = json.loads(Path(download.value.path()).read_text(encoding="utf-8"))
        assert exported["public_input"] == original["public_input"]
        assert exported["raw_reply"] == original["raw_reply"]
        assert replay() == original
        assert original["precomputed_metrics"]["series"][credit]["current"] == 8
        assert client.get("/api/research/results", params={"include_history": True}).json() == before
        assert len(requests) == count and engine.calls == 4

"""Compare trading inputs and the deterministic preview at each user-visible research step."""
from playwright.sync_api import expect

from roll.v3.market import LIVE_RUN, freeze_snapshot
from roll.v3.research_scenarios import OfflineExecutor
from roll.v3.web import create_app
from test_v3_decision_flow import clock, publish
from test_v3_plan import CUTOFF, SYMBOL, _seed_trend
from test_v3_workbench_stock_card import submit
from workbench_browser import workbench_browser


def production(client, snapshot):
    def body(response):
        assert response.status_code == 200, response.text
        return response.json()

    query = {"as_of": CUTOFF}
    return {
        "dossier": body(client.get(f"/api/research/{SYMBOL}/dossiers", params=query)),
        "budget": body(client.get("/api/account", params=query))["risk_budget"],
        "registry": body(client.get(f"/api/strategies/{SYMBOL}", params=query)),
        "preview": body(client.post("/api/plans/preview", json={**query, "snapshot_id": snapshot})),
        "plans": body(client.get("/api/plans")),
    }


def test_only_explicit_publication_changes_the_official_dossier(tmp_path, clock):
    _seed_trend(tmp_path, "real")
    publish(tmp_path, "reviewed", "intact", extra="stop_price: 9")
    snapshot = freeze_snapshot(tmp_path, as_of=CUTOFF, use_mode=LIVE_RUN, scope=[
        dict(series="daily_bar", symbol=SYMBOL, start="2026-11-26", end="2026-11-27")])["snapshot_id"]
    executor = OfflineExecutor()
    with workbench_browser(create_app(tmp_path, scenario_executor=executor)) as (page, client):
        page.set_default_timeout(5000)
        before = production(client, snapshot)
        assert before["budget"] and before["registry"] and before["preview"]["plans"]
        result = submit(client, target_id=SYMBOL, as_of=CUTOFF)
        assert production(client, snapshot) == before
        view = client.get("/api/research/results", params={"target_type": "stock", "target_id": SYMBOL}).json()
        fulfilled = view["active_hypotheses"][0]["id"]
        receipt = client.post(f"/api/research/results/{result}/confirm-display", json={"fulfilled_ids": [fulfilled]})
        assert receipt.json()["archived_ids"] == [fulfilled]
        assert production(client, snapshot) == before
        assert executor.calls == 1

        page.goto(f"http://roll.test/#lab/{SYMBOL}/research")
        card = page.get_by_role("region", name="个股研究结果")
        draft = card.get_by_role("button", name="据此起草/更新交易档案约束")
        draft.click(timeout=3500)
        expect(card.locator("[data-source-result]")).to_have_attribute("data-source-result", result)
        assert production(client, snapshot) == before
        page.get_by_role("button", name="退出草稿").click()
        assert production(client, snapshot) == before
        draft.click()
        page.get_by_label("草稿名称", exact=True).fill("user-reviewed-v2")
        page.get_by_label("基本面门禁", exact=True).select_option("fail")
        page.get_by_label("投资逻辑状态", exact=True).select_option("broken")
        page.get_by_label("有效期截止", exact=True).fill("2026-12-21T16:00")
        page.get_by_role("button", name="保存草稿", exact=True).click()
        expect(page.get_by_role("button", name="确认发布", exact=True)).to_be_visible()
        saved = client.get(f"/api/research/{SYMBOL}/drafts", params={"version":"user-reviewed-v2"}).json()
        assert saved["source_result_id"] == result and saved["fundamental_gate"] == "fail"
        assert saved["stop_price"] == 9
        assert production(client, snapshot) == before
        # Another tab saves different constraints under the same visible version.
        drafts = f"/api/research/{SYMBOL}/drafts"
        changed = saved["markdown"].replace('"thesis_status":"broken"', '"thesis_status":"watch"')
        assert changed != saved["markdown"]
        assert client.post(drafts, json={"version": saved["version"], "markdown": changed}).is_success
        page.get_by_label("确认人", exact=True).fill("值班研究员")
        page.get_by_role("button", name="确认发布", exact=True).click()
        expect(card).to_contain_text("草稿已更改")
        assert production(client, snapshot) == before
        assert client.post(drafts, json={"version": saved["version"], "markdown": saved["markdown"]}).is_success
        page.get_by_role("button", name="退出草稿").click()
        draft.click()
        page.get_by_label("确认人", exact=True).fill("值班研究员")
        page.get_by_role("button", name="确认发布", exact=True).click()
        expect(card).to_contain_text("已发布")
        thesis = page.get_by_role("region", name="当前生效逻辑")
        expect(thesis).to_have_attribute("data-dossier","user-reviewed-v2")
        expect(thesis).to_contain_text("基本面 · 未通过")
        expect(thesis).to_contain_text("逻辑 · 已证伪")
        expect(thesis).to_contain_text("策略白名单")
        expect(thesis).to_contain_text("证伪触发条件")
        expect(card).to_contain_text("档案已发布")
        recheck = card.get_by_role("link", name="前往交易页重核")
        expect(recheck).to_have_attribute("href", "#decision/" + SYMBOL)
        recheck.click()
        expect(page).to_have_url("http://roll.test/#decision/" + SYMBOL)
        after = production(client, snapshot)
        assert after["dossier"]["version"] == "user-reviewed-v2"
        assert after["dossier"]["thesis_status"] == "broken"
        assert after["dossier"]["source_result_id"] == result
        assert after["registry"] == before["registry"] and after["budget"] == before["budget"]
        assert after["plans"] == before["plans"]
        assert after["preview"] != before["preview"]
        assert executor.calls == 1


def test_research_proposal_reopens_edited_terms_and_can_discard_them(tmp_path, clock):
    _seed_trend(tmp_path, "real")
    original = publish(tmp_path, "baseline", "intact", extra="stop_price: 9")
    with workbench_browser(create_app(tmp_path, scenario_executor=OfflineExecutor())) as (page, api):
        result = submit(api, target_id=SYMBOL, as_of=CUTOFF)
        page.goto("http://roll.test/#market/watchlist/" + SYMBOL)
        page.get_by_text("研究档案、历史与交易预案", exact=True).click()
        card = page.get_by_role("region", name="个股研究结果")
        open_draft = card.get_by_role("button", name="据此起草/更新交易档案约束")
        open_draft.click()
        expect(card.get_by_role("region", name="逐字段建议")).to_contain_text("投资逻辑状态", timeout=3000)
        expect(card.get_by_role("region", name="市场环境简报")).to_contain_text("短期")
        expect(card.locator("[data-source-result]")).to_have_attribute("data-source-result", result)
        card.get_by_label("总股数上限").fill("500")
        card.get_by_role("button", name="比对重新生成的建议").click()
        expect(card.get_by_role("region", name="逐字段建议")).to_contain_text("总股数上限 · 移除")
        expect(card.get_by_label("总股数上限")).to_have_value("500")
        card.get_by_role("button", name="保存草稿", exact=True).click()
        expect(card).to_contain_text("草稿已保存")
        page.reload()
        page.get_by_text("研究档案、历史与交易预案", exact=True).click()
        open_draft.click()
        expect(card.get_by_label("总股数上限")).to_have_value("500")
        expect(card.get_by_role("region", name="持仓影响试算")).to_be_visible()
        card.get_by_role("button", name="放弃本次提案").click()
        expect(card).to_contain_text("已放弃")
        open_draft.click()
        expect(card.get_by_label("总股数上限")).to_have_value("")
        assert api.get(f"/api/research/{SYMBOL}/dossiers").json()["version"] == original["version"]
        assert not api.get(f"/api/account/real/subjective-plans/{SYMBOL}").json()["current"]
        assert not api.get("/api/plans").json()

"""Review a stock dossier's structured constraints through the real workbench."""
import json

from playwright.sync_api import expect

from roll.v3.research_scenarios import OfflineExecutor
from roll.v3.web import create_app
from test_v3_decision_flow import clock
from test_v3_plan import CUTOFF, SYMBOL, _seed_trend
from test_v3_workbench_stock_card import submit
from workbench_browser import workbench_browser


def test_edit_dossier_constraints_and_evidence(tmp_path, clock):
    _seed_trend(tmp_path, "real")
    app = create_app(tmp_path, scenario_executor=OfflineExecutor())
    with workbench_browser(app) as (page, client):
        submit(client, target_id=SYMBOL, as_of=CUTOFF)
        page.goto("http://roll.test/#market/watchlist/" + SYMBOL)
        page.get_by_text("研究档案、历史与交易预案", exact=True).click()
        card = page.get_by_role("region", name="个股研究结果")
        card.get_by_role("button", name="据此起草/更新交易档案约束").click()
        card.get_by_role("button", name="添加策略", exact=True).click(timeout=2000)
        card.get_by_label("策略标识", exact=True).last.fill("reviewed-v1")
        assert "reviewed-v1" in json.loads(card.get_by_label("策略白名单", exact=True).input_value())

        raw = card.get_by_label("证伪触发条件", exact=True)
        raw.fill('[{"id":"margin","feature":"margin","threshold":8,"audit":"legacy"}]')
        card.get_by_label("触发阈值", exact=True).fill("7")
        assert json.loads(raw.input_value()) == [
            {"id": "margin", "feature": "margin", "threshold": 7, "audit": "legacy"}]

        card.get_by_role("button", name="添加材料", exact=True).click()
        card.get_by_label("材料标识", exact=True).last.fill("quarterly")
        card.get_by_label("材料标题", exact=True).last.fill("季度报告")
        card.get_by_label("基本面门禁引用", exact=True).select_option(["quarterly"])
        card.get_by_label("基本面门禁理由", exact=True).fill("核对分部毛利")
        basis = json.loads(card.get_by_label("约束依据", exact=True).input_value())
        assert basis["fundamental_gate"]["evidence_refs"] == ["quarterly"]
        assert basis["fundamental_gate"]["rationale"] == "核对分部毛利"

        strategies = card.get_by_label("策略标识", exact=True)
        count = strategies.count()
        card.get_by_role("button", name="删除策略", exact=True).last.click()
        expect(strategies).to_have_count(count - 1)
        assert "reviewed-v1" not in json.loads(card.get_by_label("策略白名单", exact=True).input_value())

from roll.v3.account import AccountLedger
from roll.v3.market import LIVE_RUN, freeze_snapshot
from roll.v3.plan import PlanLedger, generate_plans
from roll.v3.research import ResearchDossiers
from roll.v3.research_pipeline import OfflineExecutor, ResearchService
from roll.v3.strategy import StrategyRegistry
from test_v3_decision_flow import clock, publish
from test_v3_plan import CUTOFF, SYMBOL, _seed_trend
from test_v3_research_pipeline import index_observation


def test_stock_and_market_delivery_keep_published_production_inputs_and_decision(tmp_path, clock):
    _seed_trend(tmp_path, "real")
    publish(tmp_path, "published", "intact")
    snapshot = freeze_snapshot(tmp_path, as_of=CUTOFF, use_mode=LIVE_RUN, scope=[
        dict(series="daily_bar", symbol=SYMBOL, start="2026-11-26", end="2026-11-27")])

    def production():
        return (
            ResearchDossiers(tmp_path).active(SYMBOL, CUTOFF),
            StrategyRegistry(tmp_path).for_symbol(SYMBOL, CUTOFF, include_ineligible=True),
            AccountLedger(tmp_path).snapshot("real", as_of=CUTOFF),
            generate_plans(tmp_path, as_of=CUTOFF, snapshot_id=snapshot["snapshot_id"], publish=False),
            PlanLedger(tmp_path).active("real"))

    before = production()
    engine = OfflineExecutor()
    service = ResearchService(tmp_path, provider=lambda _: {"observations": [index_observation()]}, executor=engine)
    market = service.run(target_type="market", target_id="CN", scenario_id="market_short", as_of=CUTOFF)
    stock = service.run(target_type="stock", target_id=SYMBOL, as_of=CUTOFF)
    assert (market["status"], stock["status"]) == ("delivered", "delivered")
    service.confirm_display(stock["result_id"])
    assert production() == before
    assert engine.calls == 2

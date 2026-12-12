"""Isolated plan, condition and daily/weekly review acceptance examples."""
from datetime import datetime
import json

import httpx
import pytest

from roll.v3.account import AccountLedger, PositionLot
from roll.v3.decision_controls import cancel_exit, exit_targets
from roll.v3.holding_review import read_reviews, review
from roll.v3.market import append_observations
from roll.v3.plan import PlanLedger, generate_plans
from roll.v3.public_research import PublicResearchProvider
from roll.v3.research_pipeline import ResearchService
from roll.v3.storage import database
from roll.v3.subjective_plans import SubjectivePlans, TradingTerms
from test_condition_observations import LEVELS
from test_v3_decision_flow import clock, publish
from test_v3_plan import CUTOFF, SYMBOL


def service(tmp_path, clock):
    return ResearchService(tmp_path, clock=lambda: datetime.fromisoformat(clock[0]))


def bar(tmp_path, day, price="10", *, received=None, status="trading"):
    append_observations(tmp_path, [dict(series="daily_bar", symbol=SYMBOL, trade_date=day, source="fixture",
        received_at=received or f"{day}T15:05:00+08:00", unit={"price": "CNY/share", "volume": "share"},
        payload=dict(high=price, low=price, close=price, open=price, volume=100, trading_status=status))])


def test_friday_late_close_order_retries_correction_and_scope(tmp_path, clock):
    runner = service(tmp_path, clock)
    assert read_reviews(runner, SYMBOL) == dict(daily=None, weekly=None, rules=None)
    day = CUTOFF[:10]
    bar(tmp_path, day, received=f"{day}T16:05:00+08:00")
    first = review(runner, SYMBOL, period="weekly", rules=LEVELS)
    stored = read_reviews(runner, SYMBOL)
    assert stored["daily"]["status"] == "pending" and day in first["missing_days"]
    assert stored["rules"]["step"] == 200
    assert review(runner, SYMBOL, period="weekly") == first
    clock[0] = f"{day}T16:15:00+08:00"
    final = review(runner, SYMBOL)
    assert final["previous_id"] == stored["daily"]["review_id"]
    assert final["status"] == "complete" and final["market"]["close"] == "10"
    assert final["observation"]["production_eligible"] is False
    assert final["plan"] is None and final["execution"]["filled_quantity"] is None
    assert review(runner, SYMBOL) == final
    weekly = review(runner, SYMBOL, period="weekly")
    assert weekly["previous_id"] == first["review_id"] and day not in weekly["missing_days"]
    assert weekly["days"][-1]["review_id"] == final["review_id"]
    assert read_reviews(runner, SYMBOL, book_id="paper")["daily"] is None
    assert read_reviews(runner, "600150.SH")["daily"] is None
    clock[0] = f"{day}T16:20:00+08:00"
    bar(tmp_path, day, "12", received=clock[0])
    revised = review(runner, SYMBOL)
    assert revised["previous_id"] == final["review_id"] and revised["market"]["close"] == "12"
    with database(tmp_path) as db:
        assert json.loads(db.execute("SELECT payload FROM holding_review WHERE review_id=?",
                              (final["review_id"],)).fetchone()[0]) == final
    assert review(runner, SYMBOL, rules={})["observation"] is None
    assert read_reviews(runner, SYMBOL)["rules"] is None
    assert PlanLedger(tmp_path).active("real") == []
    clock[0] = "2026-11-28T15:30:00+08:00"
    assert review(runner, SYMBOL)["status"] == "closed"


def test_public_catalog_and_only_unadjusted_symbol_data_used_in_review(tmp_path, clock, monkeypatch):
    runner = service(tmp_path, clock)
    calls = []
    def transport(request):
        assert request.url.host == "proxy.finance.qq.com"
        assert request.url.params["param"].startswith("sh600362,day,")
        assert request.url.params["param"].endswith(",10,")
        return httpx.Response(200, json={"data": {"sh600362": {"day": [[CUTOFF[:10], "9","10","11","8","3"]]}}})
    runner.provider = PublicResearchProvider(tmp_path, runner.clock, httpx.MockTransport(transport))
    def catalog(path, **kwargs):
        calls.append(kwargs)
        return dict(status="obtained", documents=[dict(document_id="x", title="待核更正", revision=[1,"corrected"])])
    monkeypatch.setattr("roll.v3.holding_review.acquire_evidence", catalog)
    monkeypatch.setenv("ROLL_ENV", "test")
    assert review(runner, SYMBOL, refresh=True)["status"] == "pending" and not calls
    monkeypatch.setenv("ROLL_ENV", "prod")
    r = review(runner, SYMBOL, refresh=True)
    assert r["status"] == "complete" and r["market"]["volume_unit"] == "手"
    assert calls[-1]["catalog_only"] and calls[-1]["symbol"] == SYMBOL
    assert review(runner, SYMBOL, refresh=True)["review_id"] == r["review_id"]
    assert calls[-1]["start"] == CUTOFF[:10]
    assert review(runner, SYMBOL, period="weekly", refresh=True)["days"][0]["review_id"] == r["review_id"]
    assert len(calls) == 2
    with database(tmp_path) as db:
        assert not db.execute("SELECT * FROM observation").fetchall()
    bar(tmp_path, CUTOFF[:10], "9", received=CUTOFF[:10] + "T14:00:00+08:00")
    replacement = review(runner, SYMBOL, refresh=True)
    assert replacement["market"]["close"] == "10"
    bar(tmp_path, CUTOFF[:10], "8", status="suspended")
    assert review(runner, SYMBOL, refresh=True)["status"] == "closed"


def setup_plan(tmp_path, *, available=800, cash=12000):
    ledger = AccountLedger(tmp_path)
    ledger.initialize("real", cash=cash, available_cash=cash, effective_at=CUTOFF, known_at=CUTOFF,
                      lots=[PositionLot("held", SYMBOL, 800, known_sellable=available)])
    ledger.set_risk_budget("real", budget_id="budget", cash_reserve=0, max_total_exposure=1,
                           max_symbol_exposure=1, max_industry_exposure=1, effective_at=CUTOFF, known_at=CUTOFF)
    publish(tmp_path, "basis", "intact")
    bar(tmp_path, CUTOFF[:10])
    return SubjectivePlans(tmp_path)


def terms(mode, **kwargs):
    return dict(entry_low=9, entry_high=11, stop_loss=7, take_profit=13,
                valid_until="2026-12-01T15:00:00+08:00", adjustment_session="2026-11-30",
                invalidation=dict(field="close", operator="<", value=6, action="pause"),
                quantity_mode=mode, **kwargs)


def save(plans, values, now=CUTOFF, version=None):
    args = dict(now=now, terms=values, previous_version=version)
    plans.save("real", SYMBOL, **args)
    record = plans.confirm("real", SYMBOL, confirmed_by="reviewer", **args)
    plans.associate("real", SYMBOL, True, now=now)
    return record["version"]


@pytest.mark.parametrize("mode,values,action,quantity,target", [
    ("add_step", {"step_shares": 200, "max_shares": 1200}, "BUY", 200, 1000),
    ("add_step", {"step_shares": 200, "max_shares": 900}, "WATCH", 0, 800),
    ("reduce_step", {"step_shares": 200}, "SELL", 200, 600),
    ("reduce_to_cap", {"max_shares": 400}, "SELL", 400, 400),
    ("reduce_to_cap", {"max_shares": 900}, "HOLD", 0, 800),
])
def test_single_session_adjustments_do_not_turn_caps_into_targets(tmp_path, clock, mode, values, action, quantity, target):
    plans = setup_plan(tmp_path)
    t = terms(mode, **values)
    preview = plans.preview("real", SYMBOL, now=CUTOFF, terms=t, previous_version=None)["plan"]
    assert (preview["action"], preview["quantity"], preview["target_quantity"]) == (action, quantity, target)
    assert PlanLedger(tmp_path).active("real") == [] and not exit_targets(tmp_path, "real")
    save(plans, t)
    plan = generate_plans(tmp_path)["plans"][0]
    assert (plan["action"], plan["quantity"], plan["target_quantity"]) == (action, quantity, target)
    assert PlanLedger(tmp_path).replay(plan["plan_id"])["matches"]
    if action == "BUY":
        clock[0] = "2026-11-30T15:30:00+08:00"
        report = review(service(tmp_path, clock), SYMBOL)
        assert not report["plan"] and "未找到开盘前生效" in report["summary"]
    if action == "SELL":
        assert exit_targets(tmp_path, "real")[0]["remaining_quantity"] == quantity


def test_manual_price_step_never_wraps_an_unadmitted_rule_or_reduces_to_smaller_buy(tmp_path, clock):
    with pytest.raises(ValueError):
        TradingTerms(**terms("add_step", step_shares=200, max_shares=1200, strategy_version="shadow"))
    plans = setup_plan(tmp_path, cash=1500)
    save(plans, terms("add_step", step_shares=200, max_shares=1200))
    plan = generate_plans(tmp_path)["plans"][0]
    assert plan["quantity"] == 0 and plan["action"] == "WATCH"


def test_new_terms_cannot_repeat_a_released_buy_in_the_same_session(tmp_path, clock):
    plans = setup_plan(tmp_path)
    t = terms("add_step", step_shares=200, max_shares=1200)
    version = save(plans, t)
    clock[0] = "2026-11-28T09:00:00+08:00"  # last market close remains Friday's
    confirmed = generate_plans(tmp_path, publish=False, confirm_symbols=[SYMBOL])["confirmed"][0]
    assert confirmed["quantity"] == 200
    rerun = generate_plans(tmp_path)
    assert rerun["plans"][0]["plan_id"] == confirmed["plan_id"]
    assert rerun["confirmed_buys"] == {SYMBOL: confirmed["plan_id"]}
    clock[0] = "2026-11-28T09:02:00+08:00"
    PlanLedger(tmp_path).release_plan("real", plan_id=confirmed["plan_id"], event_id="revoke",
                                      effective_at=clock[0], known_at=clock[0])
    save(plans, t, clock[0], version)
    amended = generate_plans(tmp_path, publish=False, compare=True)["plans"][0]
    assert amended["action"] == "WATCH" and "换版" in amended["reasons"]["P4"][0]


def test_complete_week_price_return_is_separate_from_user_execution(tmp_path, clock):
    runner = service(tmp_path, clock)
    bar(tmp_path, "2026-11-20")
    for d in range(23, 28):
        day = f"2026-11-{d}"
        clock[0] = day + "T15:30:00+08:00"
        bar(tmp_path, day, price="11" if d == 27 else "10")
        review(runner, SYMBOL)
    weekly = review(runner, SYMBOL, period="weekly")
    assert weekly["status"] == "complete" and weekly["market"]["price_return"] == .1
    assert weekly["execution"]["filled_quantity"] is None
    assert len(weekly["days"]) == 5 and weekly["deviations"]["execution"]["unreported"] == []
    assert weekly["days"][0]["execution"]["status"] == "no_plan"


def test_partial_reduction_pending_order_and_expired_plan_cannot_be_replayed_as_another_step(tmp_path, clock):
    plans = setup_plan(tmp_path, available=100)
    t = terms("reduce_to_cap", max_shares=400)
    version = save(plans, t)
    plan = generate_plans(tmp_path)["plans"][0]
    assert (plan["quantity"], plan["target_quantity"]) == (100, 400)
    assert plan["comparison"]["reduction"]["remaining"] == 300
    book = PlanLedger(tmp_path)
    clock[0] = "2026-11-30T09:31:00+08:00"
    order = dict(plan_id=plan["plan_id"], order_id="broker1", order_quantity=100)
    book.record_order("real", **order, event_id="open", status="pending", effective_at=clock[0], known_at=clock[0])
    clock[0] = "2026-11-30T15:30:00+08:00"
    bar(tmp_path, "2026-11-30")
    runner = service(tmp_path, clock)
    report = review(runner, SYMBOL)
    assert "计划卖出 100 股" in report["summary"] and "SELL" not in report["summary"]
    assert report["execution"]["pending_orders"] and report["plan"]["plan_id"] == plan["plan_id"]
    assert report["execution"]["status"] == "unreported"
    book.record_order("real", **order, event_id="cancel", status="cancelled", effective_at=clock[0], known_at=clock[0])
    AccountLedger(tmp_path).record_fill("real", event_id="fill", symbol=SYMBOL, side="SELL", quantity=100,
        price=10, effective_at="2026-11-30T09:32:00+08:00", known_at=clock[0], plan_id=plan["plan_id"])
    updated = review(runner, SYMBOL)
    assert updated["execution"]["filled_quantity"] == 100 and not updated["execution"]["pending_orders"]
    assert updated["previous_id"] == report["review_id"]
    assert exit_targets(tmp_path, "real")[0]["remaining_quantity"] == 300
    after = generate_plans(tmp_path)["plans"][0]
    assert (after["action"], after["quantity"], after["target_quantity"]) == ("RISK_EXIT_PENDING", 0, 400)
    cancel_exit(tmp_path, "real", plan["plan_id"], clock[0])
    assert generate_plans(tmp_path)["plans"][0]["quantity"] == 0
    with pytest.raises(ValueError):
        save(plans, t, clock[0], version)

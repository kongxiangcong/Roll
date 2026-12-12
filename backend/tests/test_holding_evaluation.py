"""Prospective direction checks kept apart from strategy or brokerage outcomes."""
import pytest

from roll.market.calendar import lookback_sessions
from roll.v3.holding_evaluation import effectiveness, register_assessment
from roll.v3.holding_review import read_reviews, review
from roll.v3.market import append_observations
from roll.v3.research_pipeline import ResearchService
from roll.v3.storage import instant
from test_holding_research import Analyst, evidence, NOW, STOCK


INDEX = "000300.SH"
DAYS = lookback_sessions("2026-11-27", 20)
END = "2026-11-27T15:15:00+08:00"


def enroll(service, stance="add", **values):
    result = dict(result_id="r", snapshot_id="s", target_id=STOCK, target_type="stock",
                  thread_kind="canonical", status="delivered", purpose="LIVE_RUN",
                  delivered_at="2026-10-30T16:00:00+08:00",
                  public_input=dict(inquiry=True, executor_model_id="test"),
                  payload={"assessment": {"stance": stance}})
    result.update(values)
    with service.database(write=True) as db:
        register_assessment(db, result)


def bar(day, symbol, close, **values):
    return dict(symbol=symbol, series="daily_bar", trade_date=day, source="fixture",
                received_at=f"{day}T15:05:00+08:00",
                payload=dict(open="10", close=close, trading_status="trading", **values))


def prices(service, symbol=STOCK, close="11"):
    append_observations(service.data_dir, [bar(day, symbol, close) for day in DAYS])


def test_research_delivery_enrolls_only_live_tracked_judgments(tmp_path):
    class Researcher(Analyst):
        def __call__(self, manifest):
            reply = super().__call__(manifest)
            if "assessment" in reply:
                reply["assessment"].update(stance="hold", decision_change="付款进度未变", thesis_breaker="合同取消")
            return reply
    service = ResearchService(tmp_path, executor=Researcher(), clock=lambda: NOW)
    result = service.ask(STOCK, "合同情况如何？", acquire=evidence)
    assert result["status"] == "delivered", result.get("error")
    service.ask(STOCK, "只问一次", track=False, acquire=evidence)
    checks = effectiveness(service, STOCK)
    assert len(checks["rows"]) == 1 and checks["latest"]["result_id"] == result["result_id"]
    assert checks["latest"]["status"] == "pending" and checks["latest"]["due"] is None
    assert checks["latest"]["start"] == "2026-12-14"
    daily = review(service, STOCK)
    assert daily["evaluation"] == checks
    assert daily["research"]["counter"] == "合同取消"
    assert daily["research"]["focus"] == "等待审批"
    assert "付款进度未变" in daily["summary"]


def test_complete_window_revisions_and_reports(tmp_path):
    now = ["2026-11-27T14:59:00+08:00"]
    service = ResearchService(tmp_path, clock=lambda: instant(now[0]))
    enroll(service)
    prices(service)
    prices(service, INDEX, "12")
    assert effectiveness(service, STOCK)["latest"]["status"] == "pending"
    now[0] = "2026-11-27T15:01:00+08:00"
    assert effectiveness(service, STOCK)["latest"]["status"] == "unverified"
    now[0] = END
    first = effectiveness(service, STOCK)
    assert first["counts"]["mature"] == first["counts"]["cash_correct"] == 1
    assert first["counts"]["index_correct"] == 0
    row = first["latest_mature"]
    assert (row["start"], row["due"]) == (DAYS[0], DAYS[-1])
    assert (row["stock_return"], row["index_return"], row["excess_return"]) == (.1, .2, -.1)
    assert row["cash_verdict"] == "correct" and row["index_verdict"] == "incorrect"
    daily = review(service, STOCK)
    assert daily["evaluation"] == first == review(service, STOCK, period="weekly")["evaluation"]
    assert daily["execution"]["filled_quantity"] is None and daily["deviations"]["market"] == first["summary"]
    assert review(service, STOCK) == daily
    monday = "2026-11-30T16:00:00+08:00"
    append_observations(tmp_path, [{**bar(DAYS[-1], STOCK, "9"), "received_at": monday}])
    assert effectiveness(service, STOCK) == first
    now[0] = monday
    revised = effectiveness(service, STOCK)
    assert revised["counts"]["revised"] == 1 and revised["counts"]["cash_correct"] == 0
    assert revised["latest"]["original"] == row and revised["latest"]["cash_verdict"] == "incorrect"
    assert read_reviews(service, STOCK)["daily"]["evaluation"] == first


def test_no_backfill_or_score_on_missing_benchmark(tmp_path):
    service = ResearchService(tmp_path, clock=lambda: instant(END))
    for values in (dict(status="failed"), dict(thread_kind="adhoc"), dict(purpose="RECONSTRUCTED_RESEARCH"),
                   dict(public_input={"inquiry": True, "executor_model_id": "offline@v1"}),
                   dict(public_input={}), dict(payload={})):
        enroll(service, **values)
    assert effectiveness(service, STOCK)["rows"] == []
    prices(service, INDEX, "12")  # Future prices already present at registration are ineligible.
    enroll(service, "hold")
    prices(service)
    check = effectiveness(service, STOCK)
    assert check["latest"]["cash_verdict"] == "correct" and check["latest"]["index_verdict"] is None
    assert check["counts"]["unverified"] == 1 and check["counts"]["cash_correct"] == 0
    assert "沪深300" in check["latest"]["detail"]


@pytest.mark.parametrize("stance,close,expected", [("reduce", "9", "correct"), ("reduce", "11", "incorrect"),
                                                  ("hold", "10", "tie"), ("wait", "11", None)])
def test_no_direction_mining_or_double_count(tmp_path, stance, close, expected):
    service = ResearchService(tmp_path, clock=lambda: instant(END))
    enroll(service)
    enroll(service, stance, result_id="later", delivered_at="2026-11-02T09:29:59+08:00")
    enroll(service, "add", result_id="later")
    enroll(service, result_id="future", delivered_at="2026-11-28T16:00:00+08:00")
    prices(service, STOCK, close)
    prices(service, INDEX, "10")
    check = effectiveness(service, STOCK)
    assert check["counts"]["superseded"] == 1 and len(check["rows"]) == 1
    assert check["latest"]["stance"] == stance and check["latest"]["start"] == DAYS[0]
    assert check["latest"]["cash_verdict"] == check["latest"]["index_verdict"] == expected
    assert check["counts"]["neutral"] == (stance == "wait")


def test_basis_change_and_price_conflict_are_unverified(tmp_path):
    service = ResearchService(tmp_path, clock=lambda: instant(END))
    enroll(service)
    prices(service)
    prices(service, INDEX, "10")
    other = dict(bar(DAYS[3], STOCK, "10"), source="other")
    append_observations(tmp_path, [other])
    assert "冲突" in effectiveness(service, STOCK)["latest"]["detail"]
    append_observations(tmp_path, [{**other, "withdrawn": True}, bar(DAYS[2], STOCK, "11", basis_changed=True)])
    assert "口径变化" in effectiveness(service, STOCK)["latest"]["detail"]


def test_cross_year_uses_only_visible_calendar_and_exact_open_moves_to_next_day(tmp_path):
    now = ["2026-12-30T16:00:00+08:00"]
    service = ResearchService(tmp_path, clock=lambda: instant(now[0]))
    enroll(service, delivered_at="2026-12-30T09:30:00+08:00")
    entry = dict(symbol="CN", series="calendar", source="calendar", source_ref="fixture",
                 available_evidence="fixture", received_at="2026-12-31T09:00:00+08:00")
    days = [f"2027-01-{day:02}" for day in range(4, 29)]
    append_observations(tmp_path, [dict(entry, trade_date=day) for day in days if instant(day).weekday() < 5])
    check = effectiveness(service, STOCK)["latest"]
    assert check["start"] == "2026-12-31" and check["due"] is None
    now[0] = "2026-12-31T09:01:00+08:00"
    assert effectiveness(service, STOCK)["latest"]["due"] == "2027-01-28"

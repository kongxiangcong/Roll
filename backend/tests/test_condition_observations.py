"""Historical observation examples. These levels are neither defaults nor admitted signals."""
import json

import pytest

from roll.v3.conditional_rules import ObservationRules, observe_conditions


LEVELS = dict(suspend=33.38, defensive=35.20, support=35.75, failed_high=36.80, failure=36.70,
              breakout=37, ratio=1.3, step=200, defensive_cap=400, max_shares=1200, max_fraction=.75, max_gap=.015)
ACCOUNT = dict(shares=800, sellable=800, pending_buy=0, pending_sell=0, available_cash=28608, nav=58288, fees=0)
START = dict(breakout=False, failed_high=False, recovery=False, retest=False)


def window(*, p=36.46, high=36.55, low=35.70, close=35.76, volume=110, final=True):
    days = ["2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"]
    bars = [dict(trade_date=d, high=p, low=p, close=p, volume=1, volume_unit="手", final=True) for d in days]
    bars[-1].update(high=high, low=low, close=close, volume=volume, volume_unit="股", final=final)
    return bars


def observe(bars, *, account=ACCOUNT, state=START, risk=False, **params):
    result = observe_conditions(bars, LEVELS, account=account, state=state, risk=risk, **params)
    assert result["production_eligible"] is False
    json.dumps(result, allow_nan=False)
    return result


def test_no_signal_is_distinct_from_unknown_risk_non_final_and_no_account():
    result = observe(window(), account=None)
    assert result["rule"] == "R7" and result["status"] == "observed"
    assert result["volume_ratio"] == [1.1]
    assert result["scenario"]["current_quantity"] is None
    assert observe(window(), risk=None)["checks"]["R7"] is None
    assert observe(window(), risk=True)["rule"] == "R0"
    assert observe(window(final=False))["status"] == "pending"
    assert observe(window(final=False), risk=True)["rule"] == "R0"
    assert observe(window()[::-1])["status"] == "invalid"
    assert observe(window() + [window()[-1]])["status"] == "invalid"
    assert observe([])["status"] == "invalid"


@pytest.mark.parametrize("price,code", [(33.38, "R1"), (35.20, "R2"), (35.75, "R3"), (37, "R4")])
def test_strict_boundaries(price, code):
    result = observe(window(high=price, low=price, close=price, volume=130))
    assert result["checks"][code] is False


def test_defensive_priority_distinguishes_step_from_cap_and_keeps_unavailable_shares():
    result = observe(window(p=35.80, low=35.60, high=36.90, close=36.50))
    assert result["checks"]["R3"] and result["checks"]["R5"] and result["rule"] == "R3"
    assert (result["scenario"]["quantity"], result["scenario"]["target_quantity"]) == (200, 600)
    drop = window(low=35, close=35.10)
    result = observe(drop, account={**ACCOUNT, "sellable": 100})
    assert result["rule"] == "R2"
    assert result["scenario"] == dict(action="SELL", current_quantity=800, target_quantity=400,
                                       quantity=100, remaining=300)
    assert observe(drop, account={**ACCOUNT, "shares": 300, "sellable": 300})["scenario"]["action"] == "HOLD"
    assert observe(drop, account={**ACCOUNT, "pending_sell": 100})["scenario"]["quantity"] == 0
    assert observe(drop, account=None)["scenario"]["target_quantity"] is None
    assert observe(window(low=33, close=33.37))["scenario"]["quantity"] == 0


def test_conflict_blocks_only_the_branch_whose_value_can_flip():
    cross = window(high=37.2, low=36.2, close=37.10, volume=[129, 131])
    pending = observe(cross)
    assert pending["volume_ratio"] == [1.29, 1.31] and pending["checks"]["R4"] is None
    assert pending["status"] == "pending"
    assert observe(window(volume=[129, 131]))["rule"] == "R7"
    assert observe(cross[1:])["checks"]["R4"] is None
    assert observe(cross[:2] + cross[3:])["checks"]["R4"] is None
    cross[-1]["volume"] = 130
    corrected = observe(cross, state=pending["state"])
    assert corrected["checks"]["R4"] is True
    assert corrected["event_id"] == pending["event_id"]
    cross[0]["volume_unit"] = None
    assert observe(cross)["checks"]["R4"] is None


def test_breakout_and_recovery_never_stack_or_repeat_even_if_replayed():
    bars = window(p=36.6, low=35.6, high=37.2, close=37.10, volume=131)
    result = observe(bars)
    assert result["rule"] == "R4" and result["checks"]["R5"] and not result["checks"]["R6"]
    assert result["scenario"]["quantity"] == 200
    repeated = observe(bars, state=result["state"])
    assert repeated["status"] == "repeated" and repeated["scenario"]["quantity"] == 0
    assert repeated["state"] == result["state"]
    assert observe(bars, state={"rules_hash": "changed"})["status"] == "invalid"
    assert observe(bars, account={**ACCOUNT, "shares": 1000})["scenario"]["quantity"] == 0
    assert observe(bars, account={**ACCOUNT, "pending_buy": 100})["scenario"]["quantity"] == 0
    assert observe(bars, next_open="37.6565")["scenario"]["quantity"] == 200
    assert observe(bars, next_open="37.6566")["scenario"]["quantity"] == 0
    assert observe(bars, next_open="36.99")["scenario"]["quantity"] == 0
    assert observe(bars, risk=None)["scenario"]["quantity"] == 0
    assert observe(bars, risk=True)["rule"] == "R0"
    bars.append({**bars[-1], "trade_date": "2026-12-14", "close": 37.2, "low": 36.9, "volume": 150})
    retest = observe(bars, state=result["state"])
    assert retest["rule"] == "R6" and retest["checks"]["R4"] is False
    bars.append({**bars[-1], "trade_date": "2026-12-15", "high": 37.5, "close": 37.3})
    assert observe(bars, state=retest["state"])["rule"] == "R7"
    bars.append({**bars[-1], "trade_date": "2026-12-16", "high": 36.65, "close": 36.5, "low": 36.1})
    failed = observe(bars, state=observe(bars[:-1], state=retest["state"])["state"])
    assert failed["rule"] == "R3" and failed["state"]["breakout"] is False


def test_missing_state_does_not_assert_first_event_and_no_defaults_can_be_admitted():
    bars = window(p=37.3, high=37.4, low=37.1, close=37.2, volume=140)
    assert observe(bars, state=None)["checks"]["R4"] is None
    assert observe(bars, state=None)["status"] == "pending"
    with pytest.raises(ValueError):
        observe_conditions(bars, {**LEVELS, "production_eligible": True})
    with pytest.raises(ValueError):
        observe_conditions(bars, {**LEVELS, "support": 37.1})
    assert ObservationRules(**LEVELS).fingerprint == ObservationRules(**{**LEVELS, "ratio": "1.300"}).fingerprint

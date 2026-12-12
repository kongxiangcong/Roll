"""Price-event observations for research. No registration, orders, or production plans."""
from datetime import date
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json

from pydantic import BaseModel, ConfigDict, Field, model_validator

from roll.market.calendar import is_session, lookback_sessions


class ObservationRules(BaseModel):
    """All levels are supplied by the researcher, never inferred from the security."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    suspend: Decimal = Field(gt=0)
    defensive: Decimal
    support: Decimal
    failed_high: Decimal
    failure: Decimal
    breakout: Decimal
    ratio: Decimal = Field(gt=0)
    step: int = Field(gt=0, strict=True)
    defensive_cap: int = Field(ge=0, strict=True)
    max_shares: int = Field(gt=0, strict=True)
    max_fraction: Decimal = Field(gt=0, le=1)
    max_gap: Decimal = Field(ge=0, lt=1)

    @model_validator(mode="after")
    def ordered(self):
        if not self.suspend < self.defensive < self.support < self.failure < self.failed_high <= self.breakout:
            raise ValueError("观察价位顺序有冲突，请依次核对暂停、防守、支撑、失守、冲高和突破价")
        if self.defensive_cap > self.max_shares or self.step > self.max_shares:
            raise ValueError("防守目标或步长超过持股上限")
        return self

    @property
    def fingerprint(self):
        values = {key: format(value.normalize(), "f") if isinstance(value, Decimal) else value
                  for key, value in self.model_dump().items()}
        return sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _number(value):
    try:
        number = Decimal(str(value))
    except (TypeError, ValueError, InvalidOperation):
        return None
    return number if number.is_finite() and number >= 0 else None


def _shares(value):
    number = _number(value)
    return int(number) if number is not None and number == int(number) else None


def _price(bar, key):
    if not bar or bar.get("final") is not True or bar.get("trading_status", "trading") != "trading":
        return None
    return _number(bar.get(key)) or None


def _volumes(bar):
    scale = {"股": 1, "手": 100}.get(bar.get("volume_unit"))
    if not scale or _price(bar, "close") is None:
        return []
    raw = bar.get("volume")
    values = [_number(v) for v in (raw if isinstance(raw, list) else [raw])]
    return [v * scale for v in values] if all(values) else []


def _ratios(window):
    """Extremes suffice for threshold decisions. Never select a preferred conflicting quote."""
    if len(window) != 6:
        return []
    volumes = [_volumes(bar) for bar in window]
    if not all(volumes):
        return []
    return sorted({min(volumes[-1]) * 5 / sum(map(max, volumes[:-1])),
                   max(volumes[-1]) * 5 / sum(map(min, volumes[:-1]))})


def _all(*values):
    return False if False in values else None if None in values else True


def _any(*values):
    return True if True in values else None if None in values else False


def _not(value):
    return not value if value is not None else None


def _price_events(bar, prev, rules):
    close, high, low = (_price(bar, key) for key in ("close", "high", "low"))
    prior = _price(prev, "close")
    rising = close > prior if close and prior else None
    return dict(
        failed_high=_all(high >= rules.failed_high if high else None, close < rules.failure if close else None),
        recovery=_all(rules.defensive <= low <= rules.support if low else None,
                      close >= rules.support if close else None, rising),
        retest=_all(rules.failure <= low <= rules.breakout if low else None,
                    close > rules.breakout if close else None, rising),
    )


def _scenario(rule, account, rules, close, limits, next_open):
    shares = _shares(account.get("shares"))
    result = dict(action="WATCH", current_quantity=shares, target_quantity=None, quantity=0, remaining=None)
    if rule not in ("R2", "R3", "R4", "R5", "R6"):
        return result
    if shares is None:
        limits.append("持股数未核实，不能试算调整股数")
        return result
    if rule == "R3" and shares < rules.step:
        limits.append("现有持股少于减持步长，不能擅自改为清仓")
        return result
    target = (min(shares, rules.defensive_cap) if rule == "R2" else
              max(0, shares - rules.step) if rule == "R3" else shares + rules.step)
    result.update(target_quantity=target, remaining=abs(target - shares))
    if shares == target:
        return {**result, "action": "HOLD"}
    if any(_shares(account.get(key)) != 0 for key in ("pending_buy", "pending_sell")):
        limits.append("委托未决或未核对，先对账，不能重复调整")
        return result
    if target < shares:
        available = _shares(account.get("sellable"))
        if available is None or available > shares:
            limits.append("可卖股数未核实，保留待处置风险")
            return result
        quantity = min(available, shares - target)
        if quantity < shares - target:
            limits.append("可卖股数不足，剩余风险须继续跟踪")
        return {**result, "action": "SELL" if quantity else "WATCH",
                "quantity": quantity, "remaining": shares - target - quantity}
    price = close
    if next_open is not None:
        price = _number(next_open)
        reference = rules.support if rule == "R5" else rules.breakout
        if not price or abs(price - close) > close * rules.max_gap or price < reference:
            limits.append("开盘偏离超限、失守或价格无效，取消本次新增情景")
            return result
    else:
        limits.append("仅按收盘价试算，下一交易日开盘仍需复核失守与跳空")
    cash, nav, fees = (_number(account.get(k)) for k in ("available_cash", "nav", "fees"))
    if cash is None or not nav or fees is None:
        limits.append("净资产、可分配现金或费用未核实，不能试算新增")
        return result
    # nav is marked at the signal close. Only this security's opening change is simulated.
    post_nav = nav + shares * (price - close) - fees
    if (target > rules.max_shares or target * price > post_nav * rules.max_fraction
            or cash < rules.step * price + fees):
        limits.append("剩余额度不足整步，禁止缩量或按上限补满")
        return result
    return {**result, "action": "BUY", "quantity": rules.step, "remaining": 0}


def observe_conditions(bars, rules, *, account=None, state=None, risk=None, next_open=None, calendar_extension=()):
    """Observe only the last bar. A caller partitions state by book and security.

    Earlier bars supply comparable observations, never assumed prior decisions.
    risk is True for a known material issue, False for checked, None for unverified.
    Price inputs are unadjusted. next_open is a separate scenario, never a signal.
    """
    r = ObservationRules.model_validate(rules)
    prior = dict(state or {})
    dates = [bar.get("trade_date") for bar in bars]
    day = dates[-1] if dates else None
    limits = []
    checks = {f"R{i}": None for i in range(8)}
    result = dict(trade_date=day, rule=None, status="invalid", checks=checks, limitations=limits,
                  state=prior, rules_hash=r.fingerprint, event_id=None, volume_ratio=[],
                  production_eligible=False, scenario=_scenario(None, account or {}, r, None, limits, None))
    if not day or not all(isinstance(d, str) for d in dates) or dates != sorted(set(dates)):
        limits.append("缺少交易日或日线重复、乱序")
        return result
    if prior.get("rules_hash", r.fingerprint) != r.fingerprint:
        limits.append("观察条款发生变化，须核对事件状态，不能用新版本重复处理")
        return result
    if not is_session(date.fromisoformat(day), calendar_extension):
        limits.append("休市或交易日历未核，未评估价格条件")
        return result
    current = bars[-1]
    if current.get("basis_changed") or current.get("adjusted"):
        limits.append("价格口径变化，先复核原观察线")
        return result
    days = lookback_sessions(day, 6, calendar_extension)
    by_day = dict(zip(dates, bars))
    window = [by_day.get(d, {}) for d in days]
    prev = window[-2] if len(window) >= 2 else {}
    close, p = _price(current, "close"), _price(prev, "close")
    high, low = _price(current, "high"), _price(current, "low")
    if close and ((low and low > close) or (high and high < close)):
        limits.append("最高、最低与收盘相互矛盾")
        return result
    checks["R0"] = risk if isinstance(risk, bool) else None
    if checks["R0"] is None:
        limits.append("重大反证或账户风险未核实，不能认定可以新增风险")
    if not close:
        limits.append("停牌、未取得最终收盘或交易状态未知，未发布价格判断")
        result.update(status="pending", rule="R0" if risk is True else None)
        return result
    if prior.get("trade_date", "") > day:
        limits.append("事件状态晚于本次观察日，不允许使用未来信息")
        return result
    same_day = prior.get("trade_date") == day
    before = prior.get("before", {}) if same_day else prior
    if before.get("trade_date") and (len(days) < 2 or before["trade_date"] != days[-2]):
        limits.append("上次观察不连续，需补核事件轮次")
        before = {}
    flags = _price_events(current, prev, r)
    previous_flags = _price_events(prev, window[-3] if len(window) >= 3 else {}, r)
    known = {key: before.get(key, default) for key, default in previous_flags.items()}
    breakout = before.get("breakout")
    if p and p < r.failure:
        breakout = False
    first = {key: _all(value, _not(known[key])) for key, value in flags.items()}
    ratios = _ratios(window)
    result["volume_ratio"] = [float(v) for v in ratios]
    volume_ok = (None if not ratios or ratios[0] < r.ratio <= ratios[-1] else ratios[0] >= r.ratio)
    qualified = _all(close > r.breakout, volume_ok)
    checks.update(
        R1=close < r.suspend,
        R2=r.suspend <= close < r.defensive,
        R3=_any(_all(p >= r.support if p else None, close < r.support),
                first["failed_high"], _all(breakout, close < r.failure)),
        R4=_all(qualified, _not(breakout)),
        R5=first["recovery"],
        R6=_all(breakout, first["retest"]),
    )
    checks["R7"] = _not(_any(*[checks[f"R{i}"] for i in range(7)]))
    # Preserve the independent market observation even when risk has not been checked.
    technical = next((k for k in ("R1", "R2", "R3", "R4", "R5", "R6")
                      if checks[k] is not False), "R7")
    result["technical_rule"] = technical if technical == "R7" or checks[technical] else None
    if checks["R4"] is None and volume_ok is None:
        limits.append("前五个完整交易日成交量、单位未核或不同来源跨越放量阈值")
    rule = next((k for k, v in checks.items() if v is True), None)
    unresolved = [k for k, v in checks.items() if v is None and (rule is None or k < rule)]
    if unresolved:
        limits.append("、".join(unresolved) + " 尚待核实，缺少关键行情或前次事件记录")
    if rule in ("R0", "R1"):
        limits.append("暂停新增并复核持有前提，不自动清仓")
    repeated = same_day and prior.get("processed") is True
    if repeated:
        limits.append("当日事件已处理，重算只供对照，不重复调整")
    status = "repeated" if repeated else "pending" if unresolved else "observed"
    if status == "observed":
        result["scenario"] = _scenario(rule, account or {}, r, close, limits, next_open)
    new_breakout = False if close < r.failure else _any(breakout, qualified)
    if new_breakout is False:
        flags["retest"] = False
    event_id = sha256(f"{day}|{r.fingerprint}".encode()).hexdigest()
    snapshot = {key: before.get(key) for key in (*flags, "breakout", "trade_date") if key in before}
    updated = dict(**flags, breakout=new_breakout, trade_date=day, before=snapshot,
                   processed=repeated or status == "observed" and rule != "R7", rules_hash=r.fingerprint)
    result.update(status=status, rule=rule, state=updated, event_id=event_id)
    return result

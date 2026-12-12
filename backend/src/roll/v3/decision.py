"""Pure P0–P4 arbitration for all securities in one account."""
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
import json
from operator import eq, ge, gt, le, lt, ne

from roll.v3.account import AccountSnapshot, RiskBudget
from roll.v3.drawdown import DrawdownCapacity, stop_price
from roll.v3.execution import (
    EXECUTION_RULES_VERSION,
    ExecutionIntent,
    ExecutionRules,
    affordable_quantity,
    estimate_fees,
    sellable_order_quantity,
    supports_security,
)
from roll.v3.market import utc_timestamp
from roll.v3.subjective_candidates import describe_subjective, entry_blocks, subjective_option
from roll.v3.storage import instant, json_text, session_time


LEGACY_DECISION_RULES_VERSION = "after-close-p0-p4-v1"
DECISION_RULES_VERSION = "after-close-p0-p4-v2"
ZERO = Decimal(0)
ONE = Decimal(1)
_COMPARISONS = {"<": lt, "<=": le, "==": eq, "!=": ne, ">=": ge, ">": gt}


def _number(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return number if number.is_finite() else None


@dataclass(frozen=True)
class SecurityInput:
    close: Decimal | None = None
    trading_status: str = "unknown"
    industry: str | None = None
    industry_state: str = "unknown"
    stock_state: str = "unknown"
    signals: Mapping[str, dict] = field(default_factory=dict)
    upper_limit: Decimal | None = None
    lower_limit: Decimal | None = None
    features: Mapping[str, object] = field(default_factory=dict)
    feature_observations: Mapping[str, dict] = field(default_factory=dict)


@dataclass(frozen=True)
class DecisionData:
    as_of: str
    session: str
    snapshot_id: str
    securities: Mapping[str, SecurityInput]
    market_state: str = "unknown"


@dataclass(frozen=True)
class PlanReservation:
    symbol: str
    remaining: Decimal
    quantity: int = 0
    broker_offset: Decimal = ZERO
    side: str = "BUY"
    stop_price: Decimal | None = None

    def __post_init__(self):
        object.__setattr__(self, "remaining", Decimal(str(self.remaining)))
        object.__setattr__(self, "broker_offset", Decimal(str(self.broker_offset)))
        if not ZERO <= self.broker_offset <= self.remaining or self.quantity < 0:
            raise ValueError("计划预留金额、已扣除冻结款与股数无效")


@dataclass(frozen=True)
class DecisionRules:
    simulated: bool = False
    strategy_versions: tuple[str, ...] = ()
    reservations: tuple[PlanReservation, ...] = ()
    execution: ExecutionRules = field(default_factory=ExecutionRules)
    allow_price_only: bool = False
    drawdown_basis: Mapping = field(default_factory=dict)
    subjective_plans: Mapping = field(default_factory=dict)

    def __post_init__(self):
        if self.allow_price_only and not (self.simulated and self.strategy_versions):
            raise ValueError("仅显式指定策略版本的模拟裁决可使用量价口径")


@dataclass(frozen=True)
class TradingPlan:
    book_id: str
    symbol: str
    as_of: str
    session: str
    snapshot_id: str
    account_snapshot_id: str
    budget_id: str | None
    dossier_version: str | None
    strategy_version: str | None
    simulated: bool
    market_state: str
    industry: str | None
    industry_state: str
    stock_state: str
    research: dict
    account_constraints: dict
    reasons: dict
    candidates: tuple[dict, ...]
    action: str
    quantity: int
    current_quantity: int
    target_quantity: int
    target_fraction: Decimal | None
    sellable_quantity: int | None
    allowed_directions: tuple[str, ...]
    limit_price: Decimal | None
    cash_reserved: Decimal
    estimated_fees: Decimal
    execution_window: dict
    valid_until: str
    execution_conditions: tuple[str, ...]
    cancel_conditions: tuple[str, ...]
    exit_conditions: tuple[str, ...]
    if_unfilled: str
    intraday_actions: tuple[str, ...]
    execution_parameters: ExecutionRules
    subjective_plan: dict | None = None
    market_as_of: str | None = None
    account_known_at: str | None = None
    effective_at: str | None = None
    trigger_reason: str = "计划生成"
    trigger_effective_at: str | None = None
    comparison: dict = field(default_factory=dict)
    confirmation_status: str = "PENDING"
    decision_rules_version: str = DECISION_RULES_VERSION
    execution_rules_version: str = EXECUTION_RULES_VERSION

    def as_dict(self):
        return json.loads(json_text(asdict(self)))

    def execution_intent(self, plan_id) -> ExecutionIntent | None:
        return execution_intent(self.as_dict(), plan_id)


def execution_intent(plan: Mapping, plan_id=None) -> ExecutionIntent | None:
    """Create the frozen next-open intent from either a plan or its persisted payload."""
    if plan["action"] not in ("BUY", "SELL") or plan["quantity"] <= 0:
        return None
    return ExecutionIntent(
        plan_id or plan["plan_id"], plan["symbol"], plan["action"], plan["quantity"],
        plan["as_of"], _number(plan["limit_price"]),
        _number(plan["cash_reserved"]) if plan["action"] == "BUY" else None,
    )


def valuation(account, securities):
    holdings = defaultdict(int)
    for lot in account.lots:
        holdings[lot.symbol] += lot.quantity
    marked_shares = holdings.copy()
    cash_receivable = ZERO
    for receivable in account.receivables:
        marked_shares[receivable.symbol] += receivable.quantity
        cash_receivable += receivable.amount
    priced = {}
    unpriced = []
    for symbol, shares in sorted(marked_shares.items()):
        if not shares:
            continue
        close = _number(securities.get(symbol, SecurityInput()).close)
        if close is None or close <= ZERO:
            unpriced.append(symbol)
        else:
            priced[symbol] = close * shares
    nav = None if unpriced else account.cash + cash_receivable + sum(priced.values(), ZERO)
    return holdings, marked_shares, priced, nav, unpriced


def uncommitted_cash(account, budget, committed):
    """Cash available after the local reserve and commitments net of broker freezing."""
    if account.available_cash is None or budget is None:
        return None
    return max(ZERO, min(account.cash, account.available_cash) - budget.cash_reserve - account.unpaid_outflows - committed)


@dataclass
class _Capacity:
    budget: RiskBudget | None
    nav: Decimal | None
    cash: Decimal
    committed: Decimal
    current: dict
    total: Decimal
    industry: dict
    unknown_industry: Decimal
    budget_reasons: list

    @classmethod
    def read(cls, data, account, budget, priced, nav, rules):
        current = defaultdict(Decimal, priced)
        sell_reserved = defaultdict(int)
        committed = ZERO
        for reservation in rules.reservations:
            if reservation.side == "SELL":
                sell_reserved[reservation.symbol] += reservation.quantity
                continue
            committed += reservation.remaining - reservation.broker_offset
            current[reservation.symbol] += reservation.remaining
        industry = defaultdict(Decimal)
        for symbol, value in current.items():
            industry[data.securities.get(symbol, SecurityInput()).industry] += value

        budget_reasons = []
        checks = [
            (account.available_cash is None, "AVAILABLE_CASH_UNKNOWN"),
            (nav is None or nav <= ZERO, "ACCOUNT_VALUE_UNKNOWN"),
            (budget is None, "RISK_BUDGET_MISSING"),
        ]
        if budget:
            if instant(budget.effective_at) > instant(data.as_of) or instant(budget.known_at) > instant(data.as_of):
                checks.append((True, "RISK_BUDGET_NOT_EFFECTIVE"))
            close = session_time(data.session, 15)
            for cutoff, reason in [(budget.expires_at, "RISK_BUDGET_EXPIRES"),
                                   (budget.funds_needed_at, "FUNDS_NEEDED")]:
                checks.append((cutoff is not None and instant(cutoff) <= close, reason))
        budget_reasons.extend(reason for condition, reason in checks if condition)
        cash = ZERO
        if not budget_reasons:
            cash = uncommitted_cash(account, budget, committed)
        return cls(budget, nav, cash, committed, current, sum(current.values(), ZERO),
                   industry, industry[None], budget_reasons), sell_reserved

    def limits(self, symbol, security):
        reasons = list(self.budget_reasons)
        if self.budget:
            for name in self.budget.pause_conditions:
                observed = security.features.get(name)
                if observed is not False:
                    status = "TRIGGERED" if observed is True else "UNKNOWN"
                    reasons.append(f"PAUSE_{status}:{name}")
        if reasons:
            return ZERO, ZERO, ZERO, reasons
        budget = self.budget
        symbol_limit = self.nav * budget.max_symbol_exposure
        total_headroom = self.nav * budget.max_total_exposure - self.total
        industry_headroom = self.nav * budget.max_industry_exposure
        if security.industry is not None:
            industry_headroom -= self.industry[security.industry] + self.unknown_industry
        elif budget.max_industry_exposure < ONE:
            industry_headroom = ZERO
            reasons.append("INDUSTRY_UNKNOWN")
        if total_headroom <= ZERO:
            reasons.append("TOTAL_EXPOSURE_LIMIT")
        if industry_headroom <= ZERO:
            reasons.append("INDUSTRY_EXPOSURE_LIMIT")
        if symbol_limit <= self.current[symbol]:
            reasons.append("SYMBOL_EXPOSURE_LIMIT")
        if self.cash <= ZERO:
            reasons.append("CASH_RESERVE_OR_COMMITMENTS")
        headroom = max(ZERO, min(total_headroom, industry_headroom, symbol_limit - self.current[symbol]))
        return symbol_limit, headroom, self.cash, reasons

    def reserve(self, symbol, industry, gross, gross_and_fees):
        self.current[symbol] += gross
        self.industry[industry] += gross
        if industry is None:
            self.unknown_industry += gross
        self.total += gross
        self.cash -= gross_and_fees


def _trigger_state(trigger, features):
    name = trigger.get("feature") or trigger.get("id")
    if not isinstance(name, str):
        return None
    actual = features.get(name)
    operation = trigger.get("operator")
    if operation is None:
        return actual if isinstance(actual, bool) else None
    if not isinstance(operation, str):
        return None
    comparator = _COMPARISONS.get(operation)
    expected = trigger.get("threshold")
    if comparator and actual is not None and expected is not None:
        observed_number, expected_number = _number(actual), _number(expected)
        if observed_number is not None and expected_number is not None:
            return comparator(observed_number, expected_number)
        if operation in {"==", "!="}:
            return comparator(actual, expected)
    return None


def _research(dossier, as_of, security):
    if dossier is None or dossier.get("review_status") != "published":
        return {"status": "missing"}, ["DOSSIER_MISSING"], False
    cutoff = instant(as_of)
    if any(dossier.get(key) and instant(dossier[key]) > cutoff for key in ("effective_at", "published_at", "as_of")):
        return {"status": "not_effective"}, ["DOSSIER_NOT_EFFECTIVE"], False
    result = {"version": dossier["version"], "valid_until": dossier.get("valid_until")}
    if dossier.get("valid_until") and instant(dossier["valid_until"]) <= cutoff:
        return {**result, "status": "expired"}, ["DOSSIER_EXPIRED"], False

    gate = dossier.get("fundamental_gate", "unknown")
    thesis = dossier.get("thesis_status", "unknown")
    reasons = []
    if gate != "pass":
        reasons.append(f"FUNDAMENTAL_{gate.upper()}")
    if thesis != "intact":
        reasons.append(f"THESIS_{thesis.upper()}")
    exit_required = thesis == "broken"
    triggers = []
    for trigger in dossier.get("invalidation_triggers", ()):
        status = _trigger_state(trigger, security.features)
        name = trigger.get("id", trigger.get("feature", "unnamed"))
        effect = trigger.get("effect")
        trace = {"id": name, "status": status, "effect": effect, "evidence_refs": trigger.get("evidence_refs", ())}
        feature = trigger.get("feature") or trigger.get("id")
        if isinstance(feature, str) and feature in security.feature_observations:
            trace["observation"] = security.feature_observations[feature]
        triggers.append(trace)
        if effect in ("block_new_risk", "pause", "pause_strategy", "risk_exit", "exit"):
            if status is None:
                reasons.append(f"TRIGGER_UNKNOWN:{name}")
            elif status:
                reasons.append(f"TRIGGER_FIRED:{name}")
                exit_required |= effect in ("risk_exit", "exit")
    result.update(status="active", fundamental_gate=gate, thesis_status=thesis, triggers=triggers,
                  constraint_basis=dossier.get("constraint_basis", {}), reviewer=dossier.get("reviewer"),
                  evidence_refs=dossier.get("evidence_refs", ()), gaps=dossier.get("gaps", ()),
                  strategy_whitelist=dossier.get("strategy_whitelist", ()))
    return result, reasons, exit_required


def _strategy_options(entries, symbol, data, security, research, rules):
    paused = any(trigger["status"] is True and trigger["effect"] in ("pause", "pause_strategy")
                 for trigger in research.get("triggers", ()))
    options = []
    for entry in entries:
        strategy = entry["strategy"]
        version = strategy["version"]
        family = entry.get("protocol", {}).get("family")
        scope = entry.get("scope", strategy.get("scope", {}))
        registered = entry.get("production_eligible", False)
        simulated = (rules.simulated and version in rules.strategy_versions
                     and entry.get("simulation_eligible", False))
        exclusions = []
        if not (registered or simulated):
            exclusions.append("STRATEGY_NOT_ADMITTED")
        elif rules.strategy_versions and version not in rules.strategy_versions:
            exclusions.append("STRATEGY_NOT_REQUESTED")
        if entry.get("status") in ("suspended", "retired"):
            exclusions.append("STRATEGY_UNAVAILABLE")
        if paused:
            exclusions.append("STRATEGY_PAUSED_BY_RESEARCH")
        if symbol not in scope.get("symbols", ()):
            exclusions.append("SECURITY_OUT_OF_SCOPE")
        if not rules.allow_price_only and (research["status"] != "active" or not (
            {version, family} & set(research.get("strategy_whitelist", ()))
        )):
            exclusions.append("STRATEGY_NOT_WHITELISTED")
        for key, state in (("market_states", data.market_state), ("industry_states", security.industry_state),
                           ("stock_states", security.stock_state)):
            if key in scope and state not in scope[key]:
                exclusions.append(f"{key.upper()}_OUT_OF_SCOPE")
        signal = security.signals.get(version, {}) if registered or simulated else {}
        fraction = _number(signal.get("target_fraction"))
        if signal.get("status") != "ready" or fraction is None or not ZERO <= fraction <= ONE:
            fraction = None
        acceptance = entry.get("acceptance", {}).get("independent_run") or {}
        options.append({
            "strategy_version": version, "family": family, "registry_status": entry["status"],
            "entry_rule": strategy.get("entry"), "priority": strategy.get("decision_priority", 100), "simulation_only": not registered,
            "risk": strategy.get("risk"), "exit_rule": strategy.get("exit"),
            "protocol_version": entry.get("protocol", {}).get("version"),
            "acceptance_run_id": acceptance.get("run_id"), "evidence_ref": acceptance.get("evidence_ref"),
            "publication": entry.get("publication"), "signal_status": signal.get("status", "missing"),
            "signal_missing": signal.get("missing", ()), "signal": signal.get("signal"), "target_fraction": fraction,
            "applicability_reasons": exclusions,
        })
    return sorted(options, key=lambda entry: (entry["priority"], entry["strategy_version"]))


def _directions(security, close, known_sellable, shares, account, symbol, session, rules):
    reasons = []
    if not supports_security(symbol, session):
        reasons.append("SECURITY_OUT_OF_EXECUTION_SCOPE")
    if security.trading_status == "suspended":
        reasons.append("SUSPENDED_AT_CUTOFF")
    elif security.trading_status != "trading":
        reasons.append("TRADING_STATUS_UNKNOWN")
    if close is None or close <= ZERO:
        reasons.append("CLOSE_UNAVAILABLE")
    if reasons:
        return (), reasons
    allowed = ["BUY"]
    legal_shares = sellable_order_quantity(symbol, session, known_sellable or 0, account.lots, rules.execution)
    if legal_shares:
        allowed.append("SELL")
        if legal_shares < shares:
            reasons.append("SELLABLE_QUANTITY_LIMITED")
    elif shares:
        reasons.append("SELLABLE_QUANTITY_UNKNOWN" if known_sellable is None else "NO_LEGAL_SELLABLE_QUANTITY")
    upper, lower = _number(security.upper_limit), _number(security.lower_limit)
    if upper is not None and close >= upper:
        reasons.append("UPPER_LIMIT_AT_CUTOFF")
    if lower is not None and close <= lower:
        reasons.append("LOWER_LIMIT_AT_CUTOFF")
    # Exchange bands and order queues are checked against the target session's opening quote.
    reasons.append("CONFIRM_OPENING_STATUS_AND_PRICE_BANDS")
    return tuple(allowed), reasons


def _order(symbol, data, account, rules, security, current, marked, sellable, directions, fraction,
           symbol_limit, headroom, cash, p2, total_share_cap=None, step=None):
    close = _number(security.close)
    if fraction == ZERO and current:
        if "SELL" not in directions:
            return "WATCH", 0, 0, ZERO, ["SELL_BLOCKED_P0"]
        quantity = sellable_order_quantity(symbol, data.session, sellable, account.lots, rules.execution)
        fee = estimate_fees(symbol, data.session, "SELL", close, quantity, rules.execution)
        return "SELL", quantity, 0, fee, ["FLAT_TARGET"]
    if fraction == ZERO:
        return "HOLD", 0, current, ZERO, ["FLAT_TARGET"]
    if "BUY" not in directions:
        return "WATCH", 0, current, ZERO, ["BUY_BLOCKED_P0"]
    if not symbol_limit or not headroom or not cash:
        return "WATCH", 0, current, ZERO, ["BUY_BLOCKED_P1"]
    if p2:
        return "WATCH", 0, current, ZERO, ["BUY_BLOCKED_P2"]
    target = int(symbol_limit * fraction / close)
    if total_share_cap is not None:
        target = min(total_share_cap, target)
    if step is not None:
        if target - marked < step:
            return "WATCH", 0, current, ZERO, ["额度不足一个完整步长，不能补到上限"]
        target = marked + step
    if target <= marked:
        return "HOLD", 0, current, ZERO, ["TARGET_ALREADY_MET"]
    # The open may be dearer than the close. The reservation also caps the actual
    # opening notional so a price change cannot put the account above its P1 limits.
    max_gross = min(headroom, close * (target - marked))
    quantity = affordable_quantity(symbol, data.session, close, int(max_gross / close),
                                   min(cash, headroom), rules.execution)
    if step is not None and quantity != step:
        return "WATCH", 0, current, ZERO, ["现金、预算或交易单位不足一个完整步长"]
    if not quantity:
        return "WATCH", 0, current, ZERO, ["SHARED_CASH_OR_RISK_BELOW_MINIMUM_ORDER"]
    fee = estimate_fees(symbol, data.session, "BUY", close, quantity, rules.execution)
    return "BUY", quantity, current + quantity, fee, ["BUY_WITHIN_SHARED_LIMITS"]


def decide(data: DecisionData, account: AccountSnapshot, budget: RiskBudget | None,
           dossier: Mapping[str, dict | None], registry: Mapping[str, Sequence[dict]],
           rules: DecisionRules = DecisionRules(), *, allocate_shared=True, require_buy_confirmation=False, buy_symbols=None) -> tuple[TradingPlan, ...]:
    """Arbitrate one account's frozen inputs without storage, network, or wall-clock access."""
    if instant(account.effective_at) > instant(data.as_of) or instant(account.known_at) > instant(data.as_of):
        raise ValueError("账户快照晚于裁决截止时点")
    cutoff = utc_timestamp(data.as_of)
    session = date.fromisoformat(str(data.session)).isoformat()
    if session_time(session, 15) <= instant(cutoff):
        raise ValueError("计划时段须晚于裁决交易日")
    holdings, marked_shares, priced, nav, unpriced = valuation(account, data.securities)
    capacity, sell_reserved = _Capacity.read(data, account, budget, priced, nav, rules)
    candidates = {}
    for symbol, security in data.securities.items():
        research, thesis_reasons, thesis_exit = _research(dossier.get(symbol), cutoff, security)
        options = _strategy_options(registry.get(symbol, ()), symbol, data, security, research, rules)
        subjective = rules.subjective_plans.get(symbol)
        if subjective:
            pending = sum(r.quantity for r in rules.reservations if r.symbol == symbol and r.side == "BUY")
            option = subjective_option(subjective, options, security, research, session, cutoff, nav, pending, _trigger_state)
            if option.get("quantity_mode") == "add_step" and any(
                r.symbol == symbol and (r.side == "SELL" or r.remaining and not r.quantity)
                for r in rules.reservations
            ):
                option["entry_reasons"].append("本票仍有预留或未决委托，先核对回报")
            options.insert(0, option)
            thesis_reasons.extend(option["hard_conditions"])
        priorities = [option["priority"] for option in options
                      if not option["applicability_reasons"] and option["target_fraction"] is not None]
        candidates[symbol] = (min(priorities, default=float("inf")), research, thesis_reasons, thesis_exit, options)

    terms_by_symbol = {symbol: (dossier.get(symbol) or {}) if result[1]["status"] == "active" else {}
                       for symbol, result in candidates.items()}
    stops = {symbol: stop_price(terms_by_symbol[symbol],
                               next((o for o in result[-1] if o.get("subjective_version") or not o["applicability_reasons"]), {}))
             for symbol, result in candidates.items()}
    drawdown = DrawdownCapacity.from_inputs(data, budget, marked_shares, stops, rules)
    plans = []
    for symbol in sorted(candidates, key=lambda symbol: (candidates[symbol][0], symbol)):
        _, research, p2, thesis_exit, options = candidates[symbol]
        security = data.securities[symbol]
        close = _number(security.close)
        current = holdings[symbol]
        sellable = account.known_sellable(symbol, session)
        if sellable is not None:
            sellable = max(0, sellable - sell_reserved[symbol])
        directions, p0 = _directions(security, close, sellable, current, account, symbol, session, rules)
        symbol_limit, headroom, cash, p1 = capacity.limits(symbol, security)
        buy_restrictions = p2
        if rules.allow_price_only and symbol not in rules.subjective_plans:
            buy_restrictions = [reason for reason in p2 if reason in {"FUNDAMENTAL_FAIL", "THESIS_BROKEN"}
                                or reason.startswith("TRIGGER_FIRED:")]
            p2 = [*p2, "PRICE_ONLY_SIMULATION"]
        followups = security.features.get("followups", [])
        blockers = [item["reason"] for item in followups if item["kind"] != "question"]
        if security.features.get("tracking_stopped"):
            blockers.append("已停止方案跟踪")
        if buy_symbols is not None and symbol not in buy_symbols:
            blockers.append("未选入本次组合")
        buy_restrictions = [*buy_restrictions, *blockers]
        p2 = [*p2, *blockers]
        account_constraints = {
            "cash": account.cash, "broker_available_cash": account.available_cash,
            "cash_reserve": budget.cash_reserve if budget else None,
            "unpaid_outflows": account.unpaid_outflows,
            "reserve_total": budget.cash_reserve + account.unpaid_outflows if budget else None,
            "scheduled_outflows": [asdict(o) for o in budget.scheduled_outflows] if budget else [],
            "max_drawdown_amount": budget.max_drawdown_amount if budget else None,
            "max_drawdown_fraction": budget.max_drawdown_fraction if budget else None,
            "monthly_contribution": budget.monthly_contribution if budget else None,
            "existing_reservations_net_of_broker": capacity.committed, "cash_available_to_allocate": cash,
            "account_value": nav, "unpriced_holdings": unpriced, "existing_position_value": priced.get(symbol),
            "total_reserved_and_position_value": capacity.total,
            "symbol_value_limit": symbol_limit if budget else None, "value_available_to_allocate": headroom,
            "max_total_exposure": budget.max_total_exposure if budget else None,
            "max_symbol_exposure": budget.max_symbol_exposure if budget else None,
            "max_industry_exposure": budget.max_industry_exposure if budget else None,
            "funds_needed_at": budget.funds_needed_at if budget else None,
            "budget_expires_at": budget.expires_at if budget else None,
            "pause_conditions": budget.pause_conditions if budget else None,
        }
        action, quantity, target, fee, allocation_reason = "WATCH", 0, current, ZERO, "NO_FEASIBLE_STRATEGY"
        chosen = None
        target_fraction = None
        risk_target = 0 if thesis_exit and current else None

        remaining_exit = security.features.get("remaining_exit", 0)
        cancelled_version = security.features.get("cancelled_exit_version")
        if security.features.get("tracking_stopped") or (cancelled_version and cancelled_version == research.get("version")):
            risk_target = None
        subjective = rules.subjective_plans.get(symbol)
        manual = options[0] if subjective else {}
        manual_exit = manual.get("risk_exits", [])
        if (manual_exit and current and
                security.features.get("cancelled_subjective_version") != manual["subjective_version"]):
            risk_target = 0
        # A one-off reduction must never fall through to the old buy-to-cap path.
        reduction = manual.get("quantity_mode") in {"reduce_step", "reduce_to_cap"}
        manual_target = None
        if manual.get("quantity_mode") == "reduce_step" and current < manual["step_shares"]:
            manual["entry_reasons"].append("持股少于减持步长，不能擅自改为清仓")
        if (reduction and not manual["entry_reasons"] and not manual["applicability_reasons"]
                and not security.features.get("tracking_stopped")
                and security.features.get("cancelled_subjective_version") != manual["subjective_version"]):
            manual_target = (min(current, manual["total_share_cap"]) if manual["quantity_mode"] == "reduce_to_cap"
                             else max(0, current - manual["step_shares"]))
        carry_reduction = security.features.get("remaining_adjustment") and risk_target is None
        if remaining_exit and current and risk_target is None:
            risk_target = max(0, current - remaining_exit)
        use_reduction = manual_target is not None and risk_target is None
        if use_reduction:
            risk_target = manual_target
        if use_reduction or carry_reduction:
            if carry_reduction or any(r.symbol == symbol and (r.quantity or r.remaining) for r in rules.reservations):
                directions = ()
                p0.append("减仓回报或未决委托待核对，不重复调整")

        if risk_target is not None:
            target = risk_target
            maximum = min(current - risk_target, sellable or 0)
            if "SELL" in directions and "LOWER_LIMIT_AT_CUTOFF" not in p0:
                quantity = sellable_order_quantity(symbol, session, maximum, account.lots, rules.execution)
            if target == current and use_reduction:
                action, allocation_reason = "HOLD", "现有股数未超过防守上限，不反向补仓"
            elif quantity:
                action = "SELL"
                fee = estimate_fees(symbol, session, "SELL", close, quantity, rules.execution)
                allocation_reason = "RISK_EXIT" if current - quantity <= risk_target else "PARTIAL_RISK_EXIT"
            else:
                action, allocation_reason = "RISK_EXIT_PENDING", "RISK_EXIT_BLOCKED_P0"

        p3 = []
        drawdown_reasons = []
        for option in options:
            version = option.get("candidate_id") or option["strategy_version"]
            exclusions = option["applicability_reasons"]
            p3.extend(f"{version}:{reason}" for reason in exclusions)
            option["selection_reasons"] = list(exclusions)
            option["selected"] = False
            if option is manual and reduction:
                option["selected"] = use_reduction
                if use_reduction:
                    option["selection_reasons"].append("按单次减持条款核对目标与可卖股数")
                else:
                    option["selection_reasons"].extend(manual["entry_reasons"] or ["已有风险处置或暂停跟踪"])
                continue
            if option["target_fraction"] is None:
                option["selection_reasons"].append("NO_READY_SIGNAL")
            signal_blocks = entry_blocks(option, p0)
            option["selection_reasons"].extend(signal_blocks)
            if exclusions or signal_blocks or option["target_fraction"] is None:
                continue
            if risk_target is not None:
                option["selection_reasons"].append("PRESET_RISK_EXIT_TAKES_PRIORITY")
            elif chosen is not None:
                option["selection_reasons"].append("LOWER_REGISTERED_PRIORITY")
            else:
                alternative = _order(symbol, data, account, rules, security, current, marked_shares[symbol],
                                     sellable, directions, option.get("allocation_fraction", option["target_fraction"]), symbol_limit,
                                      headroom, cash, buy_restrictions, option.get("total_share_cap"),
                                      option.get("step_shares"))
                option_action, order_size, option_target, order_fee, why = alternative
                if option_action == "BUY" and drawdown.enabled:
                    candidate_stop = stop_price(terms_by_symbol[symbol], option)
                    order_size, drawdown_reasons = drawdown.size(symbol, session, close, candidate_stop,
                                                                  order_size, rules.execution)
                    if option.get("step_shares") and order_size != option["step_shares"]:
                        order_size = 0
                        drawdown_reasons = [*drawdown_reasons, "回撤预算不足一个完整步长"]
                    if not order_size:
                        option["selection_reasons"].extend(["BUY_BLOCKED_P1", *drawdown_reasons])
                        continue
                    order_fee = estimate_fees(symbol, session, "BUY", close, order_size, rules.execution)
                if option_action == "BUY" and option.get("quantity_mode") == "add_step":
                    # Both caps apply after fees, including when the gross exposure exactly fits.
                    fraction = Decimal(str(subjective["terms"].get("target_fraction") or 1))
                    if close * (marked_shares[symbol] + order_size) > (nav - order_fee) * fraction:
                        why = ["扣费后持仓比例超过预案上限，不能缩短步长"]
                        option_action = "WATCH"
                if require_buy_confirmation and option_action == "BUY":
                    option["selection_reasons"].append("AWAITING_USER_CONFIRMATION")
                    allocation_reason = "AWAITING_USER_CONFIRMATION"
                    continue
                option["selection_reasons"].extend(why)
                if option_action == "WATCH":
                    continue
                action, quantity, target, fee = option_action, order_size, option_target, order_fee
                if action == "HOLD":
                    target = current
                chosen, target_fraction = version, option["target_fraction"]
                option["selected"] = True
                allocation_reason = why[0]
        if drawdown.enabled and nav is None:
            drawdown_reasons = list(drawdown.gaps)
        p1.extend(drawdown_reasons)
        if chosen is None and risk_target is None and options:
            exclusions = [reason for option in options for reason in option["selection_reasons"]]
            allocation_reason = next((reason for reason in exclusions if reason.startswith("BUY_BLOCKED")
                                      or reason == "SHARED_CASH_OR_RISK_BELOW_MINIMUM_ORDER"), allocation_reason)
            if manual.get("quantity_mode") and manual["selection_reasons"]:
                allocation_reason = manual["selection_reasons"][0]

        capacity_before = capacity.current[symbol]
        industry_before = capacity.industry[security.industry]
        reserved = ZERO
        if action == "BUY":
            gross = close * quantity
            reserved = gross + fee
            if allocate_shared:
                capacity.reserve(symbol, security.industry, gross, reserved)
            target = current + quantity

        gross = close * quantity if close and action == "BUY" else ZERO
        symbol_after = capacity_before + gross
        industry_after = industry_before + gross if security.industry else None
        # A cash or research restriction can prevent selection while the registered terms remain readable.
        strategy = next((o for o in options if o["selected"]), None)
        if strategy is None:
            strategy = next((o for o in options if not o["applicability_reasons"]), options[0] if options else {})
        risk = strategy.get("risk") or {}
        terms = dossier.get(symbol) or {}
        if research["status"] != "active":
            terms = {}
        stop = stop_price(terms, manual or strategy)
        distance = max(ZERO, close - stop) if close and stop and stop > ZERO else None
        loss = distance * (marked_shares[symbol] + (quantity if action == "BUY" else 0)) if distance is not None else None
        buy_size = quantity if action == "BUY" else 0
        risk_view = drawdown.view(close, stop, buy_size, fee if buy_size else ZERO, drawdown_reasons)
        if buy_size and allocate_shared and drawdown.remaining is not None:
            drawdown.remaining = risk_view["remaining_after"]
        comparison = {
            "drawdown": risk_view,
            "account": {"quantity": quantity if action == "BUY" else 0, "cash_reserved": reserved,
                        "initial_cash": uncommitted_cash(account, budget, capacity.committed), "symbol_value_after": symbol_after if nav else None,
                        "industry_value_after": industry_after if nav else None,
                        "symbol_weight_after": symbol_after / nav if nav else None,
                        "industry_weight_after": industry_after / nav if industry_after is not None and nav else None,
                        "symbol_headroom": nav * budget.max_symbol_exposure - symbol_after if nav and budget else None,
                        "industry_headroom": nav * budget.max_industry_exposure - industry_after - capacity.unknown_industry
                        if industry_after is not None and nav and budget else None},
            "risk": {"stop_price": stop, "loss": loss, "loss_to_nav": loss / nav if nav and loss is not None else None,
                     "stop_distance_ratio": distance / close if distance is not None else None,
                     "mean_absolute_daily_return": security.features.get("daily_variation"),
                     "daily_return_samples": security.features.get("daily_variation_sessions"),
                     "gap": "缺止损价，合并持仓止损损失未知" if distance is None else None},
            "evidence": {"research": research, "followups": followups,
                         "data_date": security.features.get("data_date"), "market_gap": security.features.get("market_gap"),
                         "validation": [{"strategy_version": e["strategy"]["version"],
                                         "historical": e.get("acceptance"), "historical_sample": e.get("historical_sample"),
                                         "scope": e.get("scope"), "forward": e.get("forward_review"),
                                         "coverage_gap": [name for name, missing in (
                                             ("历史独立验收", not (e.get("acceptance") or {}).get("independent_run")),
                                             ("历史成交统计", not e.get("historical_sample")),
                                             ("前向样本", not e.get("forward_review"))) if missing]}
                                        for e in registry.get(symbol, ())]},
            "terms": {"strategy_version": strategy.get("strategy_version"),
                      "trigger": strategy.get("signal"), "entry_rule": strategy.get("entry_rule"), "reference_price": close,
                      "price_range": terms.get("price_range") or (risk.get("price_range") if isinstance(risk, dict) else None),
                      "valid_until": utc_timestamp(session_time(session, 15)),
                      "exit": strategy.get("exit_rule"), "invalidation": research.get("triggers", [])},
            "confirmable": action == "BUY", "blocking_reasons": [] if action == "BUY" else
                [*p0, *p1, *p2, *p3, allocation_reason, *manual.get("entry_reasons", [])],
            "holding_exits": ["预设风险退出", "紧急研究跟进", "手动退出规划"] if current and
                (thesis_exit or research["status"] == "expired") else [],
        }
        if security.features.get("requires_tracking") and action == "BUY":
            comparison.update(confirmable=False, blocking_reasons=["关联预案并升级为方案跟踪后可确认"])
        execution_expiry = utc_timestamp(session_time(session, 15))
        limit = None
        if subjective:
            limit, execution_expiry = describe_subjective(comparison, subjective, manual, current, action, close,
                                                          execution_expiry)
        if use_reduction or carry_reduction:
            comparison["reduction"] = {"desired": current - target, "remaining": current - target - quantity,
                                        "requires_reconciliation": bool(carry_reduction or quantity < current - target)}
            if use_reduction and action == "SELL":
                execution_expiry = min(execution_expiry, utc_timestamp(subjective["terms"]["valid_until"]))
        opening = max(cutoff, utc_timestamp(session_time(session, 9, 30)))
        plans.append(TradingPlan(
            book_id=account.book_id, symbol=symbol, as_of=cutoff, session=session, snapshot_id=data.snapshot_id,
            account_snapshot_id=account.snapshot_id, budget_id=budget.budget_id if budget else None,
            dossier_version=research.get("version"), strategy_version=(strategy.get("strategy_version") if chosen else None), subjective_plan=subjective, simulated=rules.simulated,
            market_state=data.market_state, industry=security.industry, industry_state=security.industry_state,
            stock_state=security.stock_state, research=research, account_constraints=account_constraints,
            reasons={"P0": p0, "P1": p1 or ["RISK_BUDGET_WITHIN_LIMITS"], "P2": p2 or ["RESEARCH_CONSTRAINTS_PASS"],
                     "P3": p3 or (["主观预案已关联"] if subjective else ["STRATEGY_ELIGIBLE"] if options else ["NO_REGISTERED_STRATEGY"]),
                     "P4": list(dict.fromkeys([allocation_reason, *manual_exit, *manual.get("entry_reasons", [])]))}, candidates=tuple(options), action=action, quantity=quantity,
            current_quantity=current, target_quantity=target, target_fraction=target_fraction,
            sellable_quantity=sellable, allowed_directions=directions, limit_price=limit, cash_reserved=reserved,
            estimated_fees=fee, execution_window={"start": opening, "end": opening},
            valid_until=execution_expiry,
            execution_conditions=("TARGET_SESSION_OPEN", "CONFIRM_TRADING_STATUS_PRICE_BANDS_AND_SELLABLE_SHARES",
                                  "LIMIT_TO_ORDER_SHARES_AND_RESERVED_CASH"),
            cancel_conditions=("SUPERSEDED", "SESSION_EXPIRED", "PRESET_RISK_PAUSE"),
            exit_conditions=("PUBLISHED_INVALIDATION", "ACCOUNT_RISK_LIMIT", "FROZEN_STRATEGY_EXIT_SIGNAL"),
            if_unfilled="RECORD_REASON_AND_WAIT_FOR_NEXT_AFTER_CLOSE_DECISION",
            intraday_actions=("CHECK_PRESET_CONDITIONS", "PAUSE_OR_CANCEL", "APPLY_PRESET_RISK_EXIT_IF_EXECUTABLE"),
            execution_parameters=rules.execution, comparison=comparison, account_known_at=account.known_at,
            effective_at=account.effective_at, market_as_of=security.features.get("market_as_of", cutoff),
        ))
    return tuple(plans)

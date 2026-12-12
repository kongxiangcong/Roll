"""Read-only, account-scoped presentation of the decision kernel's frozen reasons."""
from roll.v3.account import AccountLedger
from roll.v3.plan import PlanLedger, _decision_session
from roll.v3.storage import database, instant


# The same word can be present in both a restriction and its opposite. Interpret
# complete reason codes only. Anything new stays visibly unverified.
_REASONS = {
    "RISK_BUDGET_WITHIN_LIMITS": ("pass", "buy", "账户预算在限额内"),
    "RESEARCH_CONSTRAINTS_PASS": ("pass", "buy", "研究约束允许评估新增风险"),
    "STRATEGY_ELIGIBLE": ("pass", "strategy", "存在符合条件的策略"),
    "主观预案已关联": ("pass", "strategy", "主观预案已关联"),
    "CONFIRM_OPENING_STATUS_AND_PRICE_BANDS": ("check", "both", "开盘需复核交易状态与价格限制"),
    "CLOSE_UNAVAILABLE": ("blocked", "both", "收盘价未核实，无法确定买卖条件"),
    "TRADING_STATUS_UNKNOWN": ("blocked", "both", "交易状态未核实，暂停买卖"),
    "SUSPENDED_AT_CUTOFF": ("blocked", "both", "停牌，暂不能交易"),
    "SECURITY_OUT_OF_EXECUTION_SCOPE": ("blocked", "both", "该证券不在执行范围"),
    "SELLABLE_QUANTITY_LIMITED": ("check", "sell", "仅部分持仓可卖"),
    "SELLABLE_QUANTITY_UNKNOWN": ("blocked", "sell", "可卖数量未核实"),
    "NO_LEGAL_SELLABLE_QUANTITY": ("blocked", "sell", "暂无可卖股份"),
    "UPPER_LIMIT_AT_CUTOFF": ("check", "buy", "收盘涨停，需复核买入条件"),
    "LOWER_LIMIT_AT_CUTOFF": ("check", "sell", "收盘跌停，需复核卖出条件"),
    "SELL_BLOCKED_P0": ("blocked", "sell", "交易条件不允许卖出"),
    "BUY_BLOCKED_P0": ("blocked", "buy", "交易条件不允许买入"),
    "BUY_BLOCKED_P1": ("blocked", "buy", "账户约束不允许买入"),
    "BUY_BLOCKED_P2": ("blocked", "buy", "研究约束不允许买入"),
    "RISK_EXIT_BLOCKED_P0": ("blocked", "sell", "风险退出尚不能执行"),
    "RISK_EXIT": ("pass", "sell", "触发既定风险退出"),
    "PARTIAL_RISK_EXIT": ("check", "sell", "风险退出仅能部分执行"),
    "FLAT_TARGET": ("pass", "sell", "策略目标仓位为零"),
    "TARGET_ALREADY_MET": ("na", "buy", "已达到目标仓位"),
    "BUY_WITHIN_SHARED_LIMITS": ("pass", "buy", "买入候选符合组合限额"),
    "减仓回报或未决委托待核对，不重复调整": ("blocked", "sell", "先核对减仓回报或未决委托"),
    "现有股数未超过防守上限，不反向补仓": ("na", "sell", "持仓未超过防守上限，不反向补仓"),
    "NO_REGISTERED_STRATEGY": ("na", "strategy", "暂无已登记策略"),
    "NO_FEASIBLE_STRATEGY": ("na", "strategy", "暂无可用的主动策略"),
    "NO_READY_SIGNAL": ("check", "strategy", "尚无可核实的信号"),
}
_REASONS.update({code: ("blocked", "buy", label) for code, label in {
    "RISK_BUDGET_MISSING": "尚未设置风险预算", "RISK_BUDGET_NOT_EFFECTIVE": "预算尚未生效",
    "RISK_BUDGET_EXPIRES": "预算即将到期", "FUNDS_NEEDED": "资金即将到期使用",
    "AVAILABLE_CASH_UNKNOWN": "可用现金待核实", "ACCOUNT_VALUE_UNKNOWN": "账户净值待核实",
    "INDUSTRY_UNKNOWN": "行业归属待核实", "TOTAL_EXPOSURE_LIMIT": "账户总仓位已达上限",
    "INDUSTRY_EXPOSURE_LIMIT": "行业仓位已达上限", "SYMBOL_EXPOSURE_LIMIT": "单票仓位已达上限",
    "CASH_RESERVE_OR_COMMITMENTS": "预留和已有占用后现金不足",
    "SHARED_CASH_OR_RISK_BELOW_MINIMUM_ORDER": "可分配额度不足最小交易单位",
    "PAUSE_TRIGGERED": "触发暂停条件", "PAUSE_UNKNOWN": "暂停条件待核实",
    "DOSSIER_MISSING": "尚无已发布研究档案", "DOSSIER_EXPIRED": "研究档案已过期",
    "DOSSIER_NOT_EFFECTIVE": "研究档案尚未生效", "FUNDAMENTAL_UNKNOWN": "基本面风险尚未核实",
    "FUNDAMENTAL_FAIL": "基本面风险触发限制", "THESIS_BROKEN": "投资逻辑已证伪",
    "THESIS_UNKNOWN": "投资逻辑待核实", "THESIS_WATCH": "投资逻辑仍需观察",
    "TRIGGER_UNKNOWN": "证伪条件待核实", "TRIGGER_FIRED": "已触发证伪条件",
    "已停止方案跟踪": "已停止方案跟踪", "未选入本次组合": "未选入本次组合",
}.items()})
_REASONS.update({code: ("blocked", "strategy", label) for code, label in {
    "STRATEGY_NOT_ADMITTED": "候选策略未获准入", "STRATEGY_NOT_REQUESTED": "本次未选该策略",
    "STRATEGY_UNAVAILABLE": "该策略已停用", "STRATEGY_PAUSED_BY_RESEARCH": "研究约束暂停该策略",
    "STRATEGY_NOT_WHITELISTED": "研究档案未授权该策略", "SECURITY_OUT_OF_SCOPE": "策略不适用此票",
    "MARKET_STATES_OUT_OF_SCOPE": "市场状态不适用", "INDUSTRY_STATES_OUT_OF_SCOPE": "行业状态不适用",
    "STOCK_STATES_OUT_OF_SCOPE": "个股状态不适用",
}.items()})


def _reason(layer, code):
    key = code
    if layer == "P3" and ":" in code:  # <strategy version>:<exclusion>
        key = code.rsplit(":", 1)[1]
    elif code.partition(":")[0] in {"TRIGGER_UNKNOWN", "TRIGGER_FIRED", "PAUSE_UNKNOWN", "PAUSE_TRIGGERED"}:
        key = code.partition(":")[0]
    status, direction, text = _REASONS.get(key, ("unknown", "unknown", "影响待核实"))
    return dict(code=code, status=status, direction=direction, text=text)


def decision_display(plan):
    """Explain a frozen action without re-running, authorizing or inferring a trade."""
    gates = {layer: [_reason(layer, code) for code in codes]
             for layer, codes in (plan.get("reasons") or {}).items()}
    action = plan.get("action")
    quantity = plan.get("quantity")
    summary = {"BUY": f"买入候选 {quantity} 股", "SELL": f"计划卖出 {quantity} 股",
               "HOLD": "维持现有持仓", "RISK_EXIT_PENDING": "风险退出待执行"}.get(action)
    if action == "BUY" and plan.get("confirmation_status") == "CONFIRMED":
        summary = f"已确认买入计划 {quantity} 股，成交另核"
    if not summary:
        reasons = [item for layer in ("P0", "P1", "P2", "P3", "P4") for item in gates.get(layer, ())]
        why = next((r for r in reasons if r["status"] in {"blocked", "unknown", "na"}), None)
        summary = "观察，" + (why["text"] if why else "暂无主动交易动作")
    return {"gates": gates, "summary": summary}


def display_context(data_dir, book_id, as_of=None):
    """Pending broker orders live independently of current, expired and released plans."""
    cutoff = instant(as_of)
    with database(data_dir) as db:
        try:
            session = _decision_session(cutoff, db)
        except ValueError:  # uncovered exchange calendar
            session = None
        facts = AccountLedger(data_dir, db=db).trade_log(book_id, as_of=cutoff)
        balances = PlanLedger(data_dir, db=db)._reservation_balances(book_id, cutoff, cutoff)
    pending = []
    remaining = {}
    for details, _ in balances:
        remaining[details["plan_id"]] = details["local_remaining_quantity"]
        for order in details["orders"]:
            if order["status"] == "pending" and order["remaining_quantity"]:
                pending.append({**order, **{k: details[k] for k in ("symbol", "plan_id", "session", "side")}})
    return dict(target_session=session, pending_orders=pending, remaining=remaining,
                last_account_fact_at=max((item["known_at"] for item in facts), default=None))


def display_plans(data_dir, plans, *, book_id, as_of=None, preview=False, context=None):
    """Project display metadata into copies, never into the immutable plan payload."""
    cutoff = instant(as_of)
    context = context or display_context(data_dir, book_id, cutoff)
    target = context["target_session"]
    projected = []
    for plan in plans:
        if plan.get("book_id") != book_id:
            raise ValueError("计划不属于当前账本")
        display = decision_display(plan)
        pending = [item for item in context["pending_orders"] if item["symbol"] == plan["symbol"]]
        remaining = context["remaining"].get(plan.get("plan_id"))
        status, next_step = "current", "等待下一次盘后复核"
        if preview:
            status, next_step = "preview", "仅供试算，不改动生效计划或资金"
        elif not target or not plan.get("valid_until") or not plan.get("published_at"):
            status, next_step = "unknown", "计划时效待核实"
        elif instant(plan["published_at"]) > cutoff or plan["session"] > target:
            status, next_step = "future", "尚未生效"
        elif plan["session"] != target or instant(plan["valid_until"]) <= cutoff:
            status, next_step = "expired", "原计划已到期，等待本期复核"
        elif plan.get("confirmation_status") == "PREVIEW" or (
            plan["action"] == "BUY" and plan.get("confirmation_status") != "CONFIRMED"
        ):
            status, next_step = "candidate", "尚未确认，不占用新资金"
        elif plan["action"] in ("BUY", "SELL"):
            if remaining == 0:
                status, next_step = "closed", "本地计划已无剩余额度"
            else:
                next_step = "开盘前复核交易条件，实际成交后回报"
                if remaining is not None and remaining < plan["quantity"]:
                    display["summary"] += f"，本地剩余 {remaining} 股"
        elif plan["action"] == "RISK_EXIT_PENDING":
            next_step = "核实可卖数量与交易状态，保留退出责任"
        elif plan["action"] == "WATCH":
            codes = {item["code"] for gate in display["gates"].values() for item in gate}
            if "CLOSE_UNAVAILABLE" in codes:
                next_step = "待收盘价核实后再判断买卖，公开研究可继续"
            elif "RISK_BUDGET_MISSING" in codes:
                next_step = "可以继续研究。评估加仓前请先设置账户预算"
            elif "AVAILABLE_CASH_UNKNOWN" in codes:
                next_step = "需要新增风险时，先核对账户可用现金"
            elif codes.intersection({"DOSSIER_MISSING", "DOSSIER_EXPIRED"}):
                next_step = "查看研究变化，确认适用条件后再评估新增风险"
        if pending:
            next_step = "先核对券商未决委托，避免重复操作"
        display.update(status=status, current=status == "current", target_session=target,
                       pending_orders=pending, remaining_quantity=remaining, next_step=next_step)
        projected.append({**plan, "display": display})
    return projected

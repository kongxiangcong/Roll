"""Apply a confirmed single-security plan to frozen market and research observations."""
from decimal import Decimal

from roll.v3.market import utc_timestamp
from roll.v3.storage import instant, session_time


def subjective_option(plan, options, security, research, session, cutoff, nav, pending_shares, evaluate):
    terms = plan["terms"]
    close = Decimal(str(security.close)) if security.close is not None else None
    requested = terms.get("strategy_version")
    reasons = []
    referenced = None
    for option in options:
        if option["strategy_version"] == requested:
            referenced = option
            reasons.extend(option["applicability_reasons"])
            if not {requested, option["family"]}.intersection(research.get("strategy_whitelist", ())):
                reasons.append("STRATEGY_NOT_WHITELISTED")
            if option["simulation_only"]:
                reasons.append("STRATEGY_NOT_ADMITTED")
        option["applicability_reasons"].append("当前关联主观预案")
    if requested and referenced is None:
        reasons.append("引用规则未在本票获得准入")
    signal_fraction = referenced["target_fraction"] if referenced else None
    if requested and signal_fraction is None:
        reasons.append("引用规则尚无可用信号")
    facts = {**security.features, "thesis_status": research.get("thesis_status"),
             "fundamental_gate": research.get("fundamental_gate"), "close": close}
    condition = terms["invalidation"]
    state = evaluate({"feature": condition["field"], "operator": condition["operator"],
                      "threshold": condition["value"]}, facts)
    hard_conditions = []
    if state is None:
        hard_conditions.append("预案失效条件待核：" + condition["field"])
    elif state:
        hard_conditions.append("预案失效条件已触发：" + condition["field"])
    exits = []
    if state and condition["action"] == "exit":
        exits.append("预案失效退出")
    if close is not None:
        if close <= Decimal(str(terms["stop_loss"])):
            exits.append("预案硬止损触发")
        if close >= Decimal(str(terms["take_profit"])):
            exits.append("预案止盈触发")
    expired = instant(terms["valid_until"]) <= max(instant(cutoff), session_time(session, 9, 30))
    entry_reasons = list(exits)
    if expired:
        entry_reasons.append("预案已到期或在下次开盘前到期")
    if close is None or not Decimal(str(terms["entry_low"])) <= close <= Decimal(str(terms["entry_high"])):
        entry_reasons.append("盘后参考价不在预案入场闭区间")
    fraction = Decimal(str(terms.get("target_fraction") or 1))
    caps = []
    if terms.get("max_shares") is not None:
        caps.append(int(terms["max_shares"]))
    if nav is not None and close and close > 0:
        caps.append(int(nav * fraction / close))
    cap = max(0, min(caps) - pending_shares) if caps else None
    option = {
        "candidate_id": plan["version"], "subjective_version": plan["version"], "source": "主观预案",
        "validation": "人工设定", "confirmed_by": plan.get("confirmed_by"), "strategy_version": requested,
        "priority": 0, "risk": {"stop_price": terms["stop_loss"]}, "exit_rule": condition,
        "entry_rule": [terms["entry_low"], terms["entry_high"]], "signal": referenced.get("signal") if referenced else "人工设定",
        "allocation_fraction": signal_fraction if requested else Decimal(1),
        "target_fraction": signal_fraction if requested else fraction, "total_share_cap": cap,
        "applicability_reasons": list(dict.fromkeys(reasons)), "hard_conditions": hard_conditions,
        "entry_reasons": entry_reasons, "risk_exits": exits, "expired": expired,
    }
    if mode := terms.get("quantity_mode"):
        option.update(quantity_mode=mode, step_shares=terms.get("step_shares"),
                      adjustment_session=terms["adjustment_session"])
        if terms["adjustment_session"] != session or instant(cutoff) >= session_time(session, 9, 30):
            entry_reasons.append("单次调整不在指定的下一次开盘时段")
        if requested or mode not in {"reduce_step", "reduce_to_cap", "add_step"}:
            entry_reasons.append("单次调整不能使用策略信号或未知数量方式")
        if security.features.get("market_gap") and not security.features.get("adjustment_close_current"):
            entry_reasons.append("缺少最近交易日最终收盘，不能沿用旧价触发调整")
        if security.features.get("adjustment_recorded"):
            entry_reasons.append("该时段已有已登记调整，不能通过换版重复执行")
        if mode == "add_step" and pending_shares:
            entry_reasons.append("本票仍有预留或未决委托，先核对回报")
        if mode != "add_step":
            option["total_share_cap"] = terms.get("max_shares")
            option["target_fraction"] = None
            option["allocation_fraction"] = None
    return option


def entry_blocks(option, p0):
    if not option.get("subjective_version"):
        return []
    if option["target_fraction"] == 0:
        return ["SELL_BLOCKED_P0"] if "LOWER_LIMIT_AT_CUTOFF" in p0 else []
    reasons = list(option["entry_reasons"])
    if "UPPER_LIMIT_AT_CUTOFF" in p0:
        reasons.append("BUY_BLOCKED_P0")
    return reasons


def describe_subjective(comparison, subjective, manual, current, action, close, execution_expiry):
    """Present the same evaluated terms with their author and execution lifetime."""
    confirmed = subjective["terms"]
    comparison["terms"].update(price_range=[confirmed["entry_low"], confirmed["entry_high"]],
                               valid_until=confirmed["valid_until"], invalidation=confirmed["invalidation"],
                               stop_loss=confirmed["stop_loss"], take_profit=confirmed["take_profit"])
    if manual.get("quantity_mode"):
        comparison["terms"].update({k: confirmed.get(k) for k in
                                    ("quantity_mode", "step_shares", "adjustment_session", "max_shares")})
    if manual["risk_exits"] or manual["expired"] or manual["hard_conditions"]:
        comparison["holding_exits"] = ["预设风险退出", "紧急研究跟进", "手动退出规划"] if current else []
    comparison["evidence"]["validation"].insert(0, {"source": "主观预案", "validation": "人工设定",
        "subjective_version": subjective["version"], "confirmed_by": subjective.get("confirmed_by")})
    if action == "BUY":
        return close, min(execution_expiry, utc_timestamp(confirmed["valid_until"]))
    return None, execution_expiry

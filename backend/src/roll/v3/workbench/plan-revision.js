import { el } from "./market-view.js";

const reasonLabels = {
  RISK_BUDGET_WITHIN_LIMITS: "账户预算在限额内",
  THESIS_WATCH: "投资逻辑仍需观察",
  "TRIGGER_UNKNOWN:operating-cash-flow-nonpositive": "经营现金流证伪条件尚待核实",
  STRATEGY_NOT_ADMITTED: "策略未获主动决策准入",
  STRATEGY_NOT_WHITELISTED: "策略未列入白名单",
  NO_FEASIBLE_STRATEGY: "暂无可执行策略",
  CONFIRM_OPENING_STATUS_AND_PRICE_BANDS: "开盘时需确认交易状态与涨跌停限制",
};
export function reasonLabel(code) {
  const [version, reason] = code.split(":");
  return reasonLabels[code] || (reasonLabels[reason] ? `${version} · ${reasonLabels[reason]}` : code);
}

const fields = {
  fundamental_gate: "基本面门禁", thesis_status: "投资逻辑状态", strategy_whitelist: "策略白名单",
  invalidation_triggers: "证伪条款", valid_until: "档案有效期", cash_reserve: "现金预留",
  max_symbol_exposure: "单票仓位上限", max_total_exposure: "账户仓位上限", max_industry_exposure: "行业仓位上限",
  max_drawdown_amount: "回撤金额上限", max_drawdown_fraction: "回撤比例上限",
  scheduled_outflows: "刚性支出", monthly_contribution: "月度新增资金参考",
  entry_low: "入场下限", entry_high: "入场上限", max_shares: "总股数上限", target_fraction: "目标持仓比例",
  stop_loss: "硬止损", take_profit: "止盈", invalidation: "失效条件", strategy_version: "引用规则版本",
  loss: "合并止损损失", peak: "净值峰值", used: "已用回撤", remaining: "剩余回撤额度",
  holding_losses: "各票持仓损失", pending_loss: "未结买入损失", candidate_loss: "新增止损损失",
  estimated_fees: "预计费用", limit: "回撤限额", stop_price: "止损价",
  funds_needed_at: "资金使用期限", budget_expires_at: "预算有效期", pause_conditions: "预算暂停条件",
};
const status = { active: "生效", resolved: "已关闭", absent: "未登记" };
function valueText(value) {
  if (value == null) return "未记录";
  if (Array.isArray(value)) return value.map(valueText).join("、") || "无";
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}

function replayButton(api, side, label) {
  const report = el("div", { role: "status" });
  const run = el("button", { class: "btn btn-sm", type: "button", onclick: async () => {
    run.disabled = true;
    try {
      const result = await api("/api/plans/" + encodeURIComponent(side.plan_id) + "/replay");
      const plan = result.recomputed;
      report.replaceChildren(el("p", {}, `${result.matches ? "复算一致" : "复算差异"} · ${plan.action} · ${plan.quantity} 股 · 占用 ¥${plan.cash_reserved}`),
        el("p", {}, "冻结输入 " + result.decision_input_id),
        ...Object.entries(plan.reasons).map(([level, reasons]) => el("p", {}, level + " · " + reasons.map(reasonLabel).join("、"))));
    } catch (err) { report.textContent = err.message; }
    finally { run.disabled = false; }
  } }, label);
  return el("div", { class: "stack" }, run, report);
}

export function revisionCard(diff, api, followups = []) {
  if (!diff) return null;
  const { previous, current } = diff;
  function row(title, get) {
    return el("tr", {}, el("th", { scope: "row" }, title),
      previous ? el("td", {}, valueText(get(previous))) : null, el("td", {}, valueText(get(current))));
  }
  const research = Object.entries(current.research).map(([key]) => row(fields[key], side => side.research[key]));
  const details = [];
  for (const [key, change] of Object.entries(diff.research_changes)) {
    if (key === "valid_until" && change.previous && change.current) {
      if (Date.parse(change.current) > Date.parse(change.previous)) details.push("有效期后移，延长档案适用时间。");
      if (Date.parse(change.current) < Date.parse(change.previous)) details.push("有效期提前，缩短档案适用时间。");
    }
    for (const [tag, label] of [["added", "新增"], ["removed", "移除"]]) {
      for (const item of change[tag] || []) details.push(fields[key] + label + " · " + valueText(item));
    }
    for (const item of change.modified || []) {
      details.push(fields[key] + "修改 · " + valueText(item.previous) + " → " + valueText(item.current));
    }
  }
  if (previous && !Object.keys(diff.research_changes).length) details.push("研究约束未变");
  for (const [key, change] of Object.entries(diff.budget_changes)) {
    details.push(fields[key] + " · " + valueText(change.previous) + " → " + valueText(change.current));
  }
  for (const [key, change] of Object.entries(diff.term_changes || {})) {
    const name = key === "valid_until" ? "预案有效期" : fields[key] || key;
    details.push(`${name} · ${valueText(change.previous)} → ${valueText(change.current)}`);
  }
  for (const item of diff.condition_changes) {
    const effect = item.kind === "entry_condition" && item.current === "resolved" ? " · 解除该项新增风险限制" : "";
    details.push(item.reason + " · " + status[item.previous] + " → " + status[item.current] + " · " + item.id + effect);
  }
  const card = el("section", { "aria-label": "已落账修订", class: "stack", style: "overflow-wrap:anywhere" },
    el("strong", {}, previous ? "已落账修订" : "已落账首版"),
    el("p", {}, [previous?.plan_id, current.plan_id].filter(Boolean).join(" → ")),
    el("p", {}, "修订 · " + current.trigger_reason + " · 行情截止 " + valueText(current.market_as_of)),
    el("div", { class: "table-wrap" }, el("table", { class: "clean" },
      el("thead", {}, el("tr", {}, el("th", {}, "比较项"), previous ? el("th", {}, "前版") : null, el("th", {}, "本版"))),
      el("tbody", {},
        row("档案版本", s => s.dossier_version), row("来源结果", s => s.source_result_id || "来源缺失"),
        row("账户快照", s => s.account_snapshot_id), row("行情快照", s => s.snapshot_id),
        row("预算版本", s => s.budget_id),
        ...((current.subjective_plan || previous?.subjective_plan) ? [
          row("确认预案版本", s => s.subjective_plan?.version), row("预案确认人", s => s.subjective_plan?.confirmed_by),
          row("预案来源研究", s => s.subjective_plan?.source_result_id), row("预案生效", s => s.subjective_plan?.effective_at),
        ] : []),
        ...research, row("动作", s => s.action), row("股数", s => s.quantity),
        row("计划占用（元）", s => s.cash_reserved), row("合并止损损失（元）", s => s.risk?.loss),
        row("已用账面回撤（元）", s => s.drawdown?.used), row("未结买入损失（元）", s => s.drawdown?.pending_loss),
        row("新增止损损失（元）", s => s.drawdown?.candidate_loss), row("剩余回撤额度（元）", s => s.drawdown?.remaining),
        row("预计费用（元）", s => s.drawdown?.estimated_fees),
        row("允许确认", s => s.confirmable == null ? null : s.confirmable ? "是" : "否"),
        row("确认状态", s => ({ CONFIRMED: "已确认", PREVIEW: "预览，未确认", PENDING: "待定，未确认" })[s.confirmation_status] || s.confirmation_status),
        row("阻断原因", s => s.blocking_reasons.map(reasonLabel)),
        row("裁决依据", s => Object.values(s.reasons || {}).flat().map(reasonLabel)),
        row("行情截止", s => s.market_as_of), row("账户获知", s => s.account_known_at),
        row("账户生效", s => s.effective_at), row("触发生效", s => s.trigger_effective_at || s.published_at)))),
    ...details.map(text => el("p", {}, text)),
    api && previous ? replayButton(api, previous, "复算前版") : null,
    api ? replayButton(api, current, "复算本版") : null);
  if (!followups.length) return card;
  return el("div", { class: "stack" }, card,
    el("section", { "aria-label": "成交后关联研究" }, el("strong", {}, "成交后关联研究"),
      ...followups.map(record => el("p", {}, `${record.source_result_id} · 档案 ${valueText(record.dossier_version)} · 预案 ${valueText(record.subjective_version)} · ${record.recorded_at}`))));

}

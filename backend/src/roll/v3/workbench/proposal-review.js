import { el } from "./market-view.js";

const names = {
  fundamental_gate: "基本面门禁", thesis_status: "投资逻辑状态", strategy_whitelist: "策略白名单",
  invalidation_triggers: "证伪条件", constraint_basis: "约束依据", evidence: "研究来源", valid_until: "有效期",
  max_shares: "总股数上限", entry_low: "入场下限", entry_high: "入场上限", stop_loss: "硬止损价",
  take_profit: "止盈价", target_fraction: "目标持仓比例", invalidation: "失效条件", strategy_version: "规则版本",
  stop_price: "档案止损价", body: "档案正文", version: "版本",
  quantity_mode: "数量方式", step_shares: "单次调整股数", adjustment_session: "单次调整交易日",
};
const changes = { added: "新增", removed: "移除", modified: "修改", unchanged: "维持" };
function valueText(value) {
  if (value == null || value === "") return "待补";
  if (Array.isArray(value)) return value.map(valueText).join("、") || "无";
  if (typeof value === "object") return Object.entries(value).map(([key, v]) => `${names[key] || key} ${valueText(v)}`).join("，");
  return ({ add_step: "只增加一步", reduce_step: "只减少一步", reduce_to_cap: "仅降至上限" })[value] || String(value);
}
export function researchContext(proposal) {
  const { inputs } = proposal;
  return el("section", { class: "stack", "aria-label": "市场环境简报" },
    el("h4", {}, "市场环境简报"),
    ...Object.entries({ market_long: "长期", market_mid: "中期", market_short: "短期" }).map(([key, label]) => {
      const brief = inputs.market[key];
      return el("p", {"data-result-id":brief?.result_id}, label + " · " + (brief ? brief.headline || brief.summary : "缺少截至当时已交付的简报"));
    }),
    el("details", { open: true }, el("summary", {}, "研究假设与发现"),
      ...inputs.hypotheses.map(h => el("div", { class: "stack" },
        el("strong", {}, `${h.proposition} · ${h.effective_status}`),
        ...h.findings.map(f => el("span", {}, `${f.statement} · ${f.evidence_refs.join("、")}`)),
        ...h.gaps.map(gap => el("small", {}, gap))))),
    el("details", {}, el("summary", {}, "研究范围与待补事项"),
      el("p", {}, `依据所属期 ${inputs.as_of.slice(0,10)}`),
      el("p", {}, `基线档案 ${inputs.dossier_version ? "已有" : "未取得"} · 基线预案 ${inputs.subjective_version ? "已有" : "未取得"}`),
      el("p", {}, `计划净占用 ${valueText(inputs.commitments?.net_commitment)} · 可分配现金 ${valueText(inputs.commitments?.cash_available_to_allocate)}`),
      ...(proposal.gaps || []).map(gap => el("p", {}, valueText(gap)))));
}

export function fieldComparison(fields, apply) {
  return el("section", { class: "stack", "aria-label": "逐字段建议" },
    el("h4", {}, "逐字段建议"),
    ...Object.entries({ dossier: "研究档案", subjective: "主观预案" }).map(([group, title]) => el("details", { open: true },
      el("summary", {}, title),
      ...fields[group].map(item => el("div", { class: "stack" },
        el("strong", {}, (names[item.name] || item.name) + " · " + (changes[item.change] || item.change)),
        el("span", {}, `现行 ${valueText(item.current)} → 拟议 ${valueText(item.suggested)}`),
        el("small", {}, [valueText(item.reason), ...(item.evidence_refs || []), ...(item.gaps || [])].join(" · ")),
        apply && item.change !== "unchanged" ? el("div", { class: "actions" },
          el("button", { type: "button", class: "btn btn-sm", onclick: () => apply(group, item.name, item.current) }, "沿用现行" + (names[item.name] || item.name)),
          el("button", { type: "button", class: "btn btn-sm", onclick: () => apply(group, item.name, item.suggested) }, "采用建议" + (names[item.name] || item.name))) : null)))));
}

const pct = value => value == null ? "未知" : (Number(value) * 100).toFixed(2) + "%";
export function impactComparison(preview) {
  const rows = [
    ["方向", p => ({ SELL: "减持", BUY: "增持", HOLD: "不变", WATCH: "观察", RISK_EXIT_PENDING: "待处置" })[p.action]],
    ["原持股数", p => p.current_quantity], ["目标持股数", p => p.target_quantity],
    ["可卖限制后仍待处置", p => p.comparison.reduction?.remaining ?? "—"],
    ["股数", p => p.quantity], ["现金占用（元）", p => p.cash_reserved],
    ["单票仓位", p => pct(p.comparison.account.symbol_weight_after)],
    ["行业仓位", p => pct(p.comparison.account.industry_weight_after)],
    ["剩余回撤额度（元）", p => p.comparison.drawdown?.remaining_after],
    ["新增止损损失（元）", p => p.comparison.drawdown?.candidate_loss],
    ["预计费用（元）", p => p.estimated_fees],
    ["阻断原因", p => p.comparison.blocking_reasons.join("、") || "无"],
  ];
  return el("div", { class: "stack" },
    el("table", { class: "clean" }, el("thead", {}, el("tr", {}, ...["比较项", "现行条款", "拟议条款"].map(v => el("th", {}, v)))),
      el("tbody", {}, ...rows.map(([label, get]) => el("tr", {}, el("th", { scope: "row" }, label),
        ...[preview.before, preview.after].map(p => el("td", {}, p ? valueText(get(p)) : "待补")))))),
    ...(preview.gaps || []).map(gap => el("p", {}, valueText(gap))));
}

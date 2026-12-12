import { planRequest } from "./book.js";
import { el } from "./market-view.js";
import { reasonLabel } from "./plan-revision.js";

export function ruleCandidates(plan) {
  const candidates = plan.candidates.filter(item => item.protocol_version);
  if (!candidates.length) return null;
  return el("section", { class: "stack", "aria-label": plan.symbol + " 规则候选" },
    ...candidates.map(item => el("div", {"data-strategy":item.strategy_version}, "规则策略 · " +
      (item.applicability_reasons.map(reasonLabel).join("、") || "符合本票规则策略适用条件"))));
}

export function trackingControls({ api, watchlist, book, simulated = false, symbol, strategies, refresh, notify }) {
  const stock = watchlist.find(item => item.symbol === symbol);
  const tracked = stock?.tracking_mode === "plan";
  const eligible = strategies.filter(item => item.production_eligible);
  const choose = el("select", { "aria-label": "关联规则策略版本" },
    ...eligible.map(item => el("option", { value: item.strategy.version }, item.strategy.name || item.strategy.title || "已准入规则策略")));
  async function update(mode) {
    try {
      let version;
      if (mode === "plan") {
        version = choose.value;
        const { plans } = await api("/api/plans/compare", { method: "POST", body: planRequest(book, simulated, [symbol]) });
        const plan = plans.find(item => item.symbol === symbol);
        const candidate = plan.candidates.find(item => item.strategy_version === version);
        if (!candidate || candidate.simulation_only) throw Error("尚无适用且已准入的预案");
        if (candidate.applicability_reasons.length) throw Error(candidate.applicability_reasons.map(reasonLabel).join("、"));
        if (!confirm(`关联${choose.selectedOptions[0].text}？触发 ${candidate.signal ?? "待触发"}，风险 ${plan.comparison.risk.gap || plan.comparison.risk.loss}，历史验收${candidate.acceptance_run_id ? "已完成" : "待补"}。`)) return;
        if (!stock) await api("/api/watchlist", { method: "POST", body: { symbol } });
      } else if (!confirm("退回观察将停止每日预案与常规风控复核，待执行退出及未决委托由账户承接。")) return;
      await api(`/api/watchlist/${symbol}/tracking`, { method: "PUT", body: { mode, strategy_version: version } });
      refresh();
    } catch (err) { notify(err.message, true); }
  }

  return el("section", { class: "stack", "aria-label": "本票规则策略资格" },
    tracked && stock.strategy_version ? el("strong", {"data-associated":stock.strategy_version}, "已关联规则策略") : null,
    ...strategies.map(item => el("p", {"data-strategy":item.strategy.version}, `${item.strategy.name || "规则策略"} · ${item.production_eligible ? "本票已准入" : item.simulation_eligible ? "本票未准入，仅供模拟" : "本票不可用"}`)),
    !strategies.length ? el("p", {}, "本票尚无已冻结的规则策略") : null,
    !tracked && eligible.length ? el("label", {}, "关联规则策略版本", choose) : null,
    tracked || eligible.length ? el("button", { type: "button", class: "btn btn-sm",
      onclick: () => update(tracked ? "observe" : "plan") }, tracked ? "退回观察" : "预览并关联方案跟踪") : null);
}

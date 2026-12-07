import { el } from "./market-view.js";

const yuan = value => value == null ? "未知" : "¥" + value;

export function cashBreakdown(account) {
  return el("section", { class: "stack", "aria-label": "可分配现金明细" },
    el("strong", {}, "可分配现金 " + yuan(account.cash_available_to_allocate)),
    el("p", {}, `账户现金 ${yuan(account.cash)} · 券商可用 ${yuan(account.available_cash)} · 常备金 ${yuan(account.risk_budget?.cash_reserve)} · 未付支出 ${yuan(account.unpaid_outflows)} · 合计预留 ${yuan(account.reserve_total)}`),
    el("p", {}, `计划占用 ${yuan(account.remaining_commitment)} · 券商冻结重叠 ${yuan(account.broker_frozen_offset)} · 计划净占用 ${yuan(account.net_commitment)}`),
    ...(account.scheduled_outflows || []).map(item =>
      el("div", {}, `${item.purpose} · ${item.due_date} · 未付 ${yuan(item.remaining)}`)),
    ...(account.cash_contributions || []).map(item =>
      el("div", {}, `实际入金 ${item.effective_at} · ${yuan(item.delta)}`)));
}

export function drawdownBreakdown(risk) {
  if (!risk) return null;
  return el("section", { class: "stack", "aria-label": "回撤试算" },
    el("strong", {}, "账户回撤试算"),
    el("div", {}, `计量起点 ${risk.baseline_at || "未知"} · 调整后峰值 ${yuan(risk.peak)} · 已用回撤 ${yuan(risk.used)} · 限额 ${yuan(risk.limit)}`),
    ...Object.entries(risk.holding_losses || {}).map(([symbol, loss]) =>
      el("div", {}, `${symbol} 已有持仓至硬止损损失 ${yuan(loss)}`)),
    el("div", {}, `未结买入风险占用 ${yuan(risk.pending_loss)} · 候选新增止损损失 ${yuan(risk.candidate_loss)} · 预计费用 ${yuan(risk.estimated_fees)} · 候选买入前剩余额度 ${yuan(risk.remaining)} · 试算后剩余额度 ${yuan(risk.remaining_after)}`),
    ...(risk.blocking_reasons || []).map(reason => el("div", {}, reason)),
    el("small", {}, "跳空或停牌时，实际损失可能超过止损试算。"));
}

const field = (name, type, value, attrs = {}) => {
  const input = el("input", { type, value, ...attrs });
  return { input, label: el("label", {}, name, input) };
};

export function personalBudgetFields(budget) {
  const reserve = field("现金预留（元）", "number", budget.cash_reserve, { required: true, min: 0, step: "0.01" });
  const optional = [
    ["max_drawdown_amount", "回撤金额上限（元）", "0.01"],
    ["max_drawdown_fraction", "回撤比例上限（0 到 1）", "any"],
    ["monthly_contribution", "每月新增资金参考（元）", "0.01"],
  ].map(([key, label, step]) => [key, field(label, "number", budget[key], { min: 0, step })]);
  const rows = el("div", { class: "stack" });
  const outflows = new Map();
  function add(item) {
    const purpose = field("支出用途", "text", item.purpose, { required: true });
    const due = field("到期日", "date", item.due_date, { required: true });
    const amount = field("支出金额（元）", "number", item.amount, { required: true, min: "0.01", step: "0.01" });
    const row = el("div", { class: "form-grid" }, purpose.label, due.label, amount.label,
      el("button", { type: "button", class: "btn btn-sm", onclick: () => {
        outflows.delete(item.outflow_id);
        row.remove();
      } }, "取消此支出"));
    rows.append(row);
    outflows.set(item.outflow_id, () => ({ outflow_id: item.outflow_id, purpose: purpose.input.value,
      due_date: due.input.value, amount: amount.input.value }));
  }
  (budget.scheduled_outflows || []).forEach(add);
  return {
    element: el("div", { class: "stack" },
      el("div", { class: "form-grid" }, reserve.label, ...optional.map(([, f]) => f.label)),
      rows, el("button", { type: "button", class: "btn btn-sm", onclick: () =>
        add({ outflow_id: Array.from(crypto.getRandomValues(new Uint32Array(4)), n => n.toString(16).padStart(8, "0")).join("") }) }, "添加刚性支出")),
    values: () => ({ cash_reserve: reserve.input.value, scheduled_outflows: [...outflows.values()].map(read => read()),
      ...Object.fromEntries(optional.map(([key, f]) => [key, f.input.value || null])) }),
  };
}

export function cashEventForm(account, submit, notify) {
  const id = field("出入金流水标识", "text", "", { required: true });
  const date = field("实际发生时间", "datetime-local", "", { required: true });
  const delta = field("实际出入金额（出金填负数）", "number", "", { required: true, step: "0.01" });
  const available = field("变动后券商可用现金", "number", "", { min: 0, step: "0.01" });
  const link = el("select", {}, el("option", { value: "" }, "无"),
    ...(account.scheduled_outflows || []).map(item => el("option", { value: item.outflow_id }, item.purpose)));
  return el("details", {}, el("summary", {}, "登记实际出入金"),
    el("form", { class: "form-grid", onsubmit: async e => {
      e.preventDefault();
      try {
        await submit({ event_id: id.input.value, delta: delta.input.value, effective_at: new Date(date.input.value).toISOString(),
          outflow_id: link.value || null, broker_available_after: available.input.value || null });
        notify("出入金已登记");
      } catch (err) { notify(err.message, true); }
    } }, id.label, date.label, delta.label, available.label, el("label", {}, "关联刚性支出", link),
    el("button", { type: "submit", class: "btn btn-sm" }, "确认实际出入金")));
}

export function openingBalance(submit, notify) {
  const cash = field("账户现金（元）", "number", "", {required:true,min:0,step:"0.01"});
  const available = field("券商可用现金（元）", "number", "", {required:true,min:0,step:"0.01"});
  const date = field("基线生效时间", "datetime-local", "", {required:true});
  const reserve = field("现金预留（元）", "number", "", {required:true,min:0,step:"0.01"});
  const limits = ["总仓上限","单股上限","行业上限"].map(name =>
    field(name + "（%）", "number", "", {required:true,min:0,max:100,step:"any"}));
  const lots = el("div", {class:"stack"});
  const add = el("button", {type:"button",class:"btn btn-sm",onclick:() => {
    const row = el("fieldset", {}, el("legend", {}, "持仓批次"),
      field("股票代码","text","",{required:true,name:"symbol"}).label,
      field("持仓股数","number","",{required:true,name:"quantity",min:1}).label,
      field("可卖股数","number","",{required:true,name:"sellable",min:0}).label,
      el("button",{type:"button",onclick:() => row.remove()},"移除"));
    lots.append(row);
  }}, "添加持仓批次");
  const save = el("button",{type:"submit",class:"btn btn-primary"},"保存账户基线");
  return el("details", {}, el("summary", {}, "录入账户基线"), el("form",{class:"form-grid",onsubmit:async e => {
    e.preventDefault();
    save.disabled = true;
    try {
      const positions = [...lots.children].map(row => ({
        symbol:row.elements.symbol.value.trim(), quantity:Number(row.elements.quantity.value),
        known_sellable:Number(row.elements.sellable.value)
      }));
      await submit({effective_at:new Date(date.input.value).toISOString(), cash:cash.input.value,
        available_cash:available.input.value, cash_reserve:reserve.input.value, lots:positions,
        max_total_exposure: Number(limits[0].input.value)/100, max_symbol_exposure:Number(limits[1].input.value)/100,
        max_industry_exposure:Number(limits[2].input.value)/100});
    } catch (err) { notify(err.message,true); }
    finally { save.disabled = false; }
  }}, date.label, cash.label, available.label, reserve.label, ...limits.map(f => f.label), lots, add, save));
}

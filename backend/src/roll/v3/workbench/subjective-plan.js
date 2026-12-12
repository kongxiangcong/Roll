import { el } from "./market-view.js";

const modes = {
  "": "按目标增持（原条款，不主动减持）",
  add_step: "只增一次，额度不足整步则不增",
  reduce_step: "只减一次，按指定股数",
  reduce_to_cap: "降至股数上限，不反向增持",
};

function sizing(terms) {
  const text = modes[terms.quantity_mode || ""];
  return [text, terms.step_shares && terms.step_shares + " 股", terms.adjustment_session]
    .filter(Boolean).join(" · ");
}

function input(label, attrs) {
  const control = el("input", attrs);
  return { control, label: el("label", { class: "field" }, label, control) };
}

function choice(label, options) {
  const control = el("select", {}, options.map(([value, title]) => el("option", { value }, title)));
  return { control, label: el("label", { class: "field" }, label, control) };
}

function localTime(value) {
  if (!value) return "";
  const date = new Date(value);
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}

export function termsEditor(terms = {}, strategies = [], onEdit = () => {}) {
  const prices = { type: "number", step: "any", min: "0" };
  const fields = {
    quantity_mode: choice("数量方式", Object.entries(modes)),
    step_shares: input("单次调整股数", { type: "number", step: 1, min: 1 }),
    adjustment_session: input("单次调整交易日", { type: "date" }),
    entry_low: input("入场价下限", prices), entry_high: input("入场价上限", prices),
    target_fraction: input("目标持仓比例（0 到 1）", { ...prices, max: 1 }),
    max_shares: input("总股数上限", { type: "number", step: 1, min: 0 }),
    stop_loss: input("硬止损价", prices), take_profit: input("止盈价", prices),
    valid_until: input("预案有效期截止", { type: "datetime-local" }),
    strategy_version: choice("引用规则信号", [["", "仅人工条款"], ...strategies.map(v => [v, v])]),
  };
  const fieldList = el("datalist", { id: "conditions-" + crypto.getRandomValues(new Uint32Array(1))[0] },
    el("option", { value: "close" }, "盘后收盘价"), el("option", { value: "thesis_status" }, "投资逻辑状态"),
    el("option", { value: "fundamental_gate" }, "基本面门禁"));
  const field = input("失效条件字段", { type: "text", list: fieldList.id });
  const op = choice("比较方式", [["<=", "小于等于"], [">=", "大于等于"], ["==", "等于"], ["!=", "不等于"], ["<", "小于"], [">", "大于"]]);
  const value = input("失效条件阈值", { type: "text" });
  const action = choice("失效处置", [["pause", "暂停新增"], ["exit", "退出已有持仓"]]);
  const hint = el("small", { role: "note" });
  function syncMode() {
    const mode = fields.quantity_mode.control.value;
    const hidden = {
      step_shares: !mode || mode === "reduce_to_cap", adjustment_session: !mode,
      max_shares: mode === "reduce_step", target_fraction: mode.startsWith("reduce"),
    };
    for (const [name, value] of Object.entries(hidden)) {
      fields[name].label.hidden = value;
      fields[name].control.disabled = value;
    }
    hint.textContent = mode
      ? "仅限下一交易日的人工调整，入场区间指触发调整的收盘价范围。不得引用未准入的研究规则。止损、止盈和失效退出仍会触发全仓退出。"
      : "按目标增持可一次买到上限。调低上限不会减持。止损、止盈和失效退出会触发全仓退出。";
  }
  fields.quantity_mode.control.addEventListener("change", syncMode);
  function render(values) {
    for (const [key, f] of Object.entries(fields)) {
      if (key === "strategy_version" && values[key] && ![...f.control.options].some(opt => opt.value === values[key])) {
        f.control.append(el("option", { value: values[key] }, values[key]));
      }
      f.control.value = key === "valid_until" ? localTime(values[key]) : values[key] ?? "";
    }
    const condition = values.invalidation;
    field.control.value = condition?.field || "";
    op.control.value = condition?.operator || "<=";
    value.control.value = condition?.value ?? "";
    action.control.value = condition?.action || "pause";
    syncMode();
  }
  render(terms);
  function read() {
    const data = Object.fromEntries(Object.entries(fields).filter(([, f]) => !f.control.disabled && f.control.value !== "")
      .map(([key, f]) => [key, f.control.value]));
    if (data.valid_until) data.valid_until = new Date(data.valid_until).toISOString();
    if (data.max_shares) data.max_shares = Number(data.max_shares);
    if (data.step_shares) data.step_shares = Number(data.step_shares);
    if (field.control.value) data.invalidation = { field: field.control.value, operator: op.control.value,
      value: value.control.value, action: action.control.value };
    return data;
  }
  return { read, render, element: el("div", { class: "form-grid", oninput: onEdit },
    ...Object.values(fields).map(f => f.label), field.label, fieldList, op.label, value.label, action.label, hint) };
}

export function subjectivePlanPanel({ api, book, symbol, strategies }) {
  const url = `/api/account/${encodeURIComponent(book)}/subjective-plans/${encodeURIComponent(symbol)}`;
  const receipt = el("p", { role: "status" });
  const summary = el("div", { class: "stack" });
  const history = el("details", {}, el("summary", {}, "已确认版本"));
  const editor = el("div", { class: "stack" });
  const details = el("details", {}, el("summary", {}, "编辑预案条款"), editor);
  const author = input("预案确认人", { type: "text" });
  let state;
  const root = el("section", { class: "card stack", "aria-label": "主观交易预案" },
    el("h2", { class: "card-title" }, "主观交易预案"), summary, details, history, receipt);
  function button(title, run) {
    const control = el("button", { type: "button", class: "btn btn-sm", onclick: async () => {
      control.disabled = true;
      try { await run(); } catch (err) { receipt.textContent = err.message; }
      finally { control.disabled = false; }
    } }, title);
    return control;
  }
  async function refresh() {
    state = await api(url);
    const current = state.current;
    summary.replaceChildren(current ? `${current.confirmed_by} · ${state.associated ? "已关联" : "待关联"}` : "尚无已确认条款");
    if (current) summary.append(el("p", {}, sizing(current.terms)), button(state.associated ? "解除预案关联" : "关联此预案并跟踪", async () => {
      await api(url + "/association", { method: "PUT", body: { associated: !state.associated } });
      await refresh();
    }));
    history.replaceChildren(el("summary", {}, "已确认版本"), ...(state.versions || []).map(version =>
      el("details", {}, el("summary", {}, `${version.confirmed_by} · 生效 ${version.effective_at.slice(0,10)}`),
        el("p", {}, `来源 ${version.source_result_id ? "个股研究" : "人工设定"} · 有效至 ${version.terms.valid_until}`),
        el("p", {}, sizing(version.terms)),
        el("p", {}, `入场区间 [${version.terms.entry_low}, ${version.terms.entry_high}] · 目标比例 ${version.terms.target_fraction ?? "未设"} · 股数上限 ${version.terms.max_shares ?? "未设"}`),
        el("p", {}, `止损 ${version.terms.stop_loss} · 止盈 ${version.terms.take_profit}`))));
    const saved = state.draft;
    const preview = el("div", { "aria-live": "polite" });
    const edits = termsEditor(saved?.terms || current?.terms || {}, strategies.map(s => s.strategy.version), () => {
      preview.replaceChildren();
      receipt.textContent = "";
    });
    const body = () => ({ terms: edits.read(), previous_version: saved ? saved.previous_version : current?.version || null,
      source_result_id: saved?.source_result_id ?? current?.source_result_id ?? null });
    editor.replaceChildren(edits.element, el("div", { class: "actions" },
      button("保存预案草稿", async () => {
        await api(url + "/draft", { method: "PUT", body: body() });
        await refresh();
        receipt.textContent = "预案草稿已保存";
      }),
      button("预览预案", async () => {
        const { plan } = await api(url + "/preview", { method: "POST", body: body() });
        const verb = { BUY: "拟增持", SELL: "拟减持", HOLD: "持股不变", WATCH: "暂不调整", RISK_EXIT_PENDING: "减持待核" };
        const left = plan.comparison.reduction?.remaining;
        preview.textContent = [`仅试算 · ${verb[plan.action] || "待核"} ${plan.quantity} 股`,
          `当前 ${plan.current_quantity} 股，目标 ${plan.target_quantity} 股`,
          left ? "仍待处置 " + left + " 股" : "", `现金占用 ¥${plan.cash_reserved}`,
          plan.quantity ? "" : plan.reasons.P4.join("、")].filter(Boolean).join(" · ");
      })), preview, author.label, button("确认预案生效", async () => {
        const result = await api(url + "/confirm", { method: "POST", body: { ...body(), confirmed_by: author.control.value } });
        await refresh();
        receipt.textContent = "已确认主观预案";
      }));
  }
  refresh().catch(err => { receipt.textContent = err.message; });
  return root;
}

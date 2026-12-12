import { planRequest } from "./book.js";
import { ruleCandidates } from "./strategy-tracking.js";
import { cashBreakdown, cashEventForm, drawdownBreakdown, personalBudgetFields } from "./account-budget.js";
import { announcementReceipts } from "./announcement-receipts.js";
import { revisionCard, reasonLabel } from "./plan-revision.js";
import { el } from "./market-view.js";

const labels = { question: "普通疑问", entry_condition: "入场硬条件", user_pause: "用户主动暂停" };
const show = value => value == null ? "未知" : String(value);
const ratio = value => value == null ? "未知" : (100 * Number(value)).toFixed(2) + "%";

export function decisionFlow({ api, book, simulated = false, symbol, notify, registrationId, budgetAccount, initialConfirmedBuys = {}, onChanged }) {
  const body = el("div", { class: "stack" });
  const status = el("div", { role: "status" });
  const input = el("input", { "aria-label": "比较标的", value: symbol });
  const post = async (url, data) => {
    const result = await api(url, { method: "POST", body:data });
    if (body.isConnected && url !== "/api/plans/compare") await onChanged?.();
    return result;
  };
  const button = (title, fn, disabled = false) => el("button", {
    type: "button", class: "btn btn-sm", disabled,
    onclick: async event => {
      const source = event.currentTarget;
      if (input.disabled) return;
      source.disabled = input.disabled = true;
      try { await fn(); }
      catch (err) { if (body.isConnected) notify(err.message, true); }
      finally { source.disabled = input.disabled = false; }
    },
  }, title);
  const request = () => {
    const symbols = input.value.trim().split(/[，,\s]+/).filter(Boolean);
    if (!symbols.length) throw Error("请明确填写本次比较的股票代码");
    return planRequest(book, simulated, symbols);
  };

  function renderConfirmedBuys(confirmedBuys, onRelease) {
    return Object.entries(confirmedBuys || {}).map(([code, planId]) => {
      let release;
      const undo = button("撤销计划", async () => {
        undo.disabled = true;
        try {
          release ??= { plan_id: planId, event_id: "release-" + planId + "-" + Date.now(), effective_at: new Date().toISOString() };
          await post(`/api/account/${encodeURIComponent(book)}/release`, release);
          await onRelease(card);
          status.textContent = code + " 已撤销计划";
        } finally { undo.disabled = false; }
      });
      const card = el("section", { class: "card home-row" }, el("strong", {}, code + " · 已确认"), undo);
      return card;
    });
  }

  body.append(...renderConfirmedBuys(initialConfirmedBuys, card => card.remove()));

  function draw(result) {
    const rows = el("tbody", {});
    const table = el("div", { class: "table-wrap" }, el("table", { class: "clean", "aria-label": "机会比较" },
      el("thead", {}, el("tr", {}, ["标的", "股数", "拟占用", "止损损失", "操作"].map(name => el("th", {}, name)))), rows));
    const compared = request();
    const selected = new Set();
    const confirmGroup = button("确认所选组合", async () => {
      const updated = await post("/api/plans/confirm", { ...compared, confirm_symbols: [...selected] });
      draw(updated);
      status.textContent = "已确认 " + updated.confirmed.map(p => p.symbol).join("、");
    }, true);
    body.replaceChildren(...renderConfirmedBuys(result.confirmed_buys, async () => {
      draw(await post("/api/plans/compare", request()));
    }), ...result.plans.map(plan => {
      const c = plan.comparison;
      const action = {SELL:"拟卖", BUY:"拟买", WATCH:"观察", HOLD:"维持", RISK_EXIT_PENDING:"待退出"}[plan.action] || "待核";
      const canConfirm = c.confirmable && plan.confirmation_status !== "CONFIRMED";
      const a = c.account, r = c.risk, e = c.evidence, t = c.terms;
      rows.append(el("tr", {}, el("th", { scope: "row" }, plan.symbol),
        el("td", {}, action + " " + show(plan.quantity)), el("td", {}, "¥" + show(a.cash_reserved)), el("td", {}, show(r.loss)),
        el("td", {}, el("label", {}, el("input", { type: "checkbox", disabled: !canConfirm, onchange: e => {
          if (e.target.checked) selected.add(plan.symbol); else selected.delete(plan.symbol);
          confirmGroup.disabled = selected.size === 0;
        } }), "组合选择 " + plan.symbol),
        button("确认 " + plan.symbol, async () => {
          const updated = await post("/api/plans/confirm", { ...compared, confirm_symbols: [plan.symbol] });
          draw(updated);
          status.textContent = "已确认 " + updated.confirmed[0].symbol;
        }, !canConfirm))));
      return el("section", { class: "card stack" }, el("strong", {}, plan.symbol),
        el("p", {}, `账户与仓位 · 初始可分配 ¥${show(a.initial_cash)}，${action} ${plan.quantity} 股，目标持仓 ${show(plan.target_quantity)} 股，占用 ¥${a.cash_reserved}。合并单股 ${ratio(a.symbol_weight_after)}、行业 ${ratio(a.industry_weight_after)}，上限余量 ¥${show(a.symbol_headroom)} / ¥${show(a.industry_headroom)}。`),
        c.reduction ? el("p", {}, `减持目标 ${c.reduction.desired} 股，预计本次后仍余 ${c.reduction.remaining} 股。` +
          (c.reduction.requires_reconciliation ? "须先核对既有委托或成交。" : "以实际回报为准。")) : null,
        el("p", {}, `风险代价 · 合并止损损失 ${show(r.loss)} 元，占净值 ${ratio(r.loss_to_nav)}。止损距离 ${ratio(r.stop_distance_ratio)}，近期收盘价平均日波动 ${ratio(r.mean_absolute_daily_return)}（${show(r.daily_return_samples)} 个相邻交易日样本）。${r.gap || ""}`),
        drawdownBreakdown(c.drawdown),
        el("p", {}, `研究状态 · 基本面 ${show(e.research.fundamental_gate)}，行情日期 ${show(e.data_date)}。${e.market_gap || ""}`),
        ruleCandidates(plan),
        ...e.followups.map(f => el("p", {}, `${labels[f.kind]} · ${f.reason}`)),
        !e.validation.length ? el("p", {}, "策略历史与前向样本均缺少可引用版本") : null,
        ...e.validation.map(v => v.source === "主观预案"
          ? el("p", {}, `主观预案 · 人工设定 · ${v.confirmed_by}`)
          : el("p", {}, `策略历史验收 · 完成往返 ${show(v.historical_sample?.completed_round_trips)} 次，历史样本胜率 ${ratio(v.historical_sample?.win_rate)}，盈亏比 ${show(v.historical_sample?.profit_loss_ratio)} · 前向样本 ${show(v.forward?.session_dates?.length)} 日 · ${v.coverage_gap.join("、")}`)),
        el("p", {}, `预案条款 · 触发 ${show(t.trigger)} · ${show(t.entry_rule)}，参考价 ${show(t.reference_price)}，价格区间 ${show(t.price_range)}。有效至 ${t.valid_until}。止损 ${show(t.stop_loss)}，止盈 ${show(t.take_profit)}`),
        ...(plan.candidates || []).filter(item => item.source === "主观预案").map(item =>
          el("p", {}, `主观预案 · ${item.selected ? "采用" : "排除"} · ${item.selection_reasons.map(reasonLabel).join("、")} · 执行限价 ${show(plan.limit_price)} · 止损 ${show(t.stop_loss)} · 止盈 ${show(t.take_profit)}`)),
        ...(c.holding_exits || []).map(item => el("span", {}, item)),
        !c.confirmable ? el("p", {}, c.blocking_reasons.join(" · ")) : null,
        !plan.plan_id ? el("p", {}, "独立试算预览 · 买入候选确认后才占资") : null,
        revisionCard(plan.revision_comparison || plan.active_revision_comparison, api, plan.followup_research));
    }));
    if (result.plans.length > 1) body.prepend(confirmGroup);
    if (result.plans.length) body.prepend(table);
    status.textContent = result.tradeoff || "";
  }

  if (budgetAccount) {
    const budget = budgetAccount.risk_budget;
    const heading = el("h2", { class: "card-title" }, "机会比较与复核");
    if (!budget) return el("section", { class: "card stack" }, heading, "当前账本尚无生效风险预算");
    const fields = personalBudgetFields(budget);
    const breakdown = el("div", { class: "stack" });
    const accountUrl = "/api/account/" + encodeURIComponent(book);
    async function refreshAccount() {
      const { account_summary: account } = await api("/api/overview", { params: { book_id: book, include_watchlist: false } });
      breakdown.replaceChildren(cashBreakdown(account), cashEventForm(account, async data => {
        await post(accountUrl + "/cash", data);
        await refreshAccount();
      }, notify));
    }
    refreshAccount().catch(err => notify(err.message, true));
    const save = el("button", { type: "submit", class: "btn btn-primary" }, "保存预算并重算");
    const form = el("form", { class: "actions", onsubmit: async event => {
      event.preventDefault();
      save.disabled = true;
      try {
        const updated = await post("/api/account/" + encodeURIComponent(book) + "/cash-reserve",
          { symbol, budget_id: budget.budget_id, ...fields.values() });
        budget.budget_id = updated.budget_id;
        input.value = [...new Set([symbol, ...updated.decision.plans.map(plan => plan.symbol)])].join(" ");
        draw(updated.decision);
        await refreshAccount();
        notify("预算已生效");
      } catch (err) { notify(err.message, true); }
      finally { save.disabled = false; }
    } }, fields.element, save);
    return el("section", { class: "card stack" }, heading,
      el("p", {}, book + " · " + symbol + " · 账户现金 ¥" + budgetAccount.cash), breakdown, form,
      button("独立试算", async () => draw(await post("/api/plans/compare", request()))), status, body);
  }

  const question = el("input", { placeholder: "公告线索或跟进问题" });
  const kind = el("select", { "aria-label": "待核实权限" },
    ...["question", "entry_condition"].map(k => el("option", { value: k }, labels[k])));
  const pause = el("input", { type: "checkbox" });
  const title = el("input", { placeholder: "公告标题" });
  const source = el("input", { placeholder: "发布来源" });
  const reference = el("input", { placeholder: "公开网址或文号" });
  const locator = el("input", { placeholder: "页码或段落" });
  const excerpt = el("textarea", { placeholder: "公告原文摘录" });
  const materialForm = el("details", {}, el("summary", {}, "附公开公告材料"),
    el("div", { class: "form-grid" }, title, source, reference, locator, excerpt));
  function materials() {
    if (![title, source, reference, locator, excerpt].some(field => field.value.trim())) return [];
    const ref = reference.value.trim();
    return [{ title: title.value, source: source.value, locator: locator.value,
      [/^https?:/.test(ref) ? "url" : "document_id"]: ref, excerpt: excerpt.value }];
  }
  const announcements = announcementReceipts(api, symbol, book, registrationId, button, notify);
  announcements.refresh().catch(err => notify(err.message, true));
  const controls = el("div", { class: "stack" });
  async function loadConditions() {
    const items = await api("/api/conditions/" + symbol, { params: { book_id: book } });
    controls.replaceChildren(...items.map(f => el("div", {}, labels[f.kind] + " · " + f.reason,
      button(f.kind === "user_pause" ? "撤回个人暂停" : "核实并关闭", async () => {
        const dossier = f.kind === "entry_condition" ? await api("/api/research/" + symbol + "/dossiers") : null;
        await api(`/api/conditions/${symbol}/${f.id}/resolve`, {
          method: "POST", params: { book_id: book, evidence_version: dossier?.version } });
        await loadConditions();
      }))));
  }
  const submitAnnouncement = button("发起公告跟进", async () => {
    if (!question.value.trim()) throw Error("请填写待核对的公告线索");
    const data = { book_id: book, question: question.value,
      followup_kind: kind.value, user_pause: pause.checked, registration_id: registrationId, materials: materials() };
    const signature = JSON.stringify(data);
    const storageKey = "announcement:" + JSON.stringify([book, symbol, registrationId]);
    let pending = JSON.parse(sessionStorage.getItem(storageKey));
    if (pending?.signature !== signature) {
      pending = { signature, key: Array.from(crypto.getRandomValues(new Uint32Array(4)),
        n => n.toString(16).padStart(8, "0")).join("") };
      sessionStorage.setItem(storageKey, JSON.stringify(pending));
    }
    submitAnnouncement.disabled = true;
    try {
      const item = await post(announcements.path, { ...data, submission_key: pending.key });
      draw(item.decision);
      const exit = item.decision.plans.find(p => p.symbol === symbol && p.action === "SELL" && p.quantity > 0);
      const exitId = item.decision.current_executable_versions[symbol];
      if (exit && exitId) {
        body.append(button("进入可执行卖出（" + exit.quantity + " 股）", async () => {
          const plan = await api("/api/plans/" + encodeURIComponent(exitId));
          const form = accountEntry(api, book, symbol, notify, plan);
          form.open = true;
          form.querySelector('[aria-label="实际股数"]').value = exit.quantity;
          body.append(form);
        }));
      }
      await Promise.all([loadConditions(), announcements.refresh()]);
      sessionStorage.removeItem(storageKey);
      if (question.value === data.question) question.value = "";
    } finally {
      submitAnnouncement.disabled = false;
    }
  });
  const scope = el("p", {class:"muted"});
  function describeScope() {
    scope.textContent = "写入计划修订 · " + book + " · " + (input.value.trim() || "未选证券") +
      "。合并核算账户持仓与在途权益，可能修订关联计划。不会提交券商委托。";
  }
  describeScope();
  input.addEventListener("input", () => {
    describeScope();
    body.replaceChildren();
    status.textContent = "标的已变，请重新试算。";
  });
  return el("section", { class: "card stack" },
    el("h2", { class: "card-title" }, "机会比较与复核"), input,
    el("div", { class: "actions" },
      button("独立试算", async () => draw(await post("/api/plans/compare", request()))),
      button("结束比较（今日都不动，不登记）", () => { body.replaceChildren(); status.textContent = "已结束比较，未记录任何交易结果"; })),
    el("div", { class:"plan-write actions" }, scope,
      button("研究发布后重核", async () => draw(await post("/api/plans/recheck", request())))),
    status, body, el("div", { class: "field-row" }, question, kind, el("label", {}, pause, "暂停新增风险")), materialForm,
    el("div", { class: "actions" }, submitAnnouncement, button("查看待核实事项", loadConditions)), controls, announcements.root);
}

export function accountEntry(api, book, symbol, notify, plan = {}, onRecorded) {
  const field = (label, value = "") => el("label", {}, label, el("input", { value, "aria-label": label }));
  const id = field("券商流水标识"), occurred = field("发生时间"), qty = field("实际股数"), price = field("成交价");
  const fee = field("费用", "0"), version = el("label", {}, "下单时的计划", el("select", {"aria-label":"下单时的计划"}, el("option",{value:""},"自主录入"))), order = field("券商委托标识");
  const frozen = field("券商冻结"), available = field("券商可用现金");
  const kind = el("select", { "aria-label": "录入类型" },
    ...Object.entries({ SELL: "实际卖出", BUY: "实际买入", pending: "报单待结果", cancelled: "余单撤销",
      expired: "余单失效", filled: "委托已成交", release: "撤销本地确认" }).map(([value, name]) => el("option", { value }, name)));
  const plans = version.querySelector("select");
  if (plan.plan_id) {
    plans.append(el("option", {value:plan.plan_id}, plan.order_id ? "原委托计划 · " + plan.session :
      "计划记录" + (plan.session ? " · " + plan.session + " · " + plan.action + " " + plan.quantity + " 股" : "")));
    plans.value = plan.plan_id;
    if (plan.order_id) {
      order.querySelector("input").value = plan.order_id;
      kind.value = plan.side;
    }
  }
  let loaded = false;
  async function loadPlans() {
    if (loaded) return;
    try {
      const items = await api("/api/plans", {params:{book_id:book,display:true}});
      for (const item of items.filter(p => p.symbol === symbol && p.plan_id !== plan.plan_id &&
        ["BUY","SELL"].includes(p.action) && p.confirmation_status !== "PREVIEW")) {
        plans.append(el("option", {value:item.plan_id}, [item.display?.current ? "本期" : "历史",
          item.session, item.action, item.quantity + " 股"].join(" · ")));
      }
      loaded = true;
    } catch (err) { notify(err.message,true); }
  }
  const val = f => f.querySelector("input").value.trim();
  return el("details", {ontoggle:e => { if (e.currentTarget.open) loadPlans(); }}, el("summary", {}, "录入委托、成交或撤销确认"), el("form", { class: "form-grid",
    onsubmit: async event => {
      event.preventDefault();
      const data = { event_id: val(id), effective_at: val(occurred) || new Date().toISOString() };
      if (!data.event_id) return notify("请输入流水标识", true);
      if (plans.value) data.plan_id = plans.value;
      let path = "orders";
      if (["BUY", "SELL"].includes(kind.value)) {
        path = "fills";
        Object.assign(data, { symbol, side: kind.value, quantity: Number(val(qty)), price: val(price), fee: val(fee) });
        if (val(order)) data.broker_order_id = val(order);
        if (val(available)) data.broker_available_after = val(available);
      } else if (kind.value === "release") path = "release";
      else {
        Object.assign(data, { order_id: val(order), status: kind.value });
        if (val(qty)) data.order_quantity = Number(val(qty));
        if (val(frozen)) data.broker_frozen = val(frozen);
        if (val(available)) data.broker_available_cash = val(available);
      }
      try {
        await api(`/api/account/${encodeURIComponent(book)}/${path}`, { method: "POST", body: data });
        notify("已登记");
        await onRecorded?.();
      }
      catch (err) { notify(err.message, true); }
    } }, kind, id, occurred, version, qty, price, fee, order, frozen, available,
    el("button", { type: "submit", class: "btn btn-sm" }, "保存账户事实")));
}

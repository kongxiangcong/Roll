import { el } from "./market-view.js";
import { reasonLabel } from "./plan-revision.js";

const actions = {
  "review register": "核对并登记当日计划",
  "review settle": "处理到期影子结算",
  "review outcome": "核对券商实际结果",
  "forward-window signoff": "窗口可以签收",
  "strategy forward-result": "策略可以进行前向复核",
  sync_market_data: "补齐所需行情",
  verify_exchange_calendar: "核实交易所日历",
  confirm_real_account_baseline: "确认真实账户基线",
  check_shadow_inputs: "核对影子账户输入",
  wait_for_next_session: "等待下一交易日",
};
const issueLabels = {
  ACTUAL_OUTCOME_MISSING: "待回报实际结果",
  ACTUAL_OUTCOME_PENDING: "实际结果尚未到期",
  SHADOW_OPENING_MISSING: "开盘结果待结算",
  SHADOW_OPENING_PENDING: "等待目标日开盘",
  MISSING_OPENING: "缺开盘行情",
  MISSING_REFERENCE_CLOSE: "缺参考昨收",
  SHADOW_CLOSING_MISSING: "收盘结果待结算",
  SHADOW_CLOSING_PENDING: "等待目标日收盘",
  SHADOW_CLOSE_MARK_MISSING: "缺收盘估值",
};

function planList(plans, versionFor) {
  return el("ul", {}, plans.map(entry => {
    const plan = entry.real_plan || entry;
    return el("li", {}, `${plan.symbol} · 正式 ${reasonLabel(plan.action)} ${plan.quantity} 股 · ${versionFor(entry) ? "已关联影子策略" : "未指定影子策略"}`);
  }));
}

export function forwardPanel({ api, bookId, reviewMode, symbol, notify, refresh }) {
  const body = el("div", { class: "stack" }, "正在读取前向准备情况…");
  const registration = el("div", { class: "stack" });
  const root = el("details", { class: "card stack" }, el("summary", {}, "前向准备与待办"), body, registration);
  let state;

  function issueList(report, issues) {
    return el("ul", {}, issues.map(issue => {
      const session = report.sessions.find(row => row.decision_date === issue.decision_date);
      const target = issue.symbol || session?.plans[0]?.symbol;
      const text = [issue.decision_date, issue.symbol, issueLabels[issue.reason] || reasonLabel(issue.reason)].filter(Boolean).join(" · ");
      return el("li", {}, session?.registration_id && target
        ? el("a", { href: `#decision/${target}/review/${session.registration_id}` }, text)
        : text);
    }));
  }

  async function load() {
    if (state) return state;
    const params = { book_id: bookId };
    const [report, reviews, active] = await Promise.all([
      api("/api/forward-window", { params }),
      api("/api/reviews", { params }),
      api("/api/plans", { params }),
    ]);
    const day = new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Shanghai" }).format(new Date(report.as_of));
    const held = report.account?.lots?.map(lot => lot.symbol) || [];
    const receivables = report.account?.receivables?.map(item => item.symbol) || [];
    const confirmed = active.filter(plan => plan.confirmation_status === "CONFIRMED" && plan.session > day);
    const symbols = [...new Set([...(held.length || confirmed.length || Object.keys(report.tracking).length ? [] : [symbol]),
      ...held, ...receivables, ...confirmed.map(plan => plan.symbol), ...Object.keys(report.tracking)])].sort();
    const options = await Promise.all(symbols.map(code => api(`/api/strategies/${code}`, { params: { as_of: report.as_of } })));
    const strategyAudit = el("div", { class: "stack" });
    const strategy = el("select", { "aria-label": "核查前向策略版本" }, el("option", { value: "" }, "选择策略版本"));
    for (const [index, code] of symbols.entries()) {
      for (const item of options[index]) strategy.append(el("option", { value: item.strategy.version }, `${code} · ${item.strategy.name || "规则策略"}`));
    }
    strategy.addEventListener("change", async () => {
      const version = strategy.value;
      strategyAudit.replaceChildren();
      if (!version) return;
      try {
        const { strategy_review: review } = await api("/api/forward-window", { params: { ...params, strategy_version: version } });
        if (strategy.value !== version) return;
        strategyAudit.replaceChildren(
          el("p", {}, `${review.symbols.join("、")} · 登记于 ${review.frozen_at.slice(0,10)} · 独立历史验收 ${review.independent_run?.verdict || "待完成"}`),
          el("p", {}, review.status === "ready" ? "前向观察已完成" : "前向观察待补"),
          el("ul", {}, review.blocking_reasons.map(reason => el("li", {}, reason))),
          review.status === "ready" && review.signoff_id
            ? el("button", { type: "button", class: "btn btn-sm", onclick: async () => {
              try {
                await navigator.clipboard.writeText(`roll strategy forward-result ${version} ${review.signoff_id} <pass|fail|insufficient>`);
                notify("已复制前向复核命令");
              } catch (err) { notify(err.message, true); }
            } }, "复制前向复核命令") : null);
      } catch (err) { if (strategy.value === version) strategyAudit.textContent = err.message; }
    });
    const account = report.account;
    const holdings = new Map();
    for (const lot of account?.lots || []) holdings.set(lot.symbol, (holdings.get(lot.symbol) || 0) + lot.quantity);
    body.replaceChildren(
      el("p", {}, `${bookId} · ${reviewMode === "live" ? "真实账本" : "模拟账本"}`),
      account ? el("p", {}, `基线可见 · 现金 ${account.cash} 元 · 持仓 ${[...holdings].map(([code, shares]) => code + " " + shares + " 股").join("、") || "无"} · 风险预算 ${account.risk_budget ? "已设置" : "未设置"}`,
        account.risk_budget ? el("a", { href: `#decision/${symbol}/budget` }, "查看预算") : null)
        : el("p", {}, `${report.account_issue}。用 roll account init --book-id ${bookId} 录入已核对的账户基线。`),
      el("p", {}, `观察清单 ${symbols.join("、")} · 连续登记 ${report.consecutive_live_sessions}/${report.required_sessions} 日`),
      el("p", {}, actions[report.next_action] || report.next_action),
      account && !account.risk_budget ? el("p", {}, "用 roll account budget --book-id " + bookId + " 登记已确认的风险预算。") : null,
      report.missing_live_dates.length ? el("p", {}, "缺登记 " + report.missing_live_dates.join("、")) : null,
      report.blocking_issues.length ? el("div", {}, el("strong", {}, "到期阻断"), issueList(report, report.blocking_issues)) : null,
      report.pending_results.length ? el("div", {}, el("strong", {}, "未到期"), issueList(report, report.pending_results)) : null,
      report.signoff_id ? el("p", {}, "已签收") : report.status === "ready"
        ? el("code", {}, `roll forward-window signoff --book-id ${bookId} --start ${report.window.start} --end ${report.window.end}`) : null,
      report.window?.pending_target_session ? el("p", {}, "末笔待结 " + report.window.pending_target_session) : null,
      strategy, strategyAudit);
    state = { report, reviews, day, symbols, options };
    return state;
  }

  async function open() {
    root.open = true;
    try {
      const { report, reviews, day, symbols, options } = await load();
      if (!report.account) return;
      const mode = el("select", { "aria-label": "登记模式" }, el("option", { value: "live" }, "真实前向"),
        el("option", { value: "rehearsal" }, "演练"));
      mode.value = reviewMode;
      const confirmed = el("input", { type: "checkbox" });
      const priceOnly = el("input", { type: "checkbox" });
      const message = el("div", { role: "status" });
      const choices = symbols.map((code, index) => {
        const select = el("select", { "aria-label": `${code} 影子策略版本` },
          el("option", { value: "" }, "未指定候选"));
        for (const item of options[index].filter(item => item.simulation_eligible)) {
          select.append(el("option", { value: item.strategy.version }, item.strategy.name || "规则策略"));
        }
        const prior = reviews.findLast(row => row.mode === mode.value);
        select.value = report.tracking[code]?.strategy_version ||
          [...select.options].find(option => prior?.strategy_versions.includes(option.value))?.value || "";
        return select;
      });
      function redraw() {
        const existing = reviews.find(row => row.decision_date === day && row.mode === mode.value);
        registration.replaceChildren(el("label", {}, "登记模式 ", mode));
        message.replaceChildren();
        if (existing) {
          registration.append(el("p", {}, `已登记 ${day} · 目标交易日 ${existing.session}`),
            planList(existing.plans, entry => entry.shadow_plan.strategy_version ||
              entry.shadow_plan.candidates.find(candidate => existing.strategy_versions.includes(candidate.strategy_version))?.strategy_version));
          return;
        }
        registration.append(...choices.map((select, index) => el("label", {}, symbols[index] + " ", select)),
          el("label", {}, confirmed, "仅执行已确认的买入计划"),
          el("label", {}, priceOnly, "影子使用冻结量价口径"),
          el("button", { type: "button", class: "btn btn-sm", onclick: preview }, "预览整本账登记"), message);
      }
      async function preview(event) {
        const button = event.currentTarget;
        button.disabled = true;
        try {
          const selected = choices.map(select => select.value);
          const payload = { book_id: bookId, mode: mode.value, symbols,
            strategy_versions: selected.filter(Boolean), price_only: priceOnly.checked, confirmed_only: confirmed.checked };
          const view = await api("/api/reviews/preview", { method: "POST", body: payload });
          if (!button.isConnected || mode.value !== payload.mode || confirmed.checked !== payload.confirmed_only ||
              priceOnly.checked !== payload.price_only || choices.some((select, index) => select.value !== selected[index])) return;
          const freeze = el("button", { type: "button", class: "btn btn-primary btn-sm", onclick: async () => {
            freeze.disabled = true;
            try {
              await api("/api/reviews", { method: "POST", body: payload });
              await refresh();
              notify("已登记盘后计划");
            } catch (err) { notify(err.message, true); freeze.disabled = false; }
          } }, "确认整本账登记");
          message.replaceChildren(el("p", {}, `目标交易日 ${view.session} · ${mode.selectedOptions[0].text} · 影子${payload.price_only ? "冻结量价" : "完整规则"}`),
            planList(view.plans, plan => selected[symbols.indexOf(plan.symbol)]), freeze);
        } catch (err) { message.textContent = err.message; }
        finally { button.disabled = false; }
      }
      mode.addEventListener("change", redraw);
      for (const input of [...choices, confirmed, priceOnly]) input.addEventListener("change", () => message.replaceChildren());
      redraw();
      registration.scrollIntoView({ block: "nearest" });
    } catch (err) { body.textContent = err.message; }
  }
  root.addEventListener("toggle", () => { if (root.open) load().catch(err => { body.textContent = err.message; }); });
  return { root, open };
}

export function openingEvidenceForm(api, review, symbol) {
  const result = el("p", { role: "status" });
  const status = el("select", { name: "trading_status", "aria-label": "交易状态" },
    el("option", { value: "trading" }, "正常交易"), el("option", { value: "suspended" }, "停牌"));
  const fields = { open: "原始开盘价", pre_close: "参考昨收", prior_close: "上一交易日原始收盘价",
    source: "来源", source_ref: "原始报文定位", received_at: "实际接收时间",
    available_at: "可见时间", available_evidence: "披露和接收时间说明", price_limit_rate: "涨跌幅限制比例" };
  const optional = ["open", "pre_close", "prior_close", "price_limit_rate"];
  const riskWarning = el("input", { type: "checkbox" });
  const form = el("form", { class: "stack", onsubmit: async event => {
    event.preventDefault();
    submit.disabled = true;
    try {
      const inputs = Object.fromEntries(new FormData(form));
      for (const key of optional) if (!inputs[key]) delete inputs[key];
      inputs.risk_warning = riskWarning.checked;
      const { observation, appended, opening_already_settled } = await api(`/api/reviews/${review.registration_id}/opening-evidence`,
        { method: "POST", body: { symbol, ...inputs } });
      result.textContent = `${appended ? "已入库" : "已存在"} · ${observation.symbol} ${observation.trade_date} · ${observation.payload.trading_status} · 开盘 ${observation.payload.open ?? "—"} · 参考昨收 ${observation.payload.pre_close ?? "—"} · ${observation.source}` +
        (opening_already_settled ? "。已有开盘结算，本次仅补存原始行情。" : "");
    } catch (err) { result.textContent = err.message; }
    finally { submit.disabled = false; }
  } });
  const submit = el("button", { type: "submit", class: "btn btn-sm" }, "保存开盘行情");
  form.append(el("p", {}, `${symbol} · 目标交易日 ${review.session}。时间填写带时区的原始时间，例如 ${review.session}T09:30:00+08:00。`),
    el("label", {}, "交易状态 ", status),
    ...Object.entries(fields).map(([name, title]) => el("label", {}, `${title} `,
      el("input", { name, required: !optional.includes(name) }))),
    el("label", {}, riskWarning, "有风险警示"), submit, result);
  return el("details", { class: "card stack" }, el("summary", {}, "导入真实开盘行情"), form);
}

export function actualOutcomeForm(api, registrationId, symbol, notify, refresh) {
  const status = el("select", { "aria-label": "执行状态" },
    el("option", { value: "confirmed" }, "已确认"),
    el("option", { value: "not_executed" }, "未执行"),
    el("option", { value: "rejected" }, "已拒绝"));
  const reason = el("input", { "aria-label": "执行备注", placeholder: "说明（未执行/拒绝必填）" });
  const save = el("button", { type: "submit", class: "btn btn-sm" }, "保存结果");
  return el("form", { class: "form-grid", onsubmit: async event => {
    event.preventDefault();
    save.disabled = true;
    try {
      await api(`/api/reviews/${encodeURIComponent(registrationId)}/outcomes`, {
        method: "POST", body: { symbol, status: status.value, reason: reason.value.trim() || null },
      });
      notify("已记录实际结果");
      await refresh();
    } catch (err) { notify(err.message, true); }
    finally { save.disabled = false; }
  } },
  el("div", { class: "field-row" }, el("label", {}, "执行状态 ", status), el("label", {}, "执行备注 ", reason)),
  el("div", { class: "actions" }, save));
}

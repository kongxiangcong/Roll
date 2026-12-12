import { aligned, comparisonRows, gap } from "./comparisons.js";
import { bookLabel, planRequest } from "./book.js";
import { actualOutcomeForm, forwardPanel, openingEvidenceForm } from "./forward-review.js";
import { subjectivePlanPanel } from "./subjective-plan.js";
import { trackingControls } from "./strategy-tracking.js";
import { marketStrip, todayStocks, temperature, holdingSummary } from "./today.js";
import { holdingQuestion } from "./holding-question.js";
import {journeyBoard, researchURL, stockEntry, takeLaunch} from "./journey.js";
import { cashBreakdown, cashEventForm, openingBalance } from "./account-budget.js";
import { reasonLabel, revisionCard } from "./plan-revision.js";
import { el, marketMasterDetail, marketTable } from "./market-view.js";
import { marketBrief } from "./market-brief.js";
import { stockCard } from "./stock-card.js";
import { decisionFlow, accountEntry } from "./decision-flow.js";
import { mountSync } from "./unified-sync.js";
import { renderMarketEtf } from "./etf-view.js";
import { percentChart, renderIndustryView } from "./industry-view.js";

const app = document.querySelector("#app");
const tradeDatePill = document.querySelector("#trade-date-pill");
const bookSelect = document.querySelector("#book-select");
const dateTimeFormat = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", dateStyle: "short", timeStyle: "short",
});
const drawerBackdrop = document.querySelector("#drawer-backdrop");
const drawerBody = document.querySelector("#drawer-body");
const drawerClose = document.querySelector("#drawer-close");
const toastEl = document.querySelector("#toast");

const state = {
  view: "overview",
  symbol: "",
  bookId: "real",
  books: [],
  labTab: "research",
  selectedTaskId: null,
  selectedDevTaskId: null,
  selectedRunId: null,
  market: {
    theme: "industry",
    tradeDate: null,
    themes: {
      etf: {},
      industry: {},
      watchlist: { range: "all", selectedSymbol: null },
    },
  },
  pollTimer: null,
};

const LABELS = {
  WATCH: "观察", HOLD: "持有", BUY: "买入", SELL: "卖出", RISK_EXIT_PENDING: "待退出",
  uptrend: "多头", downtrend: "空头", range: "震荡", unknown: "—",
  pass: "通过", fail: "未通过", active: "有效", expired: "已过期", missing: "未建档",
  intact: "有效", watch: "观察", broken: "已证伪",
  admitted: "已准入", accepted: "历史通过", frozen: "已冻结", none: "未配置",
  pending: "排队中", running: "运行中", cancelling: "取消中",
  draft_ready: "待发布", report_ready: "已出结果", blocked: "缺项阻塞",
  cancelled: "已取消", interrupted: "已中断", failed: "失败", timed_out: "超时",
  FILLED: "已成交", UNFILLED: "未成交", PARTIAL: "部分成交", PENDING: "待确认",
  OBSERVED: "已观察", UNREPORTED: "待录入", DEVIATION: "执行偏差",
  CONFIRMED: "已确认", REJECTED: "已拒绝", NOT_EXECUTED: "未执行",
  actions_identical: "动作一致", single_segment: "集中于单段",
  evidence_insufficient: "样本不足", multiple_segments: "多段存在差异",
  stop: "停止扩展", continue: "继续研究",
};

const fmtNum = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });
const label = v => LABELS[v] ?? (v ?? "—");
const money = v => v == null ? "未取得" : `¥${fmtNum.format(Number(v))}`;
const price = v => v == null ? "—" : Number(v).toFixed(2);
const pct = (v, signed = false) => {
  if (v == null) return "未取得";
  const n = Number(v) * 100;
  return `${signed && n > 0 ? "+" : ""}${n.toFixed(2)}%`;
};
const deltaClass = v => v == null || Number(v) === 0 ? "muted" : Number(v) > 0 ? "up" : "down";
const actionPillClass = a => a === "BUY" ? "pill pill-up" : a === "SELL" ? "pill pill-down" : a === "HOLD" ? "pill pill-primary" : "pill";
const gatePillClass = g => g === "pass" ? "pill pill-down" : g === "fail" ? "pill pill-up" : "pill pill-warn";
const thesisPillClass = t => t === "intact" ? "pill pill-down" : t === "broken" ? "pill pill-up" : "pill pill-warn";

let toastTimer = null;
function showToast(msg, isError = false) {
  toastEl.textContent = msg;
  toastEl.className = isError ? "toast error" : "toast";
  toastEl.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toastEl.hidden = true; }, 3200);
}

async function api(path, { method = "GET", params, body } = {}) {
  const url = new URL(path, location.origin);
  if (params) {
    for (const [k, v] of Object.entries(params)) {
      if (v != null && v !== "") url.searchParams.set(k, v);
    }
  }
  const opts = { method };
  if (body !== undefined) {
    opts.headers = { "Content-Type": "application/json" };
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(url, opts);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const detail = Array.isArray(data.detail) ? data.detail.map(i => i.msg).join("，") : data.detail;
    throw Object.assign(new Error(detail || `请求失败 (${res.status})`), {status:res.status});
  }
  if (method !== "GET" && overviewReturn) overviewReturn.overview = null;
  return data;
}

const MARKET_THEMES = {
  industry: { label: "行业", render: renderIndustryView },
  etf: { label: "宽基 ETF", render: renderMarketEtf },
  watchlist: { label: "个股信息", render: renderMarketWatchlist },
};

function marketHash(theme, symbol = state.market.themes[theme].selectedSymbol) {
  return `#market/${theme}${theme === "watchlist" && symbol ? `/${encodeURIComponent(symbol)}` : ""}`;
}

function go(view, symbol = state.symbol, labTab = state.labTab) {
  const suffix = view === "lab" && labTab === "experiment" ? "/experiment" : "";
  const hash = view === "overview" ? "#overview" : `#${view}/${encodeURIComponent(symbol)}${suffix}`;
  if (location.hash === hash) render();
  else location.hash = hash;
}

function decodeSymbol(value) {
  try {
    return decodeURIComponent(value || "").toUpperCase();
  } catch {
    return "";
  }
}

function parseHash() {
  const [view, part, option] = (location.hash.slice(1) || "overview").split("/");
  state.view = ["overview", "market", "decision", "lab"].includes(view) ? view : "overview";
  if (state.view === "market") {
    state.market.theme = Object.hasOwn(MARKET_THEMES, part) ? part : state.market.theme;
    if (state.market.theme === "watchlist" && option) {
      state.market.themes.watchlist.selectedSymbol = decodeSymbol(option);
      state.symbol = state.market.themes.watchlist.selectedSymbol;
    }
    return;
  }
  const symbol = decodeSymbol(part);
  if (symbol) state.symbol = symbol;
  if (state.view === "lab") state.labTab = option === "experiment" ? "experiment" : "research";
}

function updateNav() {
  const page = state.view === "decision" ? "lab" : state.view;
  document.querySelector("#page-title").textContent = "Roll";
  for (const a of document.querySelectorAll("header .seg-nav a")) {
    if (a.dataset.view === page) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
    if (a.dataset.view === "market") a.href = marketHash(state.market.theme);
    if (a.dataset.view === "lab") a.href = state.symbol ? "#lab/" + encodeURIComponent(state.symbol) + "/question" : "#lab";
  }
}

/* ---------- Account Detail Drawer ---------- */
function openAccountDrawer(acct) {
  drawerBody.replaceChildren(...[
    el("div", { class: "kpi-grid-2" },
      kpi("总资产", money(acct.total_nav)),
      kpi("可用现金", money(acct.available_cash)),
      kpi("持仓市值", money(acct.holdings_value)),
      kpi("在途权益", money(acct.receivables_value)),
    ),
    cashBreakdown(acct),
    acct.risk_budget ? el("div", { class: "stack" },
      el("div", { class: "strip-label" }, "风险预算"),
      el("div", { class: "kpi-grid-2" },
        kpi("现金保留", money(acct.risk_budget.cash_reserve)),
        kpi("总仓上限", pct(acct.risk_budget.max_total_exposure)),
        kpi("单票上限", pct(acct.risk_budget.max_symbol_exposure)),
        kpi("行业上限", pct(acct.risk_budget.max_industry_exposure)),
      ),
    ) : null,
    el("div", { class: "stack" },
      el("div", { class: "strip-label" }, "持仓批次"),
      acct.lots.length ? el("div", { class: "table-wrap" }, el("table", { class: "clean" },
        el("thead", {}, el("tr", {}, el("th", {}, "标的"), el("th", {}, "股数"), el("th", {}, "可卖"), el("th", {}, "市值"))),
        el("tbody", {}, acct.lots.map(lot => el("tr", {},
          el("td", {}, el("strong", {}, lot.name), el("span", {}, lot.tracking_status || ""),
            lot.tracking_status === "非跟踪持仓" ? accountEntry(api, state.bookId, lot.symbol, showToast) : null, el("div", { class: "watch-code" }, lot.symbol)),
          el("td", {}, String(lot.quantity)),
          el("td", {}, lot.sellable_quantity ?? "—"),
          el("td", {}, money(lot.market_value)),
        ))),
      )) : el("div", { class: "empty-state" }, "暂无持仓"),
    ),
    acct.receivables.length ? el("div", { class: "stack" },
      el("div", { class: "strip-label" }, "在途分红与送股"),
      el("div", { class: "table-wrap" }, el("table", { class: "clean" },
        el("thead", {}, el("tr", {}, el("th", {}, "标的"), el("th", {}, "金额"), el("th", {}, "股数"), el("th", {}, "结转日"))),
        el("tbody", {}, acct.receivables.map(r => el("tr", {},
          el("td", {}, r.name), el("td", {}, money(r.amount)), el("td", {}, r.quantity || "—"), el("td", {}, r.due_date || "—"),
        ))),
      )),
    ) : null,
  ].filter(Boolean));
  drawerBackdrop.hidden = false;
}

drawerClose.addEventListener("click", () => { drawerBackdrop.hidden = true; });
drawerBackdrop.addEventListener("click", e => { if (e.target === drawerBackdrop) drawerBackdrop.hidden = true; });

function kpi(title, value, sub, subClass = "") {
  return el("div", { class: "kpi" },
    el("span", { class: "kpi-label" }, title),
    el("span", { class: `kpi-value ${subClass}` }, value ?? "—"),
    sub ? el("span", { class: `kpi-sub ${subClass}` }, sub) : null,
  );
}

function isSimulatedBook(bookId) {
  return state.books.find(book => book.book_id === bookId)?.simulated ?? false;
}

async function loadBooks() {
  state.books = await api("/api/books");
  bookSelect.replaceChildren(...state.books.map(book => el("option", { value: book.book_id }, bookLabel(book))));
  const saved = sessionStorage.getItem("roll:bookId");
  state.bookId = state.books.some(book => book.book_id === saved) ? saved : "real";
  bookSelect.value = state.bookId;
  bookSelect.disabled = false;
}

bookSelect.addEventListener("change", () => {
  overviewReturn = null;
  drawerBackdrop.hidden = true;
  drawerBody.replaceChildren();
  app.replaceChildren(el("div", { class: "card empty-state", role: "status" }, "正在读取账本…"));
  state.bookId = bookSelect.value;
  sessionStorage.setItem("roll:bookId", state.bookId);
  render();
});

/* ---------- Overview ---------- */
let overviewReturn = null;
let renderSequence = 0;

function selectStock(symbol) {
  state.symbol = symbol;
  state.market.themes.watchlist.selectedSymbol = symbol;
  updateNav();
}

function pendingOrders(overview, book, refresh) {
  const items = overview.pending_orders || [];
  if (!items.length) return null;
  return el("section", {class:"card attention stack", "aria-label":"未决委托"},
    el("strong", {}, "先核对券商委托，避免重复操作。原计划到期不代表委托已撤销。"),
    items.map(item => el("div", {class:"stack"},
      el("span", {}, [item.symbol, item.session, label(item.side), item.order_id, "待核对 " + item.remaining_quantity + " 股"].join(" · ")),
      accountEntry(api, book, item.symbol, showToast, item, refresh))));
}

function currentMarketBrief() {
  const mounted = app.querySelector(".market-brief");
  return mounted?.dataset.route === location.hash ? mounted : marketBrief(api);
}

function stockLookup() {
  return stockEntry(api,state.bookId,"标的代码或名称",symbol=>{
    selectStock(symbol);
    go("overview");
  });
}

function reserveEditor(bookId, budget) {
  if (!budget) return null;
  const amount = el("input", { "aria-label": "生活费预留（元）", type: "number",
    required: true, min: 0, step: "0.01", value: budget.cash_reserve });
  const save = el("button", { class: "btn btn-primary btn-sm", type: "submit" }, "保存");
  return el("details", {}, el("summary", {}, "生活费预留 " + money(budget.cash_reserve)),
    el("form", { class: "inline-add", onsubmit: async event => {
      event.preventDefault();
      save.disabled = true;
      try {
        await api(`/api/account/${encodeURIComponent(bookId)}/cash-reserve`, {
          method: "POST", body: { budget_id: budget.budget_id, cash_reserve: amount.value },
        });
        if (state.view === "overview" && state.bookId === bookId) await render();
      } catch (err) { showToast(err.message, true); }
      finally { save.disabled = false; }
    } }, amount, save));
}

async function renderOverview() {
  const bookId = state.bookId;
  function refreshAccount() {
    if (state.bookId === bookId && state.view === "overview") {
      overviewReturn = null;
      return render();
    }
  }
  const origin = overviewReturn;
  const sequence = renderSequence;
  const ov = origin?.overview ?? await api("/api/overview", { params: { book_id: bookId } });
  if (sequence !== renderSequence || state.view !== "overview" || bookId !== state.bookId) return;
  tradeDatePill.textContent = ov.trade_date || "暂无行情";
  const acct = ov.account_summary;

  const accountCard = el("section", { class: "card" },
    el("div", { class: "card-head" },
      el("span", { class: "card-title" }, bookSelect.selectedOptions[0].textContent),
      el("button", { type: "button", class: "btn btn-ghost btn-sm", onclick: () => openAccountDrawer(acct) }, "明细"),
    ),
    el("div", { class: "hero-row" },
      el("div", { class: "hero-value" }, money(acct.total_nav)),
      acct.unrealized_pnl != null
        ? el("span", { class: `pill ${acct.unrealized_pnl >= 0 ? "pill-up" : "pill-down"}` },
            `${acct.unrealized_pnl >= 0 ? "+" : ""}${money(acct.unrealized_pnl)} (${pct(acct.unrealized_pnl_pct, true)})`)
        : el("span", { class: "pill" }, acct.initialized ? "已建账" : "未建账"),
    ),
    el("div", { class: "kpi-grid-3" },
      kpi("总仓位", pct(acct.position_ratio)),
      kpi("可用现金", money(acct.available_cash)),
      kpi("可投入", money(acct.cash_available_to_allocate)),
    ),
  );

  accountCard.append(el("div", { class: "home-money" },
    el("span", {}, "计划净占用 " + money(acct.net_commitment)),
    reserveEditor(bookId, acct.risk_budget),
    el("button", { class: "btn btn-sm", onclick: () => {
      location.hash = `#decision/${encodeURIComponent(state.symbol)}/budget`;
    } }, "调整现金预留或风险预算")));
  const todoBar = el("section", { class: "card stack home-todos" },
    el("span", { class: "card-title" }, "盘后待办"),
    el("div", { class: "todo-items" },
      ov.review_todos.map(t => el("button", {
        type: "button", class: "todo-chip",
        onclick: () => {
          if (t.kind === "register") return go("decision", t.symbol);
          overviewReturn = { overview: ov, bookId, todo: t, scrollY: window.scrollY };
          location.hash = `#decision/${encodeURIComponent(t.symbol)}/review/${encodeURIComponent(t.registration_id || "")}`;
        },
      },
        el("span", { class: "dot", style: "color:var(--warn)" }),
        el("strong", {}, t.name),
        el("span", { class: "muted" }, t.label),
      )),
    ),
  );

  const risks = el("section", { class: "card stack" },
    el("h2", { class: "card-title" }, "持仓风险与退出处置"),
    ...(ov.risk_exits || []).map(t => el("div", { class: "strip" },
      el("strong", {}, `${t.symbol} · 待执行风险退出 ${t.remaining_quantity} 股`),
      el("p", {}, (t.basis?.triggers || []).map(r => r.id).join("、") || t.basis?.thesis_status),
      accountEntry(api, bookId, t.symbol, showToast, { plan_id: t.plan_id }, refreshAccount),
      el("button", { class: "btn btn-sm", onclick: async () => {
        if (!confirm("单独撤销该账户的剩余风险退出目标？")) return;
        try { await api(`/api/account/${bookId}/risk-exits/${t.plan_id}/cancel`, { method: "POST" }); render(); }
        catch (err) { showToast(err.message, true); }
      } }, "单独撤销退出目标"))),
    ...(ov.invalidated_holdings || []).map(p => el("button", { class: "btn btn-sm",
      onclick: () => go("decision", p.symbol) }, `${p.symbol} · 预案失效，选择存量持仓处置`)),
    !(ov.risk_exits || []).length ? el("span", { class: "muted" }, "暂无待执行风险退出") : null);
  const brief = currentMarketBrief();
  const rows = ov.watchlist || [];
  for (const row of rows.filter(r => r.holding_shares > 0)) {
    risks.append(el("a", { class: "home-row", href: "#decision/" + encodeURIComponent(row.symbol) },
      el("strong", {}, row.name), el("span", {}, row.holding_shares + " 股"),
      el("span", { class: "muted" }, row.in_watchlist ? (row.latest_plan?.summary || "") : "非跟踪持仓")));
  }
  for (const t of ov.risk_exits || []) {
    todoBar.append(el("a", { class: "home-row", href: "#decision/" + encodeURIComponent(t.symbol) },
      el("strong", {}, t.symbol), el("span", {}, "待执行风险退出 · " + t.remaining_quantity + " 股")));
  }
  for (const row of rows.filter(row => row.latest_plan?.current && row.latest_plan.action === "BUY")) {
    todoBar.append(el("a", { class: "home-row", href: "#decision/" + encodeURIComponent(row.symbol) },
      el("strong", {}, row.name), el("span", {}, row.latest_plan.confirmation_status === "CONFIRMED" ? "查看已确认计划" : "查看买入计划")));
  }
  if (!todoBar.querySelector("button, a")) todoBar.append(el("span", { class: "muted" }, "当前没有待办"));
  const stocks = todayStocks(ov, row => {
    const why = el("section", {class:"strip"}, el("h3", {}, "今天为什么动"));
    const strategy = el("p");
    const params = {target_type:"stock", target_id:row.symbol};
    api("/api/research/results", {params}).then(result => {
      const current = result.layers?.stock_initial?.current;
      const finding = current?.payload?.findings?.find(f => f.kind === "interpretation");
      why.append(finding && current.basis_date === row.trade_date ? el("p", {}, finding.statement)
        : gap("当日变动解释", "归因待核，不影响行情对比", "发起个股研究并补充当日公开材料。"));
    }).catch(() => why.append(gap("个股研究", "当前无法获取归因依据", "重新打开个股研究。")));
    api("/api/strategies/" + encodeURIComponent(row.symbol)).then(items => {
      strategy.textContent = items.length + " 项规则策略 · " + items.filter(s => s.production_eligible).length + " 项获生产准入";
    }).catch(() => strategy.textContent = "策略状态未取得，请重新读取策略页。");
    return el("div", {class:"stack"}, el("div", { class: "actions" },
    el("a", { class: "btn", href: researchURL(row.symbol) }, row.in_watchlist ? "完整研究页" : "打开研究并加入观察"),
    el("a", { class: "btn", href: "#decision/" + encodeURIComponent(row.symbol) }, "查看预案"),
    accountEntry(api, bookId, row.symbol, showToast, {}, refreshAccount)),
    el("details", {class:"research-extra"}, el("summary", {}, "变动解释与策略资格"), why, strategy));
  }, stockLookup(), state.symbol, selectStock,
    row => holdingQuestion({api, symbol:row.symbol, book:bookId, watched:row.in_watchlist, notify:showToast}));
  const update = el("details", {}, el("summary", {}, "更新账户"),
    cashEventForm(acct, async data => {
      await api("/api/account/" + encodeURIComponent(bookId) + "/cash", {method:"POST", body:data});
      if (state.bookId === bookId && state.view === "overview") await render();
    }, showToast), cashBreakdown(acct));
  if (!acct.initialized) {
    accountCard.replaceChildren(el("h3",{class:"card-title"},"账户 · 未建账"),
      el("p",{class:"muted"},"研究和观察可以直接开始。准备试算仓位时再录入账户。"));
  }
  accountCard.append(acct.initialized ? update : openingBalance(async body => {
    await api("/api/account/" + encodeURIComponent(bookId) + "/baseline", {method:"POST", body});
    if (state.bookId === bookId && state.view === "overview") await render();
  }, showToast));
  const urgent = ov.risk_exits?.length || ov.invalidated_holdings?.length;
  const sidebar = el("aside", { class: "stack" }, stocks.firstElementChild, accountCard);
  const board = journeyBoard(api, bookId, rows, sidebar);
  app.replaceChildren(...[pendingOrders(ov, bookId, refreshAccount), urgent ? risks : null,
    el("div", { class: "today-stocks journey-home" }, sidebar,
      el("div",{class:"stack journey-main"},board,stocks.lastElementChild)),
    el("div", { class: urgent ? "stack" : "grid-2" }, urgent ? null : risks, todoBar),
    marketStrip(ov), temperature(ov), brief].filter(Boolean));
  if (origin) {
    await brief.ready;
    if (!todoBar.isConnected) return;
    todoBar.querySelectorAll("button")[ov.review_todos.findIndex(t => t.kind === origin.todo.kind && t.symbol === origin.todo.symbol && t.registration_id === origin.todo.registration_id)]?.focus({ preventScroll: true });
    window.scrollTo(0, origin.scrollY);
    overviewReturn = null;
  }
}

function marketEmpty(message) {
  return el("section", { class: "card" }, el("div", { class: "empty-state" }, message));
}

let marketRender = 0;
let displayedMarketTheme = null;

async function renderMarket() {
  const renderId = ++marketRender;
  const { theme, tradeDate, themes } = state.market;
  const bookId = state.bookId;
  const isCurrent = () => renderId === marketRender && state.view === "market"
    && state.market.theme === theme && state.bookId === bookId;
  const dates = await api("/api/market/dates");
  if (!isCurrent()) return;
  const observationDay = tradeDate || dates.latest_trade_date || dates.last_closed_trade_date;
  tradeDatePill.textContent = dates.latest_trade_date || "暂无行情";
  const selectTradeDate = (day, { preserveEtfReport = false } = {}) => {
    state.market.tradeDate = day || null;
    if (!preserveEtfReport) state.market.themes.etf.reportId = undefined;
    render();
  };
  const dateInput = el("input", {
    type: "date", id: "observation-date",
    max: dates.last_closed_trade_date, value: observationDay,
    onchange: () => {
      if (!dateInput.reportValidity()) return;
      selectTradeDate(dateInput.value);
    },
  });
  const controls = el("div", { class: "market-controls card" },
    el("nav", { class: "seg-nav market-themes", "aria-label": "市场主题" },
      Object.entries(MARKET_THEMES).map(([key, item]) => el("a", {
        href: marketHash(key), "aria-current": key === theme ? "page" : null,
      }, item.label)),
    ),
    el("div", { class: "market-date" },
      el("label", { for: "observation-date" }, "观察交易日"),
      dateInput,
      tradeDate ? el("button", {
        type: "button", class: "btn btn-sm",
        onclick: () => selectTradeDate(null),
      }, "最新") : null,
    ),
  );
  const themeState = themes[theme];
  const refresh = () => { if (state.view === "market" && state.market.theme === theme) render(); };
  const context = { tradeDate: observationDay, bookId, themeState, refresh, selectTradeDate, api, isCurrent };
  let content;
  try {
    content = await MARKET_THEMES[theme].render(context);
  } catch (err) {
    content = marketEmpty(err.message);
  }
  if (!isCurrent()) return;
  const scroll = displayedMarketTheme === theme ? window.scrollY : (themeState.scrollY || 0);
  app.replaceChildren(controls, content, el("details", {class:"market-research-extra"},
    el("summary", {}, "市场研判与追问"), currentMarketBrief()));
  displayedMarketTheme = theme;
  window.scrollTo(0, scroll);
}

async function renderMarketWatchlist({ tradeDate, bookId, themeState, refresh, isCurrent }) {
  const pool = await api("/api/market/watchlist", { params: { book_id: bookId, trade_date: tradeDate } });
  const benchmarks = pool.benchmarks || {};
  const benchmark = el("select", {"aria-label":"对比基准", onchange: () => {
    themeState.basis = benchmark.value;
    paintMasterDetail();
  }}, Object.entries(benchmarks).map(([code,item]) => {
    const n = Object.keys(item.closes).length;
    return el("option", {value:code,disabled:n < 2}, item.name + (n < 2 ? (n ? " · 仅一天" : " · 未接入") : ""));
  }));
  benchmark.value = themeState.basis || "000300.SH";
  const rows = pool.rows;
  const watched = rows.filter(row => row.in_watchlist).map(row => row.symbol);
  const master = el("div", { class: "stack" });
  const detail = el("section", { class: "card", "aria-label": "标的详情" });
  const range = el("select", { "aria-label": "观察池范围", onchange: () => {
    themeState.range = range.value;
    paintMasterDetail();
  } },
    el("option", { value: "all" }, "全部标的"),
    el("option", { value: "watchlist" }, "自选股"),
    el("option", { value: "holdings" }, "当前持仓"),
  );
  range.value = themeState.range;
  const addForm = stockEntry(api,bookId,"新增自选股",symbol=>{
    themeState.range="all";
    selectRow(symbol);
    showToast("已加入 "+symbol);
    refresh();
  });

  function selectRow(symbol) {
    themeState.selectedSymbol = symbol;
    if (state.view === "market" && state.market.theme === "watchlist") {
      history.replaceState(history.state, "", marketHash("watchlist", symbol));
      selectStock(symbol);
    }
  }

  async function moveSelected(symbol, offset) {
    const ordered = [...watched];
    const index = ordered.indexOf(symbol);
    const other = index + offset;
    [ordered[index], ordered[other]] = [ordered[other], ordered[index]];
    try {
      await api("/api/watchlist/order", { method: "PUT", body: { symbols: ordered } });
      refresh();
    } catch (err) { showToast(err.message, true); }
  }

  function watchActions(selected) {
    if (!selected.in_watchlist) return null;
    const index = watched.indexOf(selected.symbol);
    return el("div", { class: "actions strip" },
      el("button", {
        type: "button", class: "btn btn-sm", disabled: index === 0,
        onclick: () => moveSelected(selected.symbol, -1),
      }, "上移自选"),
      el("button", {
        type: "button", class: "btn btn-sm", disabled: index === watched.length - 1,
        onclick: () => moveSelected(selected.symbol, 1),
      }, "下移自选"),
      el("button", {
        type: "button", class: "btn btn-ghost btn-sm",
        onclick: async () => {
          try {
            await api(`/api/watchlist/${encodeURIComponent(selected.symbol)}`, { method: "DELETE" });
            refresh();
          } catch (err) { showToast(err.message, true); }
        },
      }, "移除自选"),
      el("small", {}, "移出后停止每日方案与常规风控复核。持仓改由本人关注，待执行风险退出及未决委托由账户承接。"),
    );
  }

  function focusDetails(selected) {
    const existingCard = app.querySelector(".stock-card");
    const m = selected.metrics;
    const windows = [1,5,20,60].map(days => {
      const result = aligned(m.closes, benchmarks[benchmark.value]?.closes, days);
      return {label:days + " 日", ...result, note:result ? result.start + " 至 " + result.end : "未取得"};
    });
    return el("div", { class: "strip-group" },
      el("div", { class: "focus-header" },
        el("div", { class: "focus-id" },
          el("h2", {}, selected.name),
          el("span", { class: "muted num" }, selected.symbol),
        ),
        el("div", { class: "focus-pills" },
          selected.holding_shares ? el("span", { class: "pill pill-primary" }, `持仓 ${fmtNum.format(selected.holding_shares)} 股`) : null,
          selected.in_watchlist && el("span", {class:"pill"}, "已加入观察"),
        ),
      ),
      holdingQuestion({api,symbol:selected.symbol,book:bookId,watched:selected.in_watchlist}),
      el("details",{class:"journey-advanced"},el("summary",{},"研究档案、历史与交易预案"),
      existingCard?.dataset.route === location.hash && existingCard.dataset.symbol === selected.symbol && existingCard.dataset.book === bookId
        ? existingCard : stockCard(api, selected.symbol, null, bookId)),
      el("details",{class:"journey-advanced"},el("summary",{},"行情、风险与策略"),
      el("section", {class:"strip"}, el("h3", {}, "区间涨跌 vs 基准"),
        comparisonRows(windows), windows.some(w => w.actual == null)
          ? gap("同窗收益", "仅阻断缺少报价的区间", "同步基准和个股日线。") : null),
      el("div", { class: "strip" },
        el("div", { class: "strip-label" }, m.trade_date ? `量价关系 · ${m.trade_date}` : "量价关系"),
        el("div", { class: "kpi-grid" },
          kpi("5 日", pct(m.return_5d, true), null, deltaClass(m.return_5d)),
          kpi("20 日", pct(m.return_20d, true), null, deltaClass(m.return_20d)),
          kpi("60 日", pct(m.return_60d, true), null, deltaClass(m.return_60d)),
          kpi("波动 / 回撤", pct(m.volatility_20d), `回撤 ${pct(m.max_drawdown_60d)}`),
        ),
      ),
      el("div", { class: "strip" },
        el("div", { class: "strip-label" }, "相对强弱与趋势"),
        el("div", { class: "kpi-grid-3" },
          kpi("对沪深 300 (20日)", pct(m.rel_benchmark_20d, true), null, deltaClass(m.rel_benchmark_20d)),
          kpi("对行业 (20日)", pct(m.rel_industry_20d, true), [selected.industry?.name, selected.industry?.gap].filter(Boolean).join(" · "), deltaClass(m.rel_industry_20d)),
          kpi("趋势结构", label(m.trend_state)),
        ),
      ),
      el("div", { class: "strip" },
        el("div", { class: "strip-label" }, "策略与决策"),
        el("div", { class: "kpi-grid-3" },
          kpi("策略状态", label(selected.strategy.status)),
          kpi("当前计划", selected.latest_plan?.current ? label(selected.latest_plan.action) : "暂无生效计划", selected.latest_plan?.summary || ""),
        ),
      ),
      el("div", { class: "actions" },
        el("button", { type: "button", class: "btn btn-sm", onclick: () => go("lab", selected.symbol, "experiment") }, "策略实验"),
      )),
      el("div",{class:"actions"},el("a",{href:researchURL(selected.symbol)},"个股研究"),
        el("a",{href:"#decision/"+selected.symbol},"进入交易与复盘")),
    );
  }

  function paintMasterDetail() {
    const visible = rows.filter(row => range.value === "all" ||
      (range.value === "watchlist" ? row.in_watchlist : row.holding_shares > 0));
    const selected = visible.find(row => row.symbol === themeState.selectedSymbol) || visible[0];
    if (selected && isCurrent()) {
      selectStock(selected.symbol);
    }
    const table = {
      label: "自选与持仓",
      columns: [
        { label: "标的" }, { label: "收盘（元）", numeric: true }, { label: "涨跌幅", numeric: true },
        { label: "行情日" }, { label: "持仓" },
      ],
      rows: visible.map(row => el("tr", { class: row.symbol === selected?.symbol ? "market-selected" : null },
        el("td", {}, el("button", {
          type: "button", class: "market-row-label", "aria-pressed": row.symbol === selected?.symbol ? "true" : "false",
          onclick: () => {
            const previousScroll = master.querySelector(".market-table")?.scrollLeft || 0;
            selectRow(row.symbol);
            paintMasterDetail();
            master.querySelector(".market-selected .market-row-label")?.focus({ preventScroll: true });
            master.querySelector(".market-table").scrollLeft = previousScroll;
          },
        }, el("strong", {}, row.name), " ", el("span", { class: "watch-code" }, row.symbol))),
        el("td", { class: "num" }, price(row.close)),
        el("td", { class: `num ${deltaClass(row.change_pct)}` }, pct(row.change_pct, true)),
        el("td", { class: "market-date-cell" }, row.trade_date || "—"),
        el("td", {}, row.holding_shares > 0 ? el("span", { class: "pill pill-primary" },
          row.position_ratio == null ? "持仓" : pct(row.position_ratio),
        ) : "—"),
      )),
    };
    master.replaceChildren(visible.length ? marketTable(table)
      : el("div", { class: "empty-state" }, rows.length ? "所选范围暂无标的" : "暂无自选或持仓"));
    detail.replaceChildren(selected ? focusDetails(selected) : el("div", { class: "empty-state" }, "暂无标的详情"),
      selected ? watchActions(selected) : null);
  }

  paintMasterDetail();
  return marketMasterDetail(
    el("section", { class: "card stack" },
      el("div", { class: "card-head market-list-controls" },
        el("h2", { class: "card-title" }, "自选与持仓"), range, addForm,
      ),
      el("label", {}, "对比基准 ", benchmark), master,
    ),
    detail,
  );
}

/* ---------- Symbol Switcher Bar ---------- */
function stockLinks(active) {
  const symbol = encodeURIComponent(state.symbol);
  const steps = [
    ["research","研究依据","#lab/" + symbol + "/question"], ["decision","决策与执行","#decision/" + symbol],
    ["review","复盘","#decision/" + symbol + "/forward"], ["strategy","策略验证","#lab/" + symbol + "/experiment"],
  ];
  return el("nav", {class:"stock-links stages actions", "aria-label":"股票详情"}, steps.map(([key,title,href]) =>
    el("a", {href, "aria-current":key === active ? "page" : null}, title)));
}

function symbolBar(watchlist, targetView) {
  const items = [...(watchlist || [])];
  if (!items.some(item => item.symbol === state.symbol)) items.unshift({ symbol: state.symbol, name: state.symbol });
  return el("div", { class: "symbol-chips" },
    items.map(item => el("button", {
      type: "button",
      class: `chip ${item.symbol === state.symbol ? "active" : ""}`,
      onclick: () => {
        if (targetView === "decision" && location.hash.endsWith("/forward")) {
          location.hash = `#decision/${encodeURIComponent(item.symbol)}/forward`;
        } else if (targetView==="lab" && state.labTab==="research") location.hash=researchURL(item.symbol);
        else go(targetView, item.symbol);
      },
    }, item.name)),
  );
}

/* ---------- View 2: Stock Decision & Review ---------- */
function gateDetails(plan, layer, name) {
  const statuses = {pass:"符合", blocked:"限制", check:"需核对", unknown:"待核", na:"不适用"};
  const directions = {buy:"新增", sell:"卖出", both:"买卖", strategy:"策略", unknown:"影响"};
  const reasons = plan.display?.gates?.[layer] ||
    (plan.reasons?.[layer] || []).map(code => ({status:"unknown", direction:"unknown", text:reasonLabel(code)}));
  return el("div", {class:"gate-cell"}, el("strong", {}, name),
    !reasons.length ? el("span", {}, "未记录具体依据") : null,
    reasons.map(r => el("div", {class:"gate-" + r.status, title:r.code},
      el("small", {}, directions[r.direction] + " · " + statuses[r.status]), el("p", {}, r.text),
      r.status === "unknown" && r.code ? el("small", {}, r.code) : null)));
}

function createPlanBody(plan) {
  const planBody = el("div", { class: "stack" });
  if (!plan) {
    planBody.replaceChildren(el("div", { class: "empty-state" }, "本期无有效计划"));
    return planBody;
  }
  const gates = ["可执行性", "账户风控", "投资逻辑", "策略准入", "策略信号"];
  const preview = plan.display?.status === "preview" || plan.confirmation_status === "PREVIEW";
  planBody.replaceChildren(
    el("div", { class: "hero-row" },
      el("span", { class: `${actionPillClass(plan.action)} pill-lg` }, label(plan.action)),
      el("span", { class: "muted num" }, `目标交易日 ${plan.session || "缺失"}`),
    ),
    el("div", { class: "kpi-grid" },
      kpi("计划股数", String(plan.quantity ?? "未取得")),
      kpi("当前持仓", String(plan.current_quantity ?? "未取得")),
      kpi("可卖股数", plan.sellable_quantity ?? "—"),
      kpi(preview ? "拟占用" : "资金预留", money(plan.cash_reserved)),
    ),
    plan.display ? el("p", {}, plan.display.summary + "。 " + plan.display.next_step) : null,
    el("details", {"data-plan-id":plan.plan_id}, el("summary", {}, "计划条件"),
      el("div", { class: "gate-row" }, gates.map((name, index) => gateDetails(plan, "P" + index, name)))),
  );
  return planBody;
}

async function renderRegisteredPlan(id, symbol, bookId) {
  const hash = location.hash;
  const back = el("button", { class: "btn btn-sm", onclick: () => go("overview") }, "返回盘后待办");
  const body = el("section", { class: "card stack" }, "正在读取复盘登记…");
  app.replaceChildren(el("div", { class: "view-bar" }, back), body);
  try {
    if (!id) throw new Error("此待办缺少复盘登记编号");
    const review = await api(`/api/reviews/${encodeURIComponent(id)}`);
    if (location.hash !== hash || state.bookId !== bookId) return;
    if (review.book_id !== bookId) throw new Error("当前账本没有这条复盘登记");
    body.replaceChildren(el("span", { class: "muted" }, `复盘日期 ${review.decision_date}`));
    const entry = review.plans.find(p => p.symbol === symbol);
    if (!entry) throw new Error(`该复盘登记没有标的 ${symbol}`);
    if (!entry.real_plan) throw new Error(`该复盘登记缺少 ${symbol} 的正式计划`);
    const original = el("section", { class: "card stack" }, el("h2", { class: "card-title" }, "原计划"));
    const actual = el("section", { class: "card stack" }, el("h2", { class: "card-title" }, "实际执行"),
      el("strong", {}, label(entry.actual?.status) || "待确认"));
    const shadow = el("section", { class: "card stack" }, el("h2", { class: "card-title" }, "影子账户"),
      el("strong", {}, entry.shadow ? label(entry.shadow.status) : "待结算"),
      entry.shadow_plan ? el("p", {}, `${label(entry.shadow_plan.action)} · ${entry.shadow_plan.quantity} 股`) : null);
    body.append(el("div", { class: "review-columns" }, original, actual, shadow));
    original.append(el("strong", {}, `${symbol} · 复盘登记引用的计划`), createPlanBody(entry.real_plan));
    if (entry.active_real_plan?.plan_id && entry.active_real_plan.plan_id !== entry.real_plan.plan_id) {
      original.append(el("strong", {}, "后续修订 · " + entry.active_real_plan.trigger_reason), createPlanBody(entry.active_real_plan));
    }
    for (const fill of entry.actual?.fills || []) {
      const title = "成交 " + fill.event_id;
      const terms = el("div");
      actual.append(el("section", { class: "stack", "aria-label": title },
        el("strong", {}, title), el("p", {}, `${fill.effective_at.slice(0,10)} · ${label(fill.payload.side)} ${fill.payload.quantity} 股`),
        el("button", { class: "btn btn-sm", onclick: async () => {
          try {
            const plan = await api("/api/plans/" + encodeURIComponent(fill.plan_id));
            terms.replaceChildren(revisionCard(plan.revision_comparison, api, plan.followup_research));
          } catch (err) { terms.textContent = err.message; }
        } }, "查看下单时的计划"), terms));
    }
    for (const result of entry.research_results || []) {
      body.append(el("button", { class: "btn btn-sm", onclick: () => {
        state.selectedTaskId = result.task_id; go("lab", symbol, "research");
      } }, "新研究结果待查看"));
    }
    if (review.mode === "live") shadow.append(openingEvidenceForm(api, review, symbol));
    if (review.mode && review.mode !== "reconstructed") {
      shadow.append(el("button", { class: "btn btn-sm", type: "button", onclick: async () => {
        try {
          await api(`/api/reviews/${encodeURIComponent(id)}/settle`, { method: "POST", body: {} });
          showToast("影子结算已更新");
          await render();
        } catch (err) { showToast(err.message, true); }
      } }, "结算此登记的影子账户"));
    }
    if (review.mode && review.mode !== "reconstructed") {
      actual.append(actualOutcomeForm(api, id, symbol, showToast, render));
    }
    if (review.mode && review.mode !== "reconstructed") body.append(decisionFlow({
      api, book: review.actual_book_id, simulated: isSimulatedBook(review.actual_book_id), symbol, watchlist: [], notify: showToast, registrationId: id }));
  } catch (err) {
    if (location.hash !== hash || state.bookId !== bookId) return;

    body.replaceChildren(el("div", { class: "empty-state" }, err.message));
  }
}

async function renderDecision(existingFlow = null) {
  const sequence = renderSequence;
  const hash = location.hash;
  const bookId = state.bookId;
  const simulated = isSimulatedBook(bookId);
  const reviewMode = simulated ? "rehearsal" : "live";
  const [, , source, id] = hash.slice(1).split("/");
  if (source === "review") {
    await renderRegisteredPlan(decodeURIComponent(id || ""), state.symbol, bookId);
    if (hash === location.hash && state.bookId === bookId) app.prepend(stockLinks("review"));
    return;
  }
  if (source === "budget") {
    const account = await api("/api/account", { params: { book_id: bookId } });
    if (location.hash !== hash || state.bookId !== bookId) return;
    app.replaceChildren(stockLinks("decision"), decisionFlow({ api, book: bookId, simulated, symbol: state.symbol, watchlist: [],
      notify: showToast, budgetAccount: account }));
    return;
  }
  const [watchlist, plans, reviews, strategies, followups, overview] = await Promise.all([
    api("/api/watchlist"),
    api("/api/plans", { params: { book_id: state.bookId, display:true } }),
    api("/api/reviews", { params: { book_id: state.bookId } }),
    api(`/api/strategies/${encodeURIComponent(state.symbol)}`),
    api(`/api/research/${encodeURIComponent(state.symbol)}/followups`, { params: { mode: reviewMode } }).catch(() => []),
    api("/api/overview", { params: { book_id: bookId, include_watchlist: false } }),
  ]);

  if (sequence !== renderSequence || state.view !== "decision" || location.hash !== hash || state.bookId !== bookId) return;
  const symbol = state.symbol;
  const matchingPlans = plans.filter(p => p.symbol === symbol && p.book_id === bookId);
  const activePlan = matchingPlans.find(p => p.display?.current && p.session === overview.target_session) || null;
  const prior = matchingPlans.filter(p => p !== activePlan && p.display?.status !== "future").reverse();
  const latestReview = reviews.findLast(review => review.plans?.some(plan => plan.symbol === state.symbol)) || null;
  const reviewEntry = latestReview?.plans?.find(p => p.symbol === state.symbol) || null;

  const planBody = el("div", {}, createPlanBody(activePlan));
  const trialBody = el("section", {class:"trial-plan stack", hidden:true, "aria-label":"试算结果"});
  const history = prior.length ? el("details", {class:"prior-plans", open:!prior[0].display},
    el("summary", {}, "其他记录 · 不作为当前计划（" + prior.length + "）"),
    prior.map(p => el("div", {class:"stack"},
      el("strong", {}, ({expired:"已过期", candidate:"仅候选，未生效", closed:"已无剩余额度"})[p.display?.status] || "时效待核"),
      createPlanBody(p)))) : null;


  const forward = forwardPanel({ api, bookId, reviewMode, symbol: state.symbol, notify: showToast, refresh: render });

  const planCard = el("section", { class: "card stack" },
    el("div", { class: "card-head" },
      el("span", { class: "card-title" }, symbol + " · 交易计划 · " + (overview.target_session || "目标日待核")),
      el("div", { class: "actions" },
        el("button", {
          type: "button", class: "btn btn-sm",
          onclick: async event => {
            const button = event.currentTarget;
            button.disabled = true;
            trialBody.hidden = true;
            try {
              const res = await api("/api/plans/preview", {
                method: "POST", params:{display:true}, body: planRequest(bookId, simulated, [symbol]),
              });
              if (!trialBody.isConnected) return;
              const selected = res.plans?.find(p => p.symbol === symbol && p.book_id === bookId);
              trialBody.replaceChildren(el("strong", {}, "试算 · 未生效，不改变资金占用"),
                selected ? createPlanBody(selected) : el("p", {}, "该证券暂无试算结果"));
              trialBody.hidden = false;
            } catch (err) { if (button.isConnected) showToast(err.message, true); }
            finally { button.disabled = false; }
          },
        }, "只读复核 · 预览裁决"),
        el("button", { type: "button", class: "btn btn-primary btn-sm",
          onclick: () => forward.open() }, "盘后登记"),
      ),
    ),
    planBody, trialBody, history, el("a", {href:researchURL(symbol)}, "打开个股研究"),
    activePlan?.comparison?.holding_exits?.length ? el("div", { class: "actions" },
      el("strong", {}, "预案失效 · 存量持仓处置"),
      el("button", { class: "btn btn-sm", onclick: async () => {
        try {
          await api(`/api/account/${bookId}/risk-exits/${activePlan.plan_id}`, { method: "POST" });
          go("overview");
        } catch (err) { showToast(err.message, true); }
      } }, "转入预设风险退出"),
      el("button", { class: "btn btn-sm", onclick: () => go("lab", state.symbol) }, "紧急研究跟进"),
      el("button", { class: "btn btn-sm", onclick: e => {
        const form = e.target.closest("section").querySelector("details:has([aria-label=录入类型])"); form.open = true;
        form.scrollIntoView({ block: "nearest" });
      } }, "手动退出规划")) : null,
    accountEntry(api, bookId, symbol, showToast,
      activePlan && ["BUY","SELL"].includes(activePlan.action) ? activePlan : {}, render),
    trackingControls({ api, watchlist, book: bookId, simulated, symbol: state.symbol, strategies, refresh: render, notify: showToast }),
  );

  // Right Card: Execution & Review + Followup Launch
  const reviewCard = el("section", { class: "card stack" },
    el("div", { class: "card-head" },
      el("span", { class: "card-title" }, "执行与复盘"),
      latestReview ? el("a", { class: "btn btn-sm",
        href: `#decision/${encodeURIComponent(state.symbol)}/review/${encodeURIComponent(latestReview.registration_id)}` },
        "打开原复盘登记") : null,
      latestReview ? el("button", {
        type: "button", class: "btn btn-sm",
        onclick: async () => {
          try {
            await api(`/api/reviews/${encodeURIComponent(latestReview.registration_id)}/settle`, { method: "POST", body: {} });
            showToast("影子结算已更新");
            render();
          } catch (err) { showToast(err.message, true); }
        },
      }, "结算影子") : null,
    ),
    reviewEntry ? el("div", { class: "kpi-grid-3" },
      kpi("正式计划", label(reviewEntry.real_plan.action), `${reviewEntry.real_plan.quantity} 股`),
      kpi("影子模拟", reviewEntry.shadow ? label(reviewEntry.shadow.status) : "待结算", label(reviewEntry.shadow_plan.action)),
      kpi("实际执行", label(reviewEntry.actual.status)),
    ) : el("div", { class: "empty-state" }, "暂无复盘记录"),
    latestReview && reviewEntry ? actualOutcomeForm(api, latestReview.registration_id, state.symbol, showToast, render) : null,
    followups.length ? el("div", { class: "strip" },
      el("div", { class: "strip-label" }, "待跟进线索"),
      el("div", { class: "stack" }, followups.map(f => el("div", { class: "task-item" },
        el("div", { class: "task-top" },
          el("span", { class: "task-q" }, f.hypothesis || f.trigger_id),
          el("button", {
            type: "button", class: "btn btn-primary btn-xs",
            onclick: async () => {
              try {
                const res = await api("/api/research/tasks/from-followup", {
                  method: "POST", body: { followup_id: f.followup_id },
                });
                state.selectedTaskId = res.task_id;
                showToast("已发起跟进研究");
                go("lab", state.symbol, "research");
              } catch (err) { showToast(err.message, true); }
            },
          }, "发起跟进研究"),
        ),
        stockCard(api, f.symbol, f.followup_id, bookId),
      ))),
    ) : el("a", { class: "btn btn-sm", href: "#lab/" + encodeURIComponent(state.symbol) }, "打开个股研究"),
  );

  const review = source === "forward";
  const heading = stockLinks(review ? "review" : "decision");
  const flow = review ? null : existingFlow || decisionFlow({ api, book:bookId, simulated, symbol, notify:showToast,
    initialConfirmedBuys:overview.confirmed_buys,
    registrationId:latestReview?.actual_book_id === bookId ? latestReview.registration_id : null,
    onChanged:async () => {
      if (flow.isConnected && state.bookId === bookId && hash === location.hash) {
        try { await renderDecision(flow); }
        catch (err) { showToast("已提交，计划显示待刷新 · " + err.message, true); }
      }
    } });
  const panels = review ? [reviewCard, forward.root] : [planCard,
    flow,
    watchlist.some(item => item.symbol === state.symbol)
      ? subjectivePlanPanel({ api, book: bookId, symbol: state.symbol, strategies }) : null, forward.root];
  tradeDatePill.textContent = overview.trade_date || "未取得";
  app.replaceChildren(heading, symbolBar(watchlist, "decision"),
    el("div", {class:"stack"}, pendingOrders(overview, bookId, render), el("div", {class:"grid-split"}, panels)));

}

/* ---------- View 3: Research & Strategy Lab ---------- */
function stripFrontmatter(md) {
  if (!md) return "";
  const lines = md.replace(/^\ufeff/, "").split("\n");
  if (lines[0] === "---") {
    const end = lines.indexOf("---", 1);
    if (end > 0) return lines.slice(end + 1).join("\n").trim();
  }
  return md.trim();
}

async function renderJourney(book, symbol, sequence) {
  const autoStart=takeLaunch(book,symbol);
  const current=()=>sequence===renderSequence && book===state.bookId && symbol===state.symbol;
  const [watchlist,overview]=await Promise.all([
    api("/api/watchlist"),api("/api/overview",{params:{book_id:book}}).catch(()=>null)
  ]);
  if (!current()) return;
  const watched=watchlist.find(w=>w.symbol===symbol);
  const row=overview?.watchlist?.find(w=>w.symbol===symbol);
  const name=watched?.name || row?.name || symbol;
  tradeDatePill.textContent=overview?.trade_date || "行情待核";
  const select=el("select",{"aria-label":"切换研究股票",onchange:()=>{location.hash=researchURL(select.value);}},
    (!watched ? [{symbol,name},...watchlist] : watchlist).map(w=>el("option",{value:w.symbol},w.name)));
  select.value=symbol;
  const add=el("button",{class:"btn",onclick:async()=>{
    add.disabled=true;
    try {
      await api("/api/watchlist",{method:"POST",body:{symbol}});
      if (current()) render();
    } catch (e) { add.disabled=false; showToast(e.message,true); }
  }},"加入观察");
  const decision=el("a",{href:"#decision/"+symbol},"计划与执行 →");
  const card=el("section",{class:"card journey-paper"},
    el("div",{class:"journey-heading"},
      el("div",{},el("small",{},watched?"观察池 · 个股决策":"个股研究"),
        el("h2",{},name, name!==symbol && el("span",{},symbol))),
      el("div",{class:"actions"},!watched && add,select)),
    !overview && el("p",{class:"muted"},"暂未读取账户风险，请在交易前核对。"),
    row && (row.holding_shares || row.latest_plan?.current || overview.risk_exits?.some(x=>x.symbol===symbol))
      ? holdingSummary(overview,row) : null,
    holdingQuestion({api,symbol,book,watched:Boolean(watched),autoStart:autoStart && Boolean(watched)}),
    el("details",{class:"journey-advanced"},el("summary",{},"研究档案、历史与交易预案"),
      stockCard(api,symbol,null,book),el("div",{class:"actions"},
        el("a",{href:"#lab/"+symbol+"/research"},"档案与跟踪设置"),
        el("a",{href:"#lab/"+symbol+"/experiment"},"策略验证"))));
  app.replaceChildren(el("div",{class:"journey-page stack"},
    el("nav",{class:"journey-breadcrumb"},el("a",{href:"#overview"},"← 今日"),
        el("a",{href:"#market/watchlist/"+symbol},"观察池"),decision,
        el("a",{href:"#decision/"+symbol+"/forward"},"复盘")),
    overview && pendingOrders(overview,book,render),card));
  window.scrollTo(0,0);
}

async function renderLab() {
  const sequence = renderSequence;
  const hash = location.hash;
  clearTimeout(state.pollTimer);
  const { bookId, symbol } = state;
  if (hash.endsWith("/question")) return renderJourney(bookId,symbol,sequence);
  const [watchlist, dossier, tasks, devTasks, strategies, experiments, overview] = await Promise.all([
    api("/api/watchlist"),
    api(`/api/research/${encodeURIComponent(state.symbol)}/dossiers`).catch(() => null),
    api("/api/research/tasks", { params: { symbol: state.symbol, kind: "dossier" } }),
    api("/api/research/tasks", { params: { symbol: state.symbol, kind: "development_experiment" } }),
    api(`/api/strategies/${encodeURIComponent(state.symbol)}`),
    api("/api/experiments", { params: { symbol: state.symbol } }),
    api("/api/overview", {params:{book_id:bookId}}),
  ]);

  if (sequence !== renderSequence || state.view !== "lab" || location.hash !== hash || state.bookId !== bookId) return;
  const hasActive = [...tasks, ...devTasks].some(t => ["pending", "running", "cancelling"].includes(t.latest_attempt?.status));
  if (hasActive && state.view === "lab") {
    state.pollTimer = setTimeout(() => { if (state.view === "lab") renderLab(); }, 1500);
  }

  let content;
  if (state.labTab === "research") {
    content = await buildResearchTab(dossier, tasks);
  } else {
    content = await buildExperimentTab(devTasks, strategies, experiments);
  }

  if (sequence !== renderSequence || state.view !== "lab" || location.hash !== hash || state.bookId !== bookId) return;
  tradeDatePill.textContent = overview.trade_date || "未取得";
  const watched = watchlist.find(item => item.symbol === symbol);
  const existing = app.querySelector(".stock-card");
  const sameReader = existing?.dataset.route === hash && existing.dataset.book === bookId && existing.dataset.symbol === symbol;
  const reader = state.labTab === "research" &&
    (sameReader ? existing : stockCard(api, symbol, null, bookId, refreshPublishedDossier));
  if (reader && sameReader && app.querySelector(".legacy-research-tools[open]:not([data-auto-open])")) {
    content.querySelector(".legacy-research-tools").open = true;
  }
  async function refreshPublishedDossier() {
    const current = () => reader.isConnected && location.hash === hash && state.bookId === bookId;
    try {
      const latest = await api(`/api/research/${encodeURIComponent(symbol)}/dossiers`);
      if (current()) app.querySelector(".thesis-card")?.replaceWith(thesisCard(latest));
    } catch (err) { if (current()) showToast(err.message, true); }
  }
  const tracking = trackingControls({ api, watchlist, book: bookId, simulated: isSimulatedBook(bookId), symbol, strategies,
    refresh: render, notify: showToast });
  const trackingSection = watched && hash.endsWith("/question") ?
    el("details", {}, el("summary", {}, "规则策略与跟踪设置"), tracking) : tracking;
  const row = overview.watchlist?.find(item => item.symbol === symbol);
  const question = reader && ((sameReader && app.querySelector(".holding-question")) ||
    holdingQuestion({api, symbol, book:bookId, notify:showToast}));
  app.replaceChildren(
    stockLinks(reader ? "research" : "strategy"), symbolBar(watchlist, "lab"),
    el("div", {class:"stack"}, pendingOrders(overview, bookId, render),
      reader && row && holdingSummary(overview, row), reader && !row && el("h2", {}, symbol), question),
    el("section", { class: "card card-head" }, el("h2", {}, watched?.name || symbol),
      watched ? trackingSection : el("button", { class: "btn btn-sm", onclick: async event => {
        event.currentTarget.disabled = true;
        try { await api("/api/watchlist", { method: "POST", body: { symbol } }); await render(); }
        catch (err) { showToast(err.message, true); await render(); }
      } }, "加入观察")),
    el("div", {class:reader ? "grid-split" : "stack"}, reader, content),
  );
}

function thesisCard(dossier) {
  return el("section", { class: "card stack thesis-card", "aria-label": "当前生效逻辑", "data-dossier":dossier?.version },
    el("div", { class: "card-head" },
      el("span", { class: "card-title" }, "当前生效逻辑"),
      dossier ? el("span", { class: "muted num" }, "有效至 " + (dossier.valid_until?.slice(0,10) || "未取得")) : null,
    ),
    dossier ? el("div", { class: "stack" },
      el("div", { class: "focus-pills" },
        el("span", { class: gatePillClass(dossier.fundamental_gate) }, `基本面 · ${label(dossier.fundamental_gate)}`),
        el("span", { class: thesisPillClass(dossier.thesis_status) }, `逻辑 · ${label(dossier.thesis_status)}`),
      ),
      el("p", {}, "策略白名单 · " + (dossier.strategy_whitelist?.join("、") || "无")),
      el("div", {}, "证伪触发条件", dossier.invalidation_triggers?.length
        ? el("ul", {}, dossier.invalidation_triggers.map(t => el("li", {},
          [t.condition || t.description || t.feature || t.id, t.operator, t.threshold, t.effect]
            .filter(v => v != null).join(" "))))
        : " · 无"),
      dossier.hypothesis ? el("p", {}, dossier.hypothesis) : null,
    ) : el("div", { class: "empty-state" }, "尚未发布研究档案"),
  );
}

async function buildResearchTab(dossier, tasks) {
  if (tasks.length && !tasks.some(t => t.task_id === state.selectedTaskId)) {
    state.selectedTaskId = tasks[0].task_id;
  }
  const selected = tasks.find(t => t.task_id === state.selectedTaskId) || null;
  const latestAttempt = selected?.latest_attempt || null;
  let draftData = null;
  if (latestAttempt?.draft_version) {
    draftData = await api(`/api/research/${encodeURIComponent(state.symbol)}/drafts`, {
      params: { version: latestAttempt.draft_version },
    }).catch(() => null);
  }

  const taskListCard = el("section", { class: "card stack" },
    el("div", { class: "card-head" }, el("span", { class: "card-title" }, "研究任务")),
    tasks.length ? el("div", { class: "stack" }, tasks.map(t => {
      const att = t.latest_attempt || {};
      const running = ["pending", "running", "cancelling"].includes(att.status);
      return el("div", {
        class: `task-item ${selected && t.task_id === selected.task_id ? "active" : ""}`,
        onclick: () => { state.selectedTaskId = t.task_id; renderLab(); },
      },
        el("div", { class: "task-top" },
          el("span", { class: "task-q" }, t.question),
          el("span", { class: running ? "pill pill-primary" : att.status === "draft_ready" ? "pill pill-down" : att.status === "blocked" ? "pill pill-warn" : "pill" },
            running ? el("span", { class: "dot dot-pulse" }) : null,
            label(att.status),
          ),
        ),
        el("div", { class: "actions" },
          running ? el("button", {
            type: "button", class: "btn btn-danger btn-xs",
            onclick: async e => {
              e.stopPropagation();
              await api(`/api/research/attempts/${encodeURIComponent(att.attempt_id)}/cancel`, { method: "POST" });
              showToast("已请求取消");
              renderLab();
            },
          }, "取消") : null,
          !running ? el("button", {
            type: "button", class: "btn btn-xs",
            onclick: async e => {
              e.stopPropagation();
              await api(`/api/research/tasks/${encodeURIComponent(t.task_id)}/retry`, { method: "POST", body: {} });
              showToast("已发起重试");
              renderLab();
            },
          }, "重试") : null,
        ),
      );
    })) : el("div", { class: "empty-state" }, "暂无研究任务"),
  );

  // Right Column: New Task Form + Selected Draft Review & Publish (ZERO evidence/source lists!)
  const qInput = el("input", { placeholder: "研究问题（初研可留空）" });
  const basisSel = el("select", {},
    el("option", { value: "stock-close" }, "收盘量价"),
    el("option", { value: "industry-comparison" }, "行业相对强弱"),
    el("option", { value: "announcement" }, "公开材料"),
  );
  const newTaskCard = el("section", { class: "card stack" },
    el("div", { class: "card-head" }, el("span", { class: "card-title" }, "发起研究")),
    el("button", { class: "btn btn-sm", onclick: async () => {
      try {
        const receipt = await api("/api/research/tasks", { method: "POST", body: { symbol: state.symbol } });
        state.selectedTaskId = receipt.task_id;
        renderLab();
      } catch (err) { showToast(err.message, true); }
    } }, "新建档案任务"),
    el("button", { class: "btn btn-sm", onclick: async () => {
      try {
        const receipt = await api("/api/research/tasks", { method: "POST", body: {
          symbol: state.symbol, question: qInput.value.trim() || "深研投资假设、反证与策略验证缺口",
          basis: basisSel.value } });
        state.selectedTaskId = receipt.task_id;
        renderLab();
      } catch (err) { showToast(err.message, true); }
    } }, "发起深研"),
    el("form", {
      class: "form-grid",
      onsubmit: async e => {
        e.preventDefault();
        try {
          const res = await api("/api/research/tasks", {
            method: "POST",
            body: { symbol: state.symbol, question: qInput.value.trim(), basis: basisSel.value },
          });
          state.selectedTaskId = res.task_id;
          qInput.value = "";
          showToast("研究任务已启动");
          renderLab();
        } catch (err) { showToast(err.message, true); }
      },
    },
      el("div", { class: "field" }, el("label", {}, "问题"), qInput),
      el("div", { class: "field" }, el("label", {}, "研究维度"), basisSel),
      el("div", { class: "actions" }, el("button", { type: "submit", class: "btn btn-primary btn-sm" }, "发起研究")),
    ),
  );

  const reviewerInput = el("input", { placeholder: "确认人", required: true });
  const draftCard = draftData ? el("section", { class: "card stack" },
    el("div", { class: "card-head" },
      el("span", { class: "card-title" }, "草稿审阅与发布"),
      el("div", { class: "focus-pills" },
        el("span", { class: gatePillClass(draftData.fundamental_gate) }, label(draftData.fundamental_gate || "unknown")),
        el("span", { class: thesisPillClass(draftData.thesis_status) }, label(draftData.thesis_status || "unknown")),
      ),
    ),
    el("div", { class: "draft-body" }, stripFrontmatter(draftData.markdown)),
    el("form", {
      class: "inline-add",
      onsubmit: async e => {
        e.preventDefault();
        try {
          await api(`/api/research/${encodeURIComponent(state.symbol)}/dossiers`, {
            method: "POST",
            body: { version: draftData.version, reviewer: reviewerInput.value.trim() },
          });
          showToast("已发布新版本研究档案");
          go("decision", state.symbol);
        } catch (err) { showToast(err.message, true); }
      },
    }, reviewerInput, el("button", { type: "submit", class: "btn btn-primary btn-sm" }, "确认发布")),
  ) : null;

  const open = tasks.some(t => t.awaiting_publication || ["pending", "running", "cancelling"].includes(t.latest_attempt?.status));
  return el("div", { class: "stack" }, thesisCard(dossier),
    el("details", { class: "card legacy-research-tools", open, "data-auto-open": open },
      el("summary", {}, "高级 · 旧版档案任务与原始 Markdown 草稿"),
      el("div", { class: "grid-split" }, taskListCard, el("div", { class: "stack" }, newTaskCard, draftCard)),
    ),
  );
}

async function buildExperimentTab(devTasks, strategies, experiments) {
  if (devTasks.length && !devTasks.some(t => t.task_id === state.selectedDevTaskId)) {
    state.selectedDevTaskId = devTasks[0].task_id;
  }
  const selectedDev = devTasks.find(t => t.task_id === state.selectedDevTaskId) || null;
  let devDetail = null;
  if (selectedDev) {
    devDetail = await api(`/api/development/tasks/${encodeURIComponent(selectedDev.task_id)}`).catch(() => null);
  }
  const run = experiments.find(item => item.run_id === state.selectedRunId) || experiments[0];
  const formalReport = run ? await api(`/api/experiments/${encodeURIComponent(run.run_id)}`) : null;
  const runSelect = experiments.length ? el("select", { "aria-label": "正式回测记录", onchange: event => {
    state.selectedRunId = event.target.value;
    renderLab();
  } }, experiments.map(item => el("option", { value: item.run_id, selected: item === run },
    `${item.frozen_at.slice(0, 10)} · 回测`))) : null;
  const registryCard = el("section", { class: "card stack" },
    el("h2", { class: "card-title" }, "策略准入"),
    strategies.map(entry => el("div", { class: "strip" },
      el("strong", {}, entry.strategy.name || "规则策略"),
      el("div", {}, (entry.production_eligible ? "生产可用" : label(entry.status))),
      el("small", {}, "历史验收 · " + (entry.acceptance?.independent_run?.verdict || "待完成")
        + "　前向评估 · " + (entry.forward_review?.verdict || "待完成")))),
    !strategies.length ? el("div", { class: "empty-state" }, "暂无策略") : null);
  const formalCard = el("section", { class: "card stack" },
    el("div", { class: "card-head" }, el("h2", { class: "card-title" }, "正式回测"), runSelect),
    formalReport?.windows?.acceptance ? el("div", { class: "table-wrap" }, el("table", { class: "clean" },
      el("thead", {}, el("tr", {}, el("th", {}, "策略路径"), el("th", {}, "净收益"), el("th", {}, "最大回撤"), el("th", {}, "成交笔数"))),
      el("tbody", {}, [
        ["trend", "趋势策略"], ["buy_and_hold", "买入持有"], ["no_active_trading", "不主动交易"],
      ].map(([key, title]) => {
        const m = formalReport.windows.acceptance.paths[key];
        return el("tr", {},
          el("td", {}, el("strong", {}, title)),
          el("td", { class: deltaClass(m.total_return) }, pct(m.total_return, true)),
          el("td", {}, pct(m.max_drawdown)),
          el("td", {}, String(m.fills)),
        );
      })),
    )) : el("div", { class: "empty-state" }, "暂无正式回测"),
  );

  // Main Card: E0 / E1 Development Comparison & Archive
  const receipt = devDetail?.development_receipt;
  const devAttempt = devDetail?.attempts?.at(-1);
  const archives = selectedDev?.archives || [];

  const sessions = receipt?.sessions || [];
  const principal = Number(receipt?.preset?.protocol?.initial_cash_cny);
  const chart = sessions.length && principal > 0 ? percentChart(
    ["e0", "e1"].map((key, index) => ({
      name: key.toUpperCase(), color: ["#2563eb", "#0f766e"][index],
      samples: sessions.map(day => {
        const nav = day.paths?.[key]?.valuation?.nav;
        return nav == null ? null : (Number(nav) / principal - 1) * 100;
      }),
    })), sessions.length, "E0 与 E1 累计收益率", "暂无可比较的净值") : null;

  const conclusionSel = el("select", {},
    el("option", { value: "actions_identical" }, "动作一致"),
    el("option", { value: "single_segment" }, "集中于单段"),
    el("option", { value: "evidence_insufficient" }, "样本不足"),
    el("option", { value: "multiple_segments" }, "多段存在差异"),
  );
  const decisionSel = el("select", {},
    el("option", { value: "stop" }, "停止扩展"),
    el("option", { value: "continue" }, "继续研究"),
  );
  const revInput = el("input", { placeholder: "审阅人", required: true });
  const reasonInput = el("input", { placeholder: "停止或继续理由", required: true });

  const devCard = el("section", { class: "card stack" },
    el("div", { class: "card-head" },
      el("span", { class: "card-title" }, "开发对照实验（E0 / E1）"),
      el("button", {
        type: "button", class: "btn btn-primary btn-sm",
        onclick: async () => {
          try {
            const res = await api("/api/development/tasks", { method: "POST", body: { symbol: state.symbol } });
            state.selectedDevTaskId = res.task_id;
            showToast("已发起 E0/E1 对照实验");
            renderLab();
          } catch (err) { showToast(err.message, true); }
        },
      }, "运行 E0/E1 对照"),
    ),
    devTasks.length > 1 ? el("div", { class: "symbol-chips" }, devTasks.slice(0, 6).map((t, idx) =>
      el("button", {
        type: "button",
        class: `chip ${selectedDev && t.task_id === selectedDev.task_id ? "active" : ""}`,
        onclick: () => { state.selectedDevTaskId = t.task_id; renderLab(); },
      }, `对照 #${devTasks.length - idx} · ${label(t.latest_attempt?.status)}`),
    )) : null,
    receipt?.metrics ? el("div", { class: "stack" },
      el("div", { class: "kpi-grid" },
        kpi("E0 净收益", pct(receipt.metrics.e0.total_return, true), `回撤 ${pct(receipt.metrics.e0.max_drawdown)}`, deltaClass(receipt.metrics.e0.total_return)),
        kpi("E1 净收益", pct(receipt.metrics.e1.total_return, true), `回撤 ${pct(receipt.metrics.e1.max_drawdown)}`, deltaClass(receipt.metrics.e1.total_return)),
        kpi("拦截买入", String(receipt.opportunities?.market_filter?.blocked_buy_count ?? 0), `候选 ${receipt.opportunities?.market_filter?.eligible_e1_buy_candidates ?? 0}`),
        kpi("成交对比", `${receipt.metrics.e0.fills} / ${receipt.metrics.e1.fills}`, "E0 / E1"),
      ),
      chart,
      receipt.attribution?.segments?.length ? el("div", { class: "table-wrap" }, el("table", { class: "clean" },
        el("thead", {}, el("tr", {}, el("th", {}, "持仓区段"), el("th", {}, "净值差异"), el("th", {}, "费用差"))),
        el("tbody", {}, receipt.attribution.segments.slice(0, 8).map(seg => el("tr", {},
          el("td", {}, `${seg.start} — ${seg.end}`),
          el("td", { class: deltaClass(seg.net_difference) }, money(seg.net_difference)),
          el("td", {}, money(seg.cost_difference)),
        ))),
      )) : null,
      archives.length ? el("div", { class: "focus-pills" },
        el("span", { class: "pill pill-primary" }, `已归档 · ${label(archives.at(-1).conclusion)} · ${label(archives.at(-1).decision)}`),
        el("span", { class: "muted" }, archives.at(-1).reason),
      ) : null,
      devAttempt?.status === "report_ready" ? el("form", {
        class: "form-grid strip",
        onsubmit: async e => {
          e.preventDefault();
          try {
            const segRefs = conclusionSel.value === "multiple_segments"
              ? (receipt.attribution?.segments || []).filter(s => s.net_difference && Number(s.net_difference) !== 0).slice(0, 2).map(s => s.ref)
              : [];
            await api(`/api/development/tasks/${encodeURIComponent(selectedDev.task_id)}/archive`, {
              method: "POST",
              body: {
                attempt_id: devAttempt.attempt_id,
                report_version: devAttempt.report_version,
                conclusion: conclusionSel.value,
                decision: decisionSel.value,
                reviewer: revInput.value.trim(),
                reason: reasonInput.value.trim(),
                segment_refs: segRefs,
                sizing_rule: decisionSel.value === "continue" ? "固定 50% 仓位上限" : null,
                measurement: decisionSel.value === "continue" ? "共同起点逐日净值与分段贡献" : null,
              },
            });
            showToast("实验结论已归档");
            renderLab();
          } catch (err) { showToast(err.message, true); }
        },
      },
        el("div", { class: "field-row" },
          el("div", { class: "field" }, el("label", {}, "结论类别"), conclusionSel),
          el("div", { class: "field" }, el("label", {}, "下一步"), decisionSel),
        ),
        el("div", { class: "field-row" },
          el("div", { class: "field" }, el("label", {}, "审阅人"), revInput),
          el("div", { class: "field" }, el("label", {}, "理由"), reasonInput),
        ),
        el("div", { class: "actions" }, el("button", { type: "submit", class: "btn btn-primary btn-sm" }, "归档实验结论")),
      ) : null,
    ) : el("div", { class: "empty-state" }, "暂无开发对照记录"),
  );

  return el("div", { class: "stack" }, devCard, el("div", { class: "grid-2" }, formalCard, registryCard));
}

/* ---------- Router ---------- */
async function render() {
  const sequence = ++renderSequence;
  const hash = location.hash;
  parseHash();
  const bookId = state.bookId;
  if (state.view !== "overview" && (!hash.startsWith("#decision/") || hash.split("/")[2] !== "review")) {
    overviewReturn = null;
  }
  if (displayedMarketTheme && (state.view !== "market" || displayedMarketTheme !== state.market.theme)) {
    state.market.themes[displayedMarketTheme].scrollY = window.scrollY;
    displayedMarketTheme = null;
  }
  updateNav();
  try {
    if (state.view === "lab" && !state.symbol) {
      app.replaceChildren(el("section", {class:"card stack"}, el("h2", {}, "研究哪只股票？"), stockLookup()));
      return;
    }
    if (state.view === "overview") await renderOverview();
    else if (state.view === "market") await renderMarket();
    else if (state.view === "decision") await renderDecision();
    else await renderLab();
  } catch (err) {
    if (sequence === renderSequence && hash === location.hash && bookId === state.bookId) app.replaceChildren(el("div", { class: "card empty-state" }, err.message));
  }
}

const settingsPanel=document.querySelector("#journey-settings");
settingsPanel.addEventListener("toggle",async()=>{
  if (!settingsPanel.open) return;
  const area=settingsPanel.querySelector(".actions");
  area.textContent="读取中…";
  try {
    const conf=await api("/api/settings/research-harness");
    const names={codex:"Codex · GPT 6.3 Astra",offline:"仅离线",deepseek:"DeepSeek"};
    const select=el("select",{"aria-label":"研究助手"},
      el("option",{value:""},"跟随项目默认"),
      conf.available.map(name=>el("option",{value:name},names[name] || name)));
    select.value=conf.override || "";
    const info=el("small",{role:"status"});
    const describe=c=>{info.textContent="个股提问使用 "+(names[c.stock_question] || c.stock_question)+"。手动指定会同时影响其他研究任务。";};
    describe(conf);
    const save=el("button",{type:"button",class:"btn btn-sm",onclick:async()=>{
      save.disabled=select.disabled=true;
      try {
        describe(await api("/api/settings/research-harness",{method:"POST",body:{name:select.value||null}}));
        info.textContent="已保存，请返回个股提交研究。"+info.textContent;
      } catch(e) {info.textContent=e.message;}
      finally {save.disabled=select.disabled=false;}
    }},"保存选择");
    area.replaceChildren(select,save,info);
  } catch(e) {area.textContent=e.message;}
});
try {
  await loadBooks();
  window.addEventListener("hashchange", render);
  render();
} catch (err) {
  app.replaceChildren(el("div", { class: "card empty-state" }, err.message));
}
mountSync({ api, notify: showToast, formatTime: value => dateTimeFormat.format(new Date(value)),
  etfView: () => state.view === "market" && state.market.theme === "etf",
  refreshReports: () => { if (state.view === "overview" || state.view === "market") render(); },
});

window.addEventListener("research-updated", () => {
  for (const card of app.querySelectorAll(".market-brief, .stock-card")) card.dispatchEvent(new Event("research-updated"));
});
window.addEventListener("holding-updated", event => {
  for (const card of app.querySelectorAll(".stock-card")) {
    if (event.detail?.symbol === card.dataset.symbol) card.dispatchEvent(new Event("research-updated"));
  }
});

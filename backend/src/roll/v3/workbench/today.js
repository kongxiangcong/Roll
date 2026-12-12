import { el } from "./market-view.js";
import { aligned, comparisonRows, gap, percent } from "./comparisons.js";

export function marketStrip(overview) {
  const b = overview.market_env?.benchmark || {}, acct = overview.account_summary;
  const entries = [
    [b.name,b.close ?? "未取得",percent(b.change_pct)],
    ["20 日 / 60 日",percent(b.return_20d),percent(b.return_60d)],
    ["20 日波动率",percent(b.volatility_20d),"60 日回撤 " + percent(b.max_drawdown_60d)],
    ["我的票",overview.watchlist ? overview.watchlist.length + " 只" : "未取得","自选与持仓"],
    ["本次可分配额度",acct.cash_available_to_allocate == null ? "未取得" : "¥" + acct.cash_available_to_allocate,
      acct.initialized ? "当前账本" : "请录入账户基线"],
    ["持仓风险",overview.risk_exits ? overview.risk_exits.length + " 项" : "未取得","待执行退出"]
  ];
  return el("div", {class:"market-strip"}, entries.map(([name,value,sub]) => el("div", {}, el("small", {}, name),
    el("strong", {class:"num"}, value), el("small", {}, sub))));
}

export function temperature(overview) {
  const market = overview.market_env?.benchmark || {};
  const rows = (overview.watchlist || []).filter(r => r.trade_date === overview.trade_date && r.change_pct != null);
  const average = rows.length ? rows.reduce((sum, row) => sum + row.change_pct, 0) / rows.length : null;
  return el("section", { class: "temperature" }, el("h2", {}, "今天冷还是热"),
    comparisonRows([{label: market.name, actual: market.change_pct}, {label: "我的票", actual: average}]),
    el("small", {}, "我的票按当日有行情的自选与持仓等权计算 · " + rows.length + " 只"));
}

const statusNames = {expired:"上次计划已到期", candidate:"候选待确认", unknown:"计划时效待核",
  closed:"本地计划已无剩余额度", none:"本期无有效计划"};
const formatTime = new Intl.DateTimeFormat("zh-CN", {timeZone:"Asia/Shanghai", dateStyle:"short", timeStyle:"short"});
const when = value => value ? formatTime.format(new Date(value)) : "未取得";

export function holdingSummary(overview, row) {
  const plan = row.latest_plan?.current ? row.latest_plan : null;
  const pending = overview.pending_orders?.filter(p => p.symbol === row.symbol) || [];
  const exit = overview.risk_exits?.find(p => p.symbol === row.symbol);
  if (!plan && !exit && !pending.length && !row.holding_shares && !row.latest_plan &&
      !overview.invalidated_holdings?.some(p=>p.symbol===row.symbol)) {
    return el("section",{class:"holding-summary journey-observe","aria-label":"本期判断","data-symbol":row.symbol},
      el("h2",{},row.name,row.name!==row.symbol && el("small",{},"　"+row.symbol)),
      row.close!=null && row.trade_date && el("small",{},row.trade_date+" 收盘 "+row.close+" 元"));
  }
  const status = plan ? "本期计划" : statusNames[row.plan_status] || statusNames.none;
  const change = row.trade_date && row.trade_date === overview.trade_date && row.change_pct != null
    ? "收盘 " + row.close + " 元，涨跌 " + percent(row.change_pct)
    : "当期行情未核实，可先研究公开材料";
  const impact = [exit && "待执行风险退出 " + exit.remaining_quantity + " 股",
    pending.length && "券商委托待结果 " + pending.length + " 笔",
    plan?.summary || status].filter(Boolean).join(" · ");
  const next = pending.length ? "先核对券商未决委托，避免重复操作"
    : exit ? "核对可卖股数，处理剩余退出目标"
    : row.next_step || "可以先提问，不需要手动同步数据";
  return el("section", {class:"holding-summary", "aria-label":"本期判断", "data-symbol":row.symbol},
    el("div", {class:"card-head"}, el("h2", {}, row.name + " · " + row.symbol),
      el("span", {class:"pill"}, status + (plan ? " · " + plan.session : ""))),
    el("small", {}, "目标日 " + (overview.target_session || "待核") + "　行情截至 " + (row.trade_date || "未取得") +
      (plan ? "　计划依据 " + when(plan.as_of) : "") + "　账户最近记录 " + when(overview.last_account_fact_at)),
    el("dl", {}, [["变化",change],["影响",impact],["下一步",next]].map(([term,text]) =>
      el("div", {}, el("dt", {}, term), el("dd", {}, text)))));
}

export function todayStocks(overview, actions, lookup, selectedSymbol, onSelect, question) {
  const rows = [...(overview.watchlist || [])].sort((a,b) => Number(b.holding_shares > 0) - Number(a.holding_shares > 0));
  const master = el("section", { class: "card stack", "aria-label":"我的票" }, el("h2", {}, "我的票"), lookup);
  const detail = el("section", { class: "card stack" });
  const grid = el("div", { class: "today-stocks" }, master, detail);
  if (!rows.length) {
    detail.append(el("h2", {}, "从一家感兴趣的公司开始"), el("p", {}, "输入名称或代码即可研究，暂时不需要建立账户。"));
    return grid;
  }
  const buttons = rows.map(row => el("button", { class: "home-row", type: "button", onclick: () => select(row) },
    el("strong", {}, row.name,row.holding_shares > 0 && el("small",{class:"journey-shares"}," "+row.holding_shares+" 股")),
    el("small", row.in_watchlist ? {"data-journey-symbol":row.symbol} : {}, row.in_watchlist ? "观察" : "持仓"),
    el("span", {class:"num"}, row.change_pct==null ? "—" : percent(row.change_pct))));
  master.append(...buttons, el("a", { href: "#market/watchlist" }, "管理自选与持仓 →"));
  function select(row) {
    onSelect(row.symbol);
    rows.forEach((r,i) => buttons[i].setAttribute("aria-pressed", String(r === row)));
    const metrics = row.metrics, bench = overview.market_env?.benchmark || {};
    const windows = [1,5,20,60].map(days => ({label: days + " 日", ...aligned(metrics.closes, bench.closes, days)}));
    const absent = windows.filter(w => w.actual == null).map(w => w.label);
    detail.replaceChildren(holdingSummary(overview, row), question(row), actions(row),
      el("details", {class:"research-extra"}, el("summary", {}, "行情对照与风险"),
      el("div", { class: "stock-metrics" },
        el("section", {}, el("h3", {}, "区间收益对比"), comparisonRows(windows),
          absent.length ? gap(absent.join("、") + "同窗收益", "阻断对应区间的对比", "同步标的与沪深 300 日线。") : null),
        el("section", {}, el("h3", {}, "相对强弱 · 20 日"), comparisonRows([
          {label:"对沪深 300", actual:windows[2].excess,relative:true}, {label:"对行业", actual:metrics.rel_industry_20d,relative:true}]),
          metrics.rel_industry_20d == null ? gap("行业对照", "仅影响行业超额", row.industry?.gap || "补入行业归属与同期收盘价。") : null,
          el("h3", {}, "波动与风险"), comparisonRows([{label:"20 日波动",actual:metrics.volatility_20d},
          {label:"60 日回撤",actual:metrics.max_drawdown_60d}], true)))));
  }
  select(rows.find(row => row.symbol === selectedSymbol) || rows[0]);
  return grid;
}

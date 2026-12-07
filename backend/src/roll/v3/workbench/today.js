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

export function todayStocks(overview, actions, lookup, selectedSymbol, onSelect) {
  const rows = overview.watchlist || [];
  const master = el("section", { class: "card stack", "aria-label":"我的票" }, el("h2", {}, "我的票"), lookup);
  const detail = el("section", { class: "card stack" });
  const grid = el("div", { class: "today-stocks" }, master, detail);
  if (!rows.length) {
    detail.append(gap("自选与持仓", "暂时没有可比较的标的", "在市场页添加自选或录入持仓。"));
    return grid;
  }
  const buttons = rows.map(row => el("button", { class: "home-row", type: "button", onclick: () => select(row) },
    el("strong", {}, row.name), el("small", {}, row.symbol), el("span", {class:"num"}, percent(row.change_pct))));
  master.append(...buttons, el("a", { href: "#market/watchlist" }, "管理自选与持仓 →"));
  function select(row) {
    onSelect(row.symbol);
    rows.forEach((r,i) => buttons[i].setAttribute("aria-pressed", String(r === row)));
    const metrics = row.metrics, bench = overview.market_env?.benchmark || {};
    const windows = [1,5,20,60].map(days => ({label: days + " 日", ...aligned(metrics.closes, bench.closes, days)}));
    const relative = windows[2];
    const absent = windows.filter(w => w.actual == null).map(w => w.label);
    detail.replaceChildren(el("div", {class:"card-head"}, el("h2", {}, row.name + " · " + row.symbol), el("strong", {class:"num"}, row.close ?? "未取得")),
      el("div", {class:"decision-verdict"},
        el("strong", {}, "今日判断 · "), row.latest_plan?.summary || (row.trade_date === overview.trade_date
          ? "收盘涨跌 " + percent(row.change_pct) : "当日行情未取得"),
        relative.excess != null ? "。截至 " + relative.end + "，20 日相对沪深 300 " +
          (relative.excess >= 0 ? "领先 " : "落后 ") + (Math.abs(relative.excess)*100).toFixed(2) + " 个百分点。" : ""),
      el("div", { class: "stock-metrics" },
        el("section", {}, el("h3", {}, "区间收益对比"), comparisonRows(windows),
          absent.length ? gap(absent.join("、") + "同窗收益", "阻断对应区间的对比", "同步标的与沪深 300 日线。") : null),
        el("section", {}, el("h3", {}, "相对强弱 · 20 日"), comparisonRows([
          {label:"对沪深 300", actual:windows[2].excess,relative:true}, {label:"对行业", actual:metrics.rel_industry_20d,relative:true}]),
          metrics.rel_industry_20d == null ? gap("行业对照", "仅影响行业超额", row.industry?.gap || "补入行业归属与同期收盘价。") : null,
          el("h3", {}, "波动与风险"), comparisonRows([{label:"20 日波动",actual:metrics.volatility_20d},
            {label:"60 日回撤",actual:metrics.max_drawdown_60d}], true))),
      el("h3", {}, "策略与预案"), el("p", {}, row.latest_plan?.summary || "暂无交易计划"), actions(row));
  }
  select(rows.find(row => row.symbol === selectedSymbol) || rows[0]);
  return grid;
}

import { aligned, comparisonRows, gap, percent } from "./comparisons.js";
import { el, marketMasterDetail, marketTable } from "./market-view.js";
import {beginResearch} from "./journey.js";

const num = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });
const number = value => value == null ? "—" : num.format(Number(value));
const signed = (value, unit = "") => value == null ? "—" :
  `${Number(value) > 0 ? "+" : ""}${Number(value).toFixed(2)}${unit}`;
const color = value => value == null || Number(value) === 0 ? "muted" : Number(value) > 0 ? "up" : "down";
const cell = (value, cls = "") => el("td", { class: `num ${cls}` }, value);
const columns = (labels) => labels.map((label, index) => ({ label, numeric: index > 0 }));

function turnover(bar, field) {
  const value = bar?.[field];
  if (value == null) return "—";
  const unit = bar.unit?.[field];
  const volume = field === "volume";
  const label = volume ? "亿股" : "亿元";
  if (unit === (volume ? "share" : "CNY")) return number(Number(value) / 1e8) + " " + label;
  const trend = "https://www.swsresearch.com/institute-sw/api/index_publish/trend/";
  if (bar.source === "shenwan" && bar.source_ref?.split("?")[0] === trend
      && unit === (volume ? "Shenwan bargainamount" : "Shenwan bargainsum")) {
    return number(value) + " " + label;
  }
  return number(value) + "（" + (unit || "单位待核") + "，原值）";
}

function missingInputs(point) {
  const missing = [];
  for (const [label, bar] of [["行业", point.industry], ["沪深 300", point.benchmark]]) {
    if (bar?.close == null) missing.push(label + "收盘");
    else if (bar.change_pct == null) missing.push(label + "可比前收");
  }
  if (point.industry?.close != null) {
    for (const [field, label] of [["open", "开盘"], ["high", "最高"], ["low", "最低"],
                                  ["volume", "成交量"], ["amount", "成交额"]]) {
      if (point.industry[field] == null) missing.push("行业" + label);
    }
  }
  return missing;
}

function external(label, href) {
  return href && /^https?:\/\//i.test(href) ? el("a", { href, target: "_blank", rel: "noopener noreferrer" }, label) : null;
}

function trendChart(points, name, benchmark) {
  const lines = [
    { name, color: "#2563eb", samples: points.map(point => point.industry?.change_pct) },
    { name: benchmark, color: "#64748b", samples: points.map(point => point.benchmark?.change_pct) },
  ];
  return percentChart(lines, points.length, `${name}与${benchmark}同期涨跌`, "暂无可计算的日涨跌幅");
}

export function percentChart(lines, count, title, emptyText) {
  const values = lines.flatMap(line => line.samples).filter(value => value != null);
  if (!values.length) return el("div", { class: "empty-state" }, emptyText);

  const canvas = el("canvas", { width: 840, height: 218, role: "img", "aria-label": title });
  const ctx = canvas.getContext("2d");
  const scale = Math.max(0.01, ...values.map(value => Math.abs(Number(value))));
  const x = index => count > 1 ? 14 + 812 * index / (count - 1) : 420;
  const y = value => 109 - 92 * Number(value) / scale;
  for (const value of [scale, 0, -scale]) {
    ctx.strokeStyle = value === 0 ? "#cbd5e1" : "#e4e8ef";
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(0, y(value));
    ctx.lineTo(840, y(value));
    ctx.stroke();
  }
  for (const line of lines) {
    ctx.strokeStyle = ctx.fillStyle = line.color;
    ctx.lineWidth = 3;
    ctx.beginPath();
    line.samples.forEach((value, index) => {
      if (value == null) return;
      const draw = line.samples[index - 1] == null ? "moveTo" : "lineTo";
      ctx[draw](x(index), y(value));
    });
    ctx.stroke();
    line.samples.forEach((value, index) => {
      if (value == null) return;
      ctx.beginPath();
      ctx.arc(x(index), y(value), 4, 0, 2 * Math.PI);
      ctx.fill();
    });
  }
  return el("figure", { class: "market-industry-chart" },
    el("div", { class: "market-industry-chart-body" },
      el("div", { class: "market-industry-axis muted", "aria-hidden": "true" },
        el("span", {}, signed(scale, "%")), el("span", {}, "0%"), el("span", {}, signed(-scale, "%"))),
      canvas,
    ),
    el("figcaption", { class: "market-metadata card-sub" }, lines.map(line =>
      el("span", { class: "market-industry-legend" }, el("i", { style: `background:${line.color}` }), line.name))),
  );
}

function detailFor(row, report, points) {
  const { benchmark } = report;
  const bar = row.bar;
  const identity = row.identity;
  const gaps = points.map(point => [point.trade_date, missingInputs(point)]).filter(([, missing]) => missing.length);
  const previous = bar?.previous_trade_date ? `（${bar.previous_trade_date}）` : "";
  return [
    el("div", { class: "focus-header" }, el("div", { class: "focus-id" },
      el("h2", {}, row.name), el("span", { class: "muted num" }, row.symbol)),
      el("span", { class: "pill" }, "一级行业")),
    el("section", { class: "strip" },
      el("h3", { class: "strip-label" }, `${report.trade_date} 日线明细`),
      el("div", { class: "market-metadata num" },
        el("span", {}, `开盘 ${number(bar?.open)}`), el("span", {}, `最高 ${number(bar?.high)}`),
        el("span", {}, `最低 ${number(bar?.low)}`), el("span", {}, `收盘 ${number(bar?.close)}`),
        el("span", {}, `可比前收 ${number(bar?.previous_close)}${previous}`)),
      marketTable({label:"一级行业量价", columns:columns(["行业","成交量","成交额"]),
        rows:[el("tr", {}, el("th", {}, row.name), cell(turnover(bar,"volume")), cell(turnover(bar,"amount")))]}),
      bar && (bar.unit.volume || bar.unit.amount) ? el("p", { class: "card-sub" },
        `成交量口径 ${bar.unit.volume || "—"} · 成交额口径 ${bar.unit.amount || "—"}`) : null,
    ),
    el("section", { class: "strip" },
      el("h3", { class: "strip-label" }, "同期日涨跌幅"),
      el("p", { class: "card-sub" }, `窗口内可比 ${points.filter(p => p.relative_percentage_points != null).length} / ${points.length} 日`),
      gaps.length ? el("details", {},
        el("summary", {}, `查看 ${gaps.length} 个交易日的缺项`),
        ...gaps.map(([day, fields]) => el("p", {}, day + " 缺少" + fields.join("、"))),
        el("code", {}, `roll research sync-industry --level-one --start ${points[0].trade_date} --end ${report.trade_date}`),
      ) : null,
      trendChart(points, row.name, benchmark.name),
      marketTable({ label: "同期日线明细", columns: columns(["交易日", "行业收盘", "行业涨跌", "基准收盘", "基准涨跌", "相对百分点"]),
        rows: [...points].reverse().map(point => el("tr", {},
          el("th", { scope: "row", class: "market-date-cell num" }, point.trade_date),
          cell(number(point.industry?.close)), cell(signed(point.industry?.change_pct, "%"), color(point.industry?.change_pct)),
          cell(number(point.benchmark?.close)), cell(signed(point.benchmark?.change_pct, "%"), color(point.benchmark?.change_pct)),
          cell(signed(point.relative_percentage_points), color(point.relative_percentage_points)),
        )),
      }),
    ),
    el("section", { class: "strip market-industry-sources" },
      el("h3", { class: "strip-label" }, "分类与行情来源"),
      el("p", { class: "card-sub" }, `${identity.classification} · ${identity.effective_start} 起 · ${identity.effective_end || "未登记结束日"}`),
      el("div", { class: "market-metadata" },
        external("分类版本原文", identity.classification_ref), external("一级行业名录", identity.source_ref),
        external("分类生效依据", identity.effective_start_ref), external("行业日线来源", bar?.source_ref),
        external("沪深 300 日线来源", benchmark.bar?.source_ref),
      ),
    ),
  ];
}

export async function renderIndustryView({ tradeDate, themeState, api, bookId }) {
  const report = await api("/api/market/industry", { params: { trade_date: tradeDate } });
  if (!report.groups.length) {
    return el("section", { class: "card" }, el("div", { class: "empty-state" }, `暂无行业行情（${report.trade_date || "暂无交易日"} 缺少可见的一级行业名录）。请先同步数据。`));
  }
  const { benchmark } = report;
  const master = el("section", { class: "card stack", "aria-label": "行业汇总" });
  const detail = el("section", { class: "card strip-group", tabindex: -1, "aria-label": "行业详情" });
  const classification = el("select", { "aria-label": "行业分类", onchange: () => {
    themeState.classification = classification.value;
    paint();
  } }, report.groups.map(group => el("option", { value: group.classification }, group.classification)));
  classification.value = report.groups.some(group => group.classification === themeState.classification)
    ? themeState.classification : report.groups[0].classification;
  const range = el("select", { "aria-label": "行业趋势范围", onchange: () => {
    themeState.range = Number(range.value);
    paint();
  } }, el("option", { value: "20" }, "近 20 个交易日"), el("option", { value: "5" }, "近 5 个交易日"));
  range.value = themeState.range || 20;

  const benchmarks = report.benchmarks || {};
  function selector(title, values, key, initial) {
    const select = el("select", { "aria-label": title, onchange: () => { themeState[key] = select.value; paint(); } },
      values.map(([value,label,disabled]) => el("option", {value,disabled}, label)));
    select.value = themeState[key] ?? initial;
    return el("label", {}, title, select);
  }
  const basis = selector("比较基准", Object.entries(benchmarks).map(([code, item]) => {
    const n = Object.keys(item.closes).length;
    return [code, item.name + (n < 2 ? (n ? " · 仅一天" : " · 未接入") : ""), n < 2];
  }), "basis", "000300.SH");
  const windowControl = selector("区间", [1,5,20].map(n => [n,n + " 日"]), "window", 5);
  const sorting = selector("排序", [["excess","超额"],["actual","绝对涨跌"],["volume","量能变化"]], "sort", "excess");
  function amount(bar) {
    if (bar?.amount == null) return null;
    if (bar.unit?.amount === "CNY") return Number(bar.amount) / 1e8;
    return bar.unit?.amount === "Shenwan bargainsum" ? Number(bar.amount) : null;
  }
  function volumeChange(trend, days) {
    const amounts = trend.slice(-days-1).map(p => amount(p.industry));
    const prior = amounts.slice(0,-1);
    if (prior.length !== days || prior.some(n => n == null) || amounts.at(-1) == null) return null;
    const mean = prior.reduce((sum,n) => sum+n,0) / days;
    return mean > 0 ? amounts.at(-1) / mean - 1 : null;
  }
  function paint() {
    const group = report.groups.find(candidate => candidate.classification === classification.value);
    const { priced, comparable } = group.coverage;
    const base = benchmarks[themeState.basis || "000300.SH"];
    const days = Number(themeState.window || 5);
    const sort = themeState.sort || "excess";
    const rows = group.rows.map(row => {
      const prices = Object.fromEntries(row.trend.filter(p => p.industry?.close > 0).map(p => [p.trade_date, Number(p.industry.close)]));
      const comparison = aligned(prices, base?.closes, days);
      return {row, ...comparison, volume:volumeChange(row.trend, days)};
    }).sort((a,b) => (b[sort] ?? -Infinity) - (a[sort] ?? -Infinity));
    const selected = group.rows.find(row => row.symbol === themeState.selectedSymbol) || rows[0].row;
    const selectedGaps = missingInputs({industry:selected.bar, benchmark:benchmark.bar});
    const lag = rows.find(item => item.end && item.end < report.trade_date);
    master.replaceChildren(el("div", {class:"card-head"}, el("h2", {}, "行业表现"), classification),
      el("div", {class:"actions"}, basis, windowControl, sorting),
      el("small", {}, "当日行情 " + priced + " · 可比 " + comparable + (lag ? " · 比较按共同日期对齐，部分行业截至 " + lag.end : "")),
      el("small", {}, "实心为行业超额，空心为基准收益 · 量能为当日相对前期均额变化"),
      comparisonRows(rows.map(item => ({
        label: el("button", {type:"button", class:"market-row-label", "aria-pressed":String(item.row === selected),
          onclick: () => { themeState.selectedSymbol = item.row.symbol; paint(); }}, item.row.name),
        actual:item.excess, base:item.base, relative:true,
        note: (item.end || "未取得") + " · 行业 " + percent(item.actual) + " · 量能 " + percent(item.volume)
      }))),
      ...rows.some(item => item[sort] == null) ? [gap("部分行业区间读数", "仅阻断相应行业该项排序", "同步同窗收盘与同口径成交额。")] : []);
    const trend = new Map(selected.trend.map(point => [point.trade_date, point]));
    const points = report.trend_dates.slice(-Number(range.value))
      .filter(day => day >= selected.identity.effective_start)
      .map(day => trend.get(day) || { trade_date: day });
    const [heading, ...sections] = detailFor(selected, report, points);
    detail.replaceChildren(el("div", { class: "market-list-controls market-industry-detail-head" }, heading, range),
      selectedGaps.length ? el("p", { class: "card-sub" }, `${report.trade_date} 缺少${selectedGaps.join("、")}`) : "",
      comparisonRows([1,5,20].map(n => {
        const prices = Object.fromEntries(selected.trend.map(point => [point.trade_date, point.industry?.close]));
        const r = aligned(prices, base?.closes, n);
        return {label:n + " 日", ...r, note:r ? base.name + " · " + r.end : "未取得 · 同窗报价不足"};
      })),
      el("section", {class:"strip"}, el("h3", {}, "成交额量能 · 本行业纵向比较"),
        comparisonRows([5,20].map(n => ({label:"较 " + n + " 日均",actual:volumeChange(selected.trend,n)}))),
        el("small", {}, "各行业成交额口径不同，量能只与本行业历史均额比较。")),
      ...sections,
      el("div", { class: "stack" }, el("strong", {}, "行业内标的"),
        ...(selected.members || []).map(symbol => el("div", { class: "actions" },
          el("a", { href: "#lab/" + encodeURIComponent(symbol)+"/question" }, symbol + " · 个股研究"),
          el("button", { class: "btn btn-sm", onclick: async e => {
            try {
              await api("/api/watchlist", { method: "POST", body: { symbol } });
              if (e.target.isConnected) beginResearch(bookId,symbol);
            } catch (err) { e.target.textContent = err.message; }
          } }, "加入观察池并了解这只股票"))),
        !selected.members?.length ? el("span", { class: "muted" }, "本地缺少当日行业成分依据") : null));
  }
  paint();
  return marketMasterDetail(master, detail);
}

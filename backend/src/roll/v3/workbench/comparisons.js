import { el } from "./market-view.js";

export function aligned(series, benchmark, days) {
  const common = Object.keys(series || {}).filter(day => series[day] > 0 && benchmark?.[day] > 0).sort();
  if (common.length <= days) return null;
  const end = common.at(-1), start = common.at(-1 - days);
  const actual = series[end] / series[start] - 1;
  const base = benchmark[end] / benchmark[start] - 1;
  return { actual, base, excess: actual - base, start, end };
}

export const percent = value => value == null ? "未取得" : (100 * value).toFixed(2) + "%";

export function comparisonRows(rows, absolute = false) {
  const peak = Math.max(0, ...rows.flatMap(r => [r.actual, r.base]).filter(Number.isFinite).map(Math.abs));
  const order = peak ? 10 ** Math.floor(Math.log10(peak)) : 1;
  const limit = ([1, 1.5, 2, 3, 4, 5, 8, 10].find(m => m * order >= peak) || 10) * order;
  function marker(value, style) {
    if (!Number.isFinite(value)) return null;
    const position = absolute ? 100 * value / limit : 50 + 50 * value / limit;
    return el("i", { class: "mark " + style, style: "left:" + position + "%" });
  }
  return el("div", { class: "comparison-rows" }, rows.map(row => el("div", { class: "compare-row" },
    el("span", {}, row.label), el("span", { class: "compare-track" + (absolute ? " absolute" : "") },
      marker(row.base, "baseline"), marker(row.actual, "actual")),
    el("span", { class: "num" }, percent(row.actual)),
    row.note || row.base != null ? el("small", {}, [row.base != null ? "基准 " + percent(row.base) : "", row.note].filter(Boolean).join(" · ")) : null)));
}

export function gap(message, effect, remedy) {
  return el("details", { class: "data-gap" }, el("summary", {}, "未取得 · " + message),
    el("p", {}, effect), el("p", {}, remedy));
}

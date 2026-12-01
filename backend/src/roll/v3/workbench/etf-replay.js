import { el } from "./market-view.js";

const LIVE_MODE = "LIVE_RUN";
const RECONSTRUCTED_MODE = "RECONSTRUCTED_RESEARCH";
const shanghaiTime = new Intl.DateTimeFormat("sv-SE", {
  timeZone: "Asia/Shanghai", dateStyle: "short", timeStyle: "medium", hour12: false,
});
const displayTime = value => shanghaiTime.format(new Date(value));

function reportPath(id) {
  return `/api/market/etf/reports/${encodeURIComponent(id)}`;
}

export function etfReplayQuery(themeState) {
  return { as_of: themeState.asOf, use_mode: themeState.useMode };
}

export function readFrozenEtfReport(api, reportId, tradeDate) {
  return api(reportPath(reportId), { params: { trade_date: tradeDate } });
}

export function renderEtfReplay({ api, themeState, refresh, selectTradeDate }, report, error) {
  const shownAsOf = report?.report_id ? report.as_of : themeState.asOf;
  const clock = el("input", {
    id: "etf-cutoff", type: "datetime-local", step: "1",
    value: shownAsOf ? displayTime(shownAsOf).replace(" ", "T") : "",
  });
  const mode = el("select", { id: "etf-use-mode" },
    el("option", { value: LIVE_MODE }, "按 Roll 实际取得回放"),
    el("option", { value: RECONSTRUCTED_MODE }, "按披露时点重建"),
  );
  mode.value = report?.use_mode || themeState.useMode || LIVE_MODE;
  const reports = el("select", { "aria-label": "已保存报表" },
    el("option", { value: "" }, "选择报表"));
  const status = el("div", { role: "status", class: "card-sub" }, error);
  const node = el("details", { class: "card etf-replay", open: Boolean(error || themeState.reportId) }, el("summary", {}, "保存与回看"));

  function applyCutoff(event) {
    event.preventDefault();
    themeState.asOf = clock.value ? `${clock.value}+08:00` : undefined;
    themeState.useMode = mode.value;
    themeState.reportId = undefined;
    refresh();
  }

  function resetCutoff() {
    themeState.asOf = undefined;
    themeState.useMode = undefined;
    themeState.reportId = undefined;
    refresh();
  }

  async function openReport(action, button) {
    button.disabled = true;
    status.textContent = "";
    try {
      const opened = await action();
      if (!node.isConnected) return;
      themeState.reportId = opened.report_id;
      selectTradeDate(opened.trade_date, { preserveEtfReport: true });
    } catch (err) {
      status.textContent = err.message;
    } finally {
      button.disabled = false;
    }
  }

  const apply = el("button", { type: "submit", class: "btn btn-sm" }, "查看时点");
  node.addEventListener("toggle", async () => {
    if (!node.open) return;
    try {
      const saved = await api("/api/market/etf/reports");
      reports.replaceChildren(el("option", { value: "" }, "选择报表"),
        ...saved.map(item => el("option", { value: item.report_id }, [
          item.trade_date, item.basket_version, item.as_of && displayTime(item.as_of),
        ].filter(Boolean).join(" · "))));
      reports.value = themeState.reportId || "";
    } catch (err) { status.textContent = err.message; }
  });
  reports.addEventListener("change", () => {
    if (reports.value) openReport(() => readFrozenEtfReport(api, reports.value), reports);
  });
  const freeze = el("button", {
    type: "button", class: "btn btn-sm",
    onclick: () => openReport(() => api("/api/market/etf/reports", {
      method: "POST",
      body: {
        trade_date: report.trade_date, basket_version: report.basket.version,
        as_of: report.as_of, use_mode: report.use_mode,
        max_seq: report.snapshot.max_seq, captured_at: report.snapshot.as_of,
        disclosure_cutoff: report.disclosures?.cutoff,
      },
    }), freeze),
  }, "保存当前报表");
  node.append(
    el("form", { class: "etf-replay-form", onsubmit: applyCutoff },
      el("label", { for: "etf-cutoff" }, "ETF 截止时刻（上海时间）"), clock,
      el("label", { for: "etf-use-mode" }, "时间口径"), mode, apply,
      themeState.asOf || themeState.useMode === RECONSTRUCTED_MODE || themeState.reportId
        ? el("button", { type: "button", class: "btn btn-sm", onclick: resetCutoff }, "恢复当前时点") : null,
    ),
    el("div", { class: "etf-replay-form" }, reports, report && !report.report_id ? freeze : null),
    report ? el("p", { class: "card-sub" }, [
      report.report_id ? "已保存" : null,
      report.use_mode === RECONSTRUCTED_MODE ? "披露时点重建" : "按实际取得",
      `截止 ${displayTime(report.as_of)}`,
      report.availability_assumption,
    ].filter(Boolean).join(" · ")) : null,
    status,
  );
  return node;
}

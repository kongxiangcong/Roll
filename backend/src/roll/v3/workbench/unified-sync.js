import { el } from "./market-view.js";
import { selectedEtfSync } from "./etf-view.js";

export function mountSync({ api, notify, refreshReports, formatTime, etfView }) {
  const button = document.querySelector("#sync-btn");
  const status = document.querySelector("#sync-status");
  const refreshHistory = syncHistory(api, formatTime);
  let reminders = "";
  let generation = 0;

  function paint(label, busy = false) {
    button.disabled = busy;
    button.textContent = busy ? "同步中…" : "同步数据";
    status.textContent = [label, reminders].filter(Boolean).join(" · ");
  }

  function refresh() {
    window.dispatchEvent(new Event("research-updated"));
    refreshReports();
  }

  const endpoints = { market_sync: "/api/market/sync/status", etf_sync: "/api/market/etf/sync/status" };

  async function nativeStatus(version, jobs, previouslyRunning) {
    try {
      const states = await Promise.all(jobs.map(job => api(endpoints[job])));
      if (version !== generation) return;
      const pending = jobs.filter((_, index) => states[index].status === "running");
      if (previouslyRunning.some(job => !pending.includes(job))) refresh();
      const errors = states.filter(result => result.error).map(result => result.error);
      status.title = [...states.filter(result => result.last_synced_at).map(result => formatTime(result.last_synced_at)),
        ...errors].join(" · ");
      if (pending.length) {
        paint("行情后台刷新中", true);
        setTimeout(() => nativeStatus(version, jobs, pending), 800);
      } else if (states.some(result => result.status === "error")) {
        paint("行情同步失败");
        if (previouslyRunning.length) notify(errors.join(" · ") || "行情同步失败", true);
      } else if (states.some(result => ["done", "partial"].includes(result.status))) {
        paint(errors.length ? "行情部分同步" : "已同步");
      } else paint("尚未同步");
    } catch (error) {
      if (version === generation) paint("行情状态不可用");
    }
  }

  async function publicStatus(version, id) {
    if (version !== generation) return;
    try {
      const receipt = await api("/api/research/results", { params: { request_id: id } });
      if (receipt.acquisition.status === "running") {
        paint("公开数据后台刷新中", true);
        setTimeout(() => publicStatus(version, id), 800);
        return;
      }
      updateReminders(receipt);
      paint(receipt.acquisition.status === "done" ? "已同步" : "公开数据同步失败");
      refresh();
      refreshHistory();
    } catch {
      paint("公开数据状态不可用");
    }
  }

  function updateReminders(receipt) {
    reminders = Object.entries(receipt.stock_status)
      .filter(([, item]) => item.new_disclosure || item.stale_by_upstream)
      .map(([symbol, item]) => [symbol, item.new_disclosure && "新披露", item.stale_by_upstream && "上游依据变化"]
        .filter(Boolean).join(" ")).join(" · ");
  }

  button.addEventListener("click", async () => {
    const version = ++generation;
    paint("正在更新报表", true);
    try {
      const etf = etfView() && selectedEtfSync();
      const receipt = await api("/api/research/sync", { method: "POST", body: etf ? { etf } : {} });
      updateReminders(receipt);
      paint("报表已更新");
      refreshHistory();
      status.title = formatTime(receipt.as_of);
      refresh();
      if (receipt.acquisition) publicStatus(version, receipt.request_id);
      const jobs = Object.keys(endpoints).filter(job => receipt[job]);
      if (jobs.length) nativeStatus(version, jobs, jobs);
    } catch (error) {
      paint("同步失败");
      notify(error.message, true);
    }
  });

  nativeStatus(generation, Object.keys(endpoints), []);
}

function syncHistory(api, formatTime) {
  const details = document.querySelector("#sync-history");
  const selector = details.querySelector("select");
  const log = details.querySelector("[role=status]");
  const horizons = { market_long: "长期", market_mid: "中期", market_short: "短期" };
  const reasons = { awaiting_acquisition: "等待公开采集", baseline: "首次研究", reused: "沿用原结论", revised_rerun: "原数据修订",
    partial_rerun: "输入已更新", insufficient_evidence: "核心依据不足", method_upgrade_rerun: "方法更新",
    single_flight: "已有相同研究在执行", fetch_failed: "获取失败", retry_frozen: "重试冻结输入" };

  async function load() {
    const id = selector.value;
    log.textContent = id ? "读取中…" : "暂无同步记录";
    if (!id) return;
    try {
      const receipt = await api("/api/research/results", { params: { request_id: id } });
      if (selector.value !== id) return;
      const checks = [...Object.values(receipt.layers), ...(receipt.subsequent_checks || [])];
      log.replaceChildren(...checks.map(item => el("p", {},
        el("strong", {}, horizons[item.scenario_id] + " · "), formatTime(item.request.as_of) + " · ", reasons[item.decision_reason] || item.decision_reason,
        " · 依据 " + (item.basis_date || "缺失"), ...(item.changed_points || []).map(point => el("small", {}, point)))));
    } catch (err) { if (selector.value === id) log.textContent = err.message; }
  }

  async function refresh() {
    if (!details.open) return;
    try {
      const records = await api("/api/research/sync");
      selector.replaceChildren(...records.map(r => el("option", { value: r.request_id },
        formatTime(r.as_of) + " · " + r.request_id)));
      await load();
    } catch (err) { log.textContent = err.message; }
  }
  details.addEventListener("toggle", refresh);
  selector.addEventListener("change", load);
  return refresh;
}

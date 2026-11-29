import { el } from "./market-view.js";
import { sourceDraft } from "./research-source-draft.js";
import { stockResult } from "./stock-card.js";

const states = { pending: "等待执行", running: "运行中", cancelling: "取消中", cancelled: "已取消",
  failed: "执行失败", interrupted: "已中断", timed_out: "执行超时", delivered: "已交付",
  insufficient_evidence: "证据不足" };
const active = new Set(["pending", "running", "cancelling"]);

export function announcementReceipts(api, symbol, book, registrationId, button, notify) {
  const root = el("div", { class: "stack" });
  const path = "/api/announcements/" + encodeURIComponent(symbol);
  const params = { book_id: book, registration_id: registrationId };
  const panels = new Map();
  let generation = 0;
  let timer;

  function row(item) {
    const { status, result_id: resultId, attempts } = item;
    const last = attempts.at(-1);
    async function update(action) {
      await api("/api/research/attempts/" + last.attempt_id + "/" + action, { method: "POST" });
      await refresh();
    }
    const detail = el("div", { class: "stack" });
    async function open() {
      const result = await api("/api/research/results", { params: { result_id: resultId } });
      const read = el("div", {});
      const mark = button("确认已读本次结果", async () => {
        await api(path + "/" + item.followup_id + "/read", { method: "POST",
          params: { book_id: book, result_id: resultId } });
        read.textContent = "已读本次结果";
      });
      read.append(item.read_at ? "已读本次结果" : mark);
      detail.replaceChildren(el("strong", {}, "研究结果 " + resultId), stockResult(result), read,
        ...(status === "delivered" ? [sourceDraft(api, symbol, () => resultId, book).root] : []));
    }
    return el("section", { class: "stack", "aria-label": item.question },
      el("strong", {}, item.question), el("span", {}, states[status]),
      item.plan_id ? el("small", {}, "登记时计划 " + item.plan_id) : null,
      ...attempts.map(a => el("small", {}, a.attempt_id + " · " + states[a.status] + (a.error ? " · " + a.error : ""))),
      item.error ? el("p", {}, item.error) : null,
      last && ["pending", "running"].includes(status) ? button("取消本次研究", () => update("cancel")) : null,
      !last && ["failed", "interrupted"].includes(status) ? button("重试公告交接", async () => {
        await api(path + "/" + item.followup_id + "/retry", { method: "POST", params: { book_id: book } });
        await refresh();
      }) : null,
      last && ["cancelled", "timed_out", "interrupted", "failed"].includes(status) ? button("重试本次研究", () => update("retry")) : null,
      resultId ? button("打开本次研究结果", open) : null, detail);
  }

  async function refresh() {
    const current = ++generation;
    clearTimeout(timer);
    const items = await api(path, { params });
    if (current !== generation) return;
    for (const item of items) {
      const previous = panels.get(item.followup_id);
      const signature = [item.status, item.attempts.length, item.result_id, item.error].join("|");
      if (previous?.signature === signature) continue;
      const panel = row(item);
      if (previous) previous.panel.replaceWith(panel);
      else root.append(panel);
      panels.set(item.followup_id, { panel, signature });
    }
    if (items.some(item => active.has(item.status))) {
      timer = setTimeout(() => { if (root.isConnected) refresh().catch(e => notify(e.message, true)); }, 750);
    }
  }
  return { root, path, refresh };
}

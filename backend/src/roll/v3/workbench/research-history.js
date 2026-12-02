import { el } from "./market-view.js";

const details = (title, value) => el("details", {}, el("summary", {}, title),
  el("pre", { class: "research-record" }, JSON.stringify(value, null, 2)));

// Selection belongs to the mounted column. Refreshes update its choices while preserving the opened record.
export function researchHistory(api, show, onSelect) {
  const select = el("select", { "aria-label": "历史版本", onchange: choose });
  const panel = el("section", { class: "research-replay" });
  const root = el("div", { class: "research-history" }, el("label", {}, "历史版本 ", select), panel);
  let version = 0;
  async function choose() {
    const generation = ++version;
    const id = select.value;
    panel.replaceChildren();
    onSelect(id);
    if (!id) return;
    panel.textContent = "读取历史版本…";
    try {
      const result = await api("/api/research/results", { params: { result_id: id } });
      if (generation !== version || !root.isConnected) return;
      panel.replaceChildren(el("p", {}, "历史版本 · " + result.delivered_at + " · " + result.purpose),
        show(result), details("冻结公开输入", result.public_input), details("预计算读数", result.precomputed_metrics),
        details("当版材料", result.public_input.materials), details("当时缺口", result.gaps),
        details("实际回包", result.raw_reply));
    } catch (err) { if (generation === version) panel.textContent = err.message; }
  }
  function update(history) {
    const id = select.value;
    select.replaceChildren(el("option", { value: "" }, "当前版本"), ...history.map(h =>
      el("option", { value: h.result_id }, (h.basis_date || "依据不足") + " · " + h.delivered_at + " · " + h.result_id)));
    select.value = id;
    root.hidden = !history.length;
  }
  return { root, update, get selected() { return select.value; } };
}

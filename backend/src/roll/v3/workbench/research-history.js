import { el } from "./market-view.js";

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
      panel.replaceChildren(el("p", {}, "研究所属期 · " + (result.basis_date || "未取得")), show(result),
        el("button", {class:"btn btn-sm", type:"button", onclick:() => {
          const url = URL.createObjectURL(new Blob([JSON.stringify(result,null,2)], {type:"application/json"}));
          el("a", {href:url, download:"research-" + (result.basis_date || "record") + ".json"}).click();
          setTimeout(() => URL.revokeObjectURL(url), 1000);
        }}, "导出当时的完整研究记录"),
        el("details", {}, el("summary", {}, "当时引用的材料"),
          (result.public_input.materials || []).map(m => el("p", {}, [m.source,m.title,m.locator].filter(Boolean).join(" · ")))));
    } catch (err) { if (generation === version) panel.textContent = err.message; }
  }
  function update(history) {
    const id = select.value;
    select.replaceChildren(el("option", { value: "" }, "当前版本"), ...history.map(h =>
      el("option", { value: h.result_id }, (h.basis_date || "依据不足") + " · " + (h.headline || "研究结论"))));
    select.value = id;
    root.hidden = !history.length;
  }
  return { root, update, get selected() { return select.value; } };
}

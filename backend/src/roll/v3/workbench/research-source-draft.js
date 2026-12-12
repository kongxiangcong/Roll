import { el } from "./market-view.js";
import { dossierFields } from "./dossier-fields.js";
import { termsEditor } from "./subjective-plan.js";
import { researchContext, fieldComparison, impactComparison } from "./proposal-review.js";

function field(name, input) {
  input.setAttribute("aria-label", name);
  return el("label", { class: "field" }, name, input);
}
const choice = (values, selected) => el("select", {}, values.map(value => el("option", {
  value, selected: value === selected }, value)));
const jsonField = value => el("textarea", { rows: 3 }, JSON.stringify(value, null, 2));
const button = (name, onclick) => el("button", { type: "button", class: "btn btn-sm", onclick }, name);

function localTime(value) {
  if (!value) return "";
  const date = new Date(value);
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}

function dossierEditor(base, changed) {
  const title = el("input", {placeholder:"可选，保存时使用此名称"});
  const gate = choice(["unknown", "pass", "fail"], base.fundamental_gate);
  const thesis = choice(["unknown", "watch", "intact", "broken"], base.thesis_status);
  const expiry = el("input", { type: "datetime-local", value: localTime(base.valid_until) });
  const strategies = jsonField(base.strategy_whitelist || []);
  const triggers = jsonField(base.invalidation_triggers || []);
  const basis = jsonField(base.constraint_basis || {});
  const evidence = jsonField(base.evidence || []);
  const body = el("textarea", { rows: 4 }, base.body || "");
  body.addEventListener("input", changed);
  const element = el("section", { class: "stack", "aria-label": "编辑研究档案" },
    el("h4", {}, "研究档案"), el("div", { class: "form-grid", oninput: changed }, field("草稿名称", title), field("基本面门禁", gate),
      field("投资逻辑状态", thesis), field("有效期截止", expiry)), dossierFields({ strategies, triggers, basis, evidence }, changed),
    field("档案正文", body));
  function read() {
    const items = JSON.parse(evidence.value);
    return { ...base, version:title.value.trim() || base.version, body: body.value, fundamental_gate: gate.value,
      thesis_status: thesis.value, valid_until: expiry.value ? new Date(expiry.value).toISOString() : null,
      strategy_whitelist: JSON.parse(strategies.value), invalidation_triggers: JSON.parse(triggers.value),
      constraint_basis: JSON.parse(basis.value), evidence: items, evidence_refs: items.map(e => e.id) };
  }
  return { element, read };
}

export function sourceDraft(api, symbol, sourceId, book = "real", onPublished) {
  const editor = el("section", { class: "stack" });
  const message = el("p", { role: "status" });
  const open = button("据此起草/更新交易档案约束", edit);
  const root = el("div", { class: "source-draft stack" }, open, editor, message);
  let generation = 0;
  let timer;
  function close() {
    generation++;
    clearTimeout(timer);
    open.hidden = false;
    open.disabled = false;
    editor.replaceChildren();
    message.textContent = "";
  }

  async function edit() {
    const id = sourceId();
    if (!id) return;
    const ticket = ++generation;
    const live = () => root.isConnected && generation === ticket && sourceId() === id;
    const path = "/api/research/" + encodeURIComponent(symbol) + "/proposals/" + encodeURIComponent(id);
    const call = (suffix = "", method = "GET", body, params = {}) =>
      api(path + suffix, { method, body, params: { book_id: book, ...params } });
    open.disabled = true;
    message.textContent = "";
    try {
      const view = await call();
      if (!live()) return;
      open.hidden = true;
      draw(view);
    } catch (err) { if (live()) message.textContent = err.message; }
    finally { if (live()) open.disabled = false; }

    function draw(view, display = view) {
      root.dataset.draftVersion = display.dossier.version;
      clearTimeout(timer);
      const fields = el("div", {}, fieldComparison(view.fields, apply));
      function apply(group, key, value) {
        const edits = values();
        if (value == null) delete edits[group][key];
        else edits[group][key] = value;
        draw(view, edits);
      }
      const trial = el("div", { role: "region", "aria-label": "持仓影响试算" });
      const approvals = el("div", { class: "actions" });
      let revision = 0;
      let compareGenerated = false;
      const edited = new Set(["dossier", "subjective"].filter(group => display[group] !== view[group]));
      function change(group) {
        compareGenerated = false;
        edited.add(group);
        revision++;
        updateApprovals();
        clearTimeout(timer);
        timer = setTimeout(refreshTrial, 250);
      }
      const dossier = dossierEditor(display.dossier, () => change("dossier"));
      const subject = termsEditor(display.subjective, view.inputs.strategy_versions || [], () => change("subjective"));
      const values = () => ({ dossier: dossier.read(), subjective: subject.read() });
      const visible = () => live() && trial.isConnected;
      async function refreshTrial() {
        const req = ++revision;
        try {
          const result = await call("/preview", "POST", values(), { as_of: view.inputs.as_of });
          if (!visible() || req !== revision) return;
          trial.replaceChildren(impactComparison(result));
          if (result.fields && !compareGenerated) fields.replaceChildren(fieldComparison(result.fields, apply));
        } catch (err) { if (visible() && req === revision) trial.textContent = err.message; }
      }
      async function mutate(fn, success, group) {
        try {
          const kept = group === "dossier" && edited.has("subjective") ? subject.read()
            : group === "subjective" && edited.has("dossier") ? dossier.read() : null;
          const result = await fn();
          if (!visible()) return;
          if (result) {
            const other = group === "dossier" ? "subjective" : "dossier";
            draw(result, kept ? { ...result, [other]: kept } : result);
          } else close();
          message.textContent = success;
        } catch (err) {
          if (!visible()) return;
          message.textContent = err.message;
          if (err.message.includes("基线")) {
            const newer = await call();
            if (visible()) draw(newer, values());
          }
        }
      }
      function save(group) {
        return mutate(() => call("/save", "POST", { group, baseline: view.baseline,
          value: group === "both" ? values() : values()[group] }), "草稿已保存", group);
      }
      function discard(group) {
        return mutate(() => call("", "DELETE", undefined, { group }), "已放弃单组草稿", group);
      }
      function updateApprovals() {
        approvals.replaceChildren();
        for (const [group, label, name] of [["dossier", "确认人", "确认发布"], ["subjective", "预案确认人", "确认预案生效"]]) {
          const receipt = view.receipts[group];
          if (receipt) approvals.append(el("p", {}, (group === "dossier" ? "档案已发布" : "预案已确认") + " · " + receipt.confirmed_by));
          if (receipt && group === "dossier") {
            approvals.append(el("a", { href: "#decision/" + encodeURIComponent(symbol) }, "前往交易页重核"));
          }
          if (!view.reviews[group] || edited.has(group)) continue;
          const reviewer = el("input", {});
          const accept = button(name, async () => {
            await mutate(async () => {
              const result = await call("/confirm", "POST", { group, review: view.reviews[group],
                baseline: view.baseline, confirmed_by: reviewer.value.trim() });
              if (group === "dossier") onPublished?.();
              return result;
            }, group === "dossier" ? "已发布新版本研究档案" : "已确认主观预案", group);
            if (live()) open.hidden = false;
          });
          approvals.append(field(label, reviewer), accept, button(group === "dossier" ? "放弃档案草稿" : "放弃预案草稿", () => discard(group)));
        }
      }
      const generated = button("比对重新生成的建议", async () => {
        try {
          compareGenerated = true;
          const changes = await call("/regenerate", "POST", values());
          if (!visible() || !compareGenerated) return;
          fields.replaceChildren(el("h4", {}, "人工编辑与重新生成的建议"), fieldComparison(changes, apply));
        } catch (err) { if (visible()) message.textContent = err.message; }
      });
      updateApprovals();
      const guided = Boolean(root.closest(".journey-paper"));
      const fold = (title, ...nodes) => guided
        ? el("details",{class:"journey-section"},el("summary",{},title),...nodes) : nodes;
      const expanded = [...editor.querySelectorAll(".journey-section[open]")].map(d=>d.firstChild.textContent);
      editor.replaceChildren(...[el("h3", {}, "交易档案与预案草稿"),
        el("p", {"data-source-result":id}, symbol + " · 依据所选研究"),
        guided && el("div",{class:"journey-brief"},
          el("strong",{},view.inputs.headline),
          el("p",{},"继续观察只需在上方采纳判断。准备交易时，再核对下列条件与持仓影响。"),
          el("p",{},view.inputs.subjective_associated
            ? "已带入关联预案的条款，请核对是否仍适用。"
            : "研究假设已带入档案。交易价格、数量与期限需另行确认，估值情景不会作为委托价。")),
        fold("查看研究依据与建议变动",researchContext(view),fields,generated),
        fold("核对投资逻辑和有效期",dossier.element),
        fold("设置交易条件和持仓上限",el("h4", {}, "主观预案"),subject.element),
        el("h4", {}, "持仓影响试算"), trial,
        el("div", { class: "actions" }, button("刷新试算", refreshTrial), button("保存草稿", () => save("both")),
          button("只保存档案草稿", () => save("dossier")), button("只保存预案草稿", () => save("subjective")),
          button("退出草稿", close), button("放弃本次提案", () =>
            mutate(async () => { await call("", "DELETE"); return null; }, "已放弃本次提案"))),
        approvals].flat().filter(Boolean));
      for (const section of editor.querySelectorAll(".journey-section")) {
        section.open=expanded.includes(section.firstChild.textContent);
      }
      refreshTrial();
    }
  }
  return { root, close };
}

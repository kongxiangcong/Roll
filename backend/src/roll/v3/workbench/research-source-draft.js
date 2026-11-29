import { el } from "./market-view.js";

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

function markdownBody(markdown) {
  return markdown?.replace(/^---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$)/, "") || "";
}

export function sourceDraft(api, symbol, sourceId) {
  const path = "/api/research/" + encodeURIComponent(symbol);
  const editor = el("section", { class: "stack" });
  const message = el("p", { role: "status" });
  const open = button("据此起草/更新交易档案约束", edit);
  const root = el("div", { class: "source-draft stack" }, open, editor, message);

  async function edit() {
    const id = sourceId();
    if (!id) return;
    open.disabled = true;
    message.textContent = "";
    try {
      const [result, saved, published] = await Promise.all([
        api("/api/research/results", { params: { result_id: id } }),
        api(path + "/drafts", { params: { source_result_id: id } }), api(path + "/dossiers")]);
      if (!root.isConnected || id !== sourceId()) return;
      open.hidden = true;
      form(result, saved, published);
    } catch (err) { message.textContent = err.message; }
    finally { open.disabled = false; }
  }

  function close() {
    open.hidden = false;
    editor.replaceChildren();
    message.textContent = "";
  }

  function form(result, saved, published) {
    const base = saved || published || {};
    const inherited = { ...base };
    for (const key of ["symbol", "version", "markdown", "task_id", "attempt_id", "imported_at", "review_status",
      "reviewer", "published_at", "effective_at"]) delete inherited[key];
    const sourceAsOf = result.public_input.snapshot.as_of;
    const asOf = base.as_of && new Date(base.as_of) > new Date(sourceAsOf) ? base.as_of : sourceAsOf;
    const version = el("input", { required: true, value: saved?.version || result.result_id });
    const gate = choice(["unknown", "pass", "fail"], base.fundamental_gate || "unknown");
    const thesis = choice(["unknown", "watch", "intact", "broken"], base.thesis_status || "unknown");
    const expiry = el("input", { required: true, type: "datetime-local", value: localTime(base.valid_until) });
    const strategies = jsonField(base.strategy_whitelist || []);
    const triggers = jsonField(base.invalidation_triggers || []);
    const basis = jsonField(base.constraint_basis || {});
    const available = new Map((base.evidence || []).map(item => [item.id, item]));
    for (const item of result.public_input.materials) {
      if (item.url || item.document_id) available.set(item.id, Object.fromEntries(
        ["id","source","title","locator","url","document_id","received_at","disclosed_at"].filter(key => item[key])
          .map(key => [key, item[key]])));
    }
    const evidence = jsonField([...available.values()]);
    const body = el("textarea", { rows: 4 }, markdownBody(base.markdown) || result.payload.headline);
    const publish = el("div", { class: "stack" });
    const submit = el("button", { type: "submit", class: "btn btn-primary btn-sm" }, "保存草稿");
    function review(draft) {
      const reviewer = el("input", { required: true });
      const confirm = el("button", { type: "submit", class: "btn btn-primary btn-sm" }, "确认发布");
      publish.replaceChildren(el("form", { class: "inline-add", onsubmit: async event => {
        event.preventDefault();
        confirm.disabled = true;
        try {
          await api(path + "/dossiers", { method: "POST", body: { version: draft.version, reviewer: reviewer.value.trim(), reviewed_markdown: draft.markdown } });
          close();
          message.textContent = "已发布新版本研究档案 · " + draft.version;
        } catch (err) { message.textContent = err.message; }
        finally { confirm.disabled = false; }
      } }, field("确认人", reviewer), confirm));
    }
    editor.replaceChildren(el("h3", {}, "交易档案约束草稿"),
      el("p", {}, symbol + " · 来源 " + result.result_id + " · " + result.payload.headline),
      el("form", { class: "form-grid", oninput: () => publish.replaceChildren(), onsubmit: async event => {
        event.preventDefault();
        submit.disabled = true;
        try {
          const items = JSON.parse(evidence.value);
          const metadata = { ...inherited, source_result_id: result.result_id, as_of: asOf,
            valid_until: new Date(expiry.value).toISOString(), fundamental_gate: gate.value, thesis_status: thesis.value,
            strategy_whitelist: JSON.parse(strategies.value), invalidation_triggers: JSON.parse(triggers.value),
            constraint_basis: JSON.parse(basis.value), evidence: items, evidence_refs: items.map(e => e.id) };
          const draft = await api(path + "/drafts", { method: "POST", body: { version: version.value.trim(),
            markdown: "---\n" + JSON.stringify(metadata) + "\n---\n" + body.value } });
          message.textContent = "草稿已保存 · " + draft.version;
          review(draft);
        } catch (err) { message.textContent = err.message; }
        finally { submit.disabled = false; }
      } }, field("版本", version), field("基本面门禁", gate), field("投资逻辑状态", thesis), field("有效期截止", expiry),
      field("策略白名单", strategies), field("证伪触发条件", triggers), field("约束依据", basis),
      field("引用证据", evidence), field("档案正文", body), el("div", { class: "actions" }, submit, button("退出草稿", close))),
      publish);
    if (saved) review(saved);
  }
  return { root, close };
}

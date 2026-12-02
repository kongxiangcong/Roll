import { el } from "./market-view.js";

export function researchAction(api, target, initialLabel, refresh, onError) {
  let label = initialLabel;
  const question = el("input", { type: "text", "aria-label": "可选追问", placeholder: "可选追问" });
  const button = el("button", { type: "submit", class: "btn btn-primary btn-sm" }, label);
  function updateLabel(canonicalLabel = label) {
    label = canonicalLabel;
    button.textContent = question.value.trim() ? "提交追问" : label;
  }
  question.addEventListener("input", () => updateLabel());
  const form = el("form", { class: "card-head", onsubmit: async event => {
    event.preventDefault();
    const submitted = question.value;
    button.disabled = true;
    try {
      await api("/api/research/run", { method: "POST", body: { ...target, question: submitted } });
      if (submitted === question.value) question.value = "";
      updateLabel();
      await refresh();
    } catch (error) { onError(error); }
    finally { button.disabled = false; }
  } }, question, button);
  return { form, updateLabel };
}

function answerCard(result) {
  return el("article", { class: "card", "data-answer-id": result.result_id },
    el("h4", {}, result.public_input.question), el("strong", {}, result.payload.headline),
    el("small", {}, "依据所属期 " + (result.basis_date || "资料待补")),
    result.payload.findings.map(f => el("p", {}, f.statement, el("small", {}, f.evidence_refs.map(id => {
      const citation = result.citations[id];
      return citation ? [citation.title, citation.source, citation.locator, citation.date].filter(Boolean).join(" · ") : id;
    }).join("；")))),
    result.gaps.length ? el("details", {}, el("summary", {}, "资料待补"), result.gaps.map(g => el("p", {}, g.required_evidence))) : null);
}

export function followupPanel(api, refresh, onError) {
  const active = new Set(["pending", "running", "cancelling"]);
  const states = { cancelled: "已取消", failed: "执行失败", interrupted: "已中断", timed_out: "执行超时",
    pending: "已排队", running: "执行中", cancelling: "正在取消" };
  function control(attempt) {
    const running = active.has(attempt.status);
    return el("button", { type: "button", class: "btn btn-sm", disabled: attempt.status === "cancelling",
      onclick: async event => {
        const button = event.currentTarget;
        button.disabled = true;
        try {
          const url = "/api/research/attempts/" + encodeURIComponent(attempt.attempt_id);
          await api(url + (running ? "/cancel" : "/retry"), { method: "POST" });
          await refresh();
        } catch (error) { onError(error); }
        finally { button.disabled = false; }
      } }, running ? "取消研究" : "重试追问");
  }
  const root = el("section", { class: "stack", "aria-label": "独立问答" });
  const attempts = el("div", { class: "stack" });
  const answers = el("div", { class: "stack" });
  const heading = el("h3", {}, "独立问答");
  heading.hidden = true;
  root.append(heading, attempts, answers);
  function render(view) {
    heading.hidden = !view.followups.length && !view.followup_attempts.length;
    attempts.replaceChildren();
    for (const attempt of view.followup_attempts) {
      attempts.append(el("article", { class: "card" }, el("h4", {}, attempt.question),
        el("p", { role: "status" }, [states[attempt.status], attempt.error].filter(Boolean).join(" · ")), control(attempt)));
    }
    const rendered = new Set(Array.from(answers.children, card => card.dataset.answerId));
    for (const result of view.followups.slice().reverse()) {
      if (!rendered.has(result.result_id)) answers.prepend(answerCard(result));
    }
    return view.followup_attempts.filter(a => active.has(a.status)).map(a => a.attempt_id);
  }
  function controls(attempts) {
    return attempts.map(attempt => el("div", { class: "actions" },
      attempts.length > 1 ? el("small", {}, [states[attempt.status], attempt.basis_date, attempt.attempt_id.slice(-8)].join(" · ")) : null,
      control(attempt)));
  }
  return { root, render, controls };
}

import { sourceDraft } from "./research-source-draft.js";
import { researchHistory } from "./research-history.js";
import { researchAction, followupPanel } from "./research-followups.js";
import { el, marketTable } from "./market-view.js";
import { attemptSubscription } from "./research-subscription.js";

const hypothesisStates = { pending_evidence: "待披露核实", supported: "获得支持", weakened: "受到削弱", falsified: "已证伪" };
const attemptStates = { cancelled: "已取消", failed: "执行失败", interrupted: "已中断", timed_out: "执行超时" };
const gapReasons = { source_unconnected: "缺少可用来源", incomparable_basis: "口径不可比", not_yet_published: "尚待披露" };
const percent = (value, unit = "%") => value == null ? "覆盖不足" : (100 * value).toFixed(2) + unit;
const details = (title, ...content) => el("details", {}, el("summary", {}, title), ...content);

function stockReadings(metrics) {
  const { coverage, memberships, windows } = metrics;
  const rows = Object.entries(windows).map(([window, w]) => el("tr", {}, el("th", { scope: "row" }, window + " 日"),
    el("td", {}, percent(w.stock)), el("td", {}, percent(w.industry)), el("td", {}, percent(w.stock_minus_industry, " 个百分点"))));
  const sectors = memberships.map(m => (m.index_name || m.index_symbol) + "（" + m.effective_start + " 至 " + (m.effective_end || "今") + "）");
  return el("div", {}, el("p", {}, "行业归属 · " + (sectors.join("、") || "缺少有效期内的行业归属")),
    marketTable({ label: "同窗相对表现", columns: ["窗口", "个股", "行业", "差值"].map(label => ({ label })), rows }),
    el("small", {}, `有效收盘 ${coverage.effective_count} / ${coverage.expected_count} 日 · ${coverage.requested_start} 至 ${coverage.requested_end}`));
}

function gaps(result) {
  return details("研究缺口", el("ul", {}, result.gaps.map(g => el("li", {},
    el("strong", {}, g.question + " · " + (gapReasons[g.reason] || g.reason)), el("p", {}, g.required_evidence)))));
}

export function stockResult(result, previous) {
  const payload = result.payload;
  const materials = new Map(result.public_input.materials.map(m => [m.id, m]));
  const findings = payload.findings.map(f => {
    const cited = f.evidence_refs.map(ref => materials.get(ref)).filter(Boolean);
    return el("li", {}, el("strong", {}, f.dimension + " · "), f.statement,
      cited.length ? el("small", {}, cited.map(m => [m.source, m.title, m.locator].join(" · ")).join("；")) : null);
  });
  const diff = payload.diff_from_previous;
  return el("section", { class: "stock-result" }, el("h3", {}, payload.headline),
    el("small", {}, "资料截止 " + result.public_input.snapshot.as_of + " · 依据所属期 " + (result.basis_date || "资料待补")),
    result.status === "delivered" ? stockReadings(result.precomputed_metrics) : null,
    findings.length ? el("ul", {}, findings) : null,
    result.parent_result_id ? details("相对上版变化",
      el("p", {}, "上版判断 · " + (previous?.payload.headline || result.parent_result_id)),
      el("p", {}, diff?.changed_points.join("；") || "本次核验未单列变化"),
      el("p", {}, diff?.unchanged_points.join("；") || "本次核验未单列保留项")) : el("small", {}, "首版，无上版"),
    result.gaps.length ? gaps(result) : null);
}

function hypothesisRow(h, select, findings, closureBasis) {
  const basis = findings.filter(f => f.hypothesis_ids?.includes(h.id));
  return el("li", {}, el("strong", {}, h.proposition), el("span", { class: "pill" }, hypothesisStates[h.status]),
    closureBasis ? closureBasis.map(f => el("p", { "data-closure-id": h.id }, "结案依据 · " + f.statement,
      el("small", {}, f.citations.map(c => c.source + " · " + c.locator).join("；")))) :
      basis.map(f => el("p", {}, "本版依据 · " + f.statement)),
    el("p", {}, "预期信号 · " + h.expected_signal), el("p", {}, "反证条件 · " + h.counter_evidence_condition),
    el("p", {}, "下次核对 · " + h.next_check_event), select ? el("label", {},
      el("input", { type: "checkbox", name: "fulfilled", value: h.id }), "确认已兑现：" + h.proposition) : null);
}

function hypothesisLedger(view, confirm) {
  const receipt = view.display_receipt;
  return el("section", { class: "stock-hypotheses" }, el("h3", {}, "活跃假设"),
    el("ul", {}, view.active_hypotheses.map(h => hypothesisRow(h, !receipt && h.status !== "falsified",
      view.layers.stock_initial.current.payload.findings, Object.hasOwn(view.closure_review.basis, h.id) ? view.closure_review.basis[h.id] : null))),
    receipt ? el("small", {}, "已确认展示 · " + receipt.confirmed_at) :
      el("button", { class: "btn btn-sm", type: "button", disabled: !view.closure_review.can_confirm, onclick: confirm }, "确认已读依据"),
    !receipt && !view.closure_review.can_confirm ? el("small", {}, "缺少已证伪假设的结案依据，请补入材料后重核") : null,
    details(`归档台账（${view.hypothesis_history.length}）`, el("ul", {}, view.hypothesis_history.map(r =>
      el("li", {}, el("strong", {}, r.hypothesis.proposition), el("p", {}, (r.reason === "fulfilled" ? "已兑现" : "已证伪") +
        " · " + r.confirmed_at), el("small", {}, "来源版本 " + r.result_id))))));
}

export function stockCard(api, symbol, followupId, book = "real", onPublished) {
  const target = { target_type: "stock", target_id: symbol, purpose: "LIVE_RUN" };
  const route = location.hash;
  const body = el("div", { class: "stock-body" });
  const message = el("span", { role: "status" });
  const questions = followupPanel(api, refresh, err => showError(err));
  const action = researchAction(api, { ...target, followup_id: followupId }, "了解这只股票", refresh, err => showError(err));
  const root = el("section", { class: "stock-card stack", "aria-label": "个股研究结果" },
    el("div", { class: "card-head" }, el("h2", { class: "card-title" }, "个股研究结果"), action.form), message, body, questions.root);
  root.dataset.route = route;
  root.dataset.symbol = symbol;
  root.dataset.book = book;
  const history = researchHistory(api, result => el("div", {}, stockResult(result),
    el("h3", {}, "当版假设"), el("ul", {}, result.payload.hypotheses.map(h => hypothesisRow(h, false, result.payload.findings)))),
    id => { root.toggleAttribute("data-replay", Boolean(id)); draft.close(); });
  const draft = sourceDraft(api, symbol, () => history.selected || root.dataset.resultId, book, onPublished);
  draft.root.hidden = true;
  root.insertBefore(draft.root, questions.root);
  root.insertBefore(history.root, questions.root);
  const alive = () => root.isConnected && route === location.hash;
  let generation = 0;
  let displayedBody;
  const showError = err => { if (alive()) message.textContent = err.message; };
  const subscription = attemptSubscription(api, alive, refresh, showError);

  async function confirm(resultId, button) {
    button.disabled = true;
    const selected = [...body.querySelectorAll("input[name=fulfilled]:checked")].map(input => input.value);
    const displayed = Array.from(body.querySelectorAll("[data-closure-id]"), row => row.dataset.closureId);
    try {
      await api("/api/research/results/" + encodeURIComponent(resultId) + "/confirm-display",
        { method: "POST", body: { fulfilled_ids: selected, displayed_hypothesis_ids: [...new Set(displayed)] } });
      await refresh();
    } catch (err) { showError(err); }
    finally { button.disabled = false; }
  }

  async function refresh() {
    const request = ++generation;
    subscription.stop();
    try {
      const view = await api("/api/research/results", { params: { ...target, include_history: true } });
      if (!alive() || request !== generation) return;
      const { current, previous, attempt, attempts: canonicalAttempts, latest_check: check, insufficient_result: insufficient } = view.layers.stock_initial;
      history.update(view.history);
      draft.root.hidden = !view.history.length;
      const status = view.stock_status;
      action.updateLabel(current ? "基于新材料重核" : "了解这只股票");
      message.textContent = [status.new_disclosure && "有新披露待重核", status.stale_by_upstream && "上游观测变化待重核",
        attempt && (current ? "正在基于新材料更新…" : "首研进行中…"),
        attemptStates[check?.attempt_status] && [attemptStates[check.attempt_status], check.error].filter(Boolean).join(" · ")
      ].filter(Boolean).join(" · ");
      const signature = [current?.result_id, insufficient?.result_id, view.display_receipt?.confirmed_at,
        ...canonicalAttempts.map(a => a.attempt_id + a.status), check?.decision_reason === "fetch_failed" && check.check_id].join("/");
      if (signature !== displayedBody) {
        body.replaceChildren();
        body.append(...questions.controls(canonicalAttempts));
        const primary = current || insufficient;
        if (primary) {
          if (!history.selected && root.dataset.resultId !== primary.result_id) draft.close();
          root.dataset.resultId = primary.result_id;
        }
        if (insufficient) body.append(stockResult(insufficient, current));
        if (current) body.append(stockResult(current, previous),
          hypothesisLedger(view, e => confirm(current.result_id, e.currentTarget)));
        if (check?.decision_reason === "fetch_failed") body.append(gaps(check));
        displayedBody = signature;
      }
      const attempts = questions.render(view);
      attempts.push(...canonicalAttempts.map(a => a.attempt_id));
      subscription.watch(attempts);
    } catch (err) { showError(err); }
  }
  root.addEventListener("research-updated", refresh);
  queueMicrotask(refresh);
  return root;
}

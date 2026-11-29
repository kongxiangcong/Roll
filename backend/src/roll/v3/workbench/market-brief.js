import { researchAction, followupPanel } from "./research-followups.js";
import { researchHistory } from "./research-history.js";
import { attemptSubscription } from "./research-subscription.js";
import { el } from "./market-view.js";

const titles = { market_long: "长期 · 估值与边界", market_mid: "中期 · 信用与景气传导", market_short: "短期 · 参与广度与资金" };

const reasons = { incomparable_basis: "口径断点", source_unconnected: "缺少可用来源", fetch_failed: "获取失败",
  not_yet_published: "尚待披露" };
const terminal = { cancelled: "已取消", failed: "执行失败", interrupted: "已中断", timed_out: "执行超时" };
const percent = value => value == null ? "覆盖不足" : (100 * value).toFixed(2) + "%";
const points = value => value == null ? "缺少同窗可比读数" : (100 * value).toFixed(2) + " 个百分点";
const target = { target_type: "market", target_id: "CN", purpose: "LIVE_RUN" };

export function marketReadings(scenario, metrics) {
  if (scenario === "market_long") {
    const erp = metrics.erp;
    const rank = erp?.seven_years;
    const readings = [
      "股债估值代理利差 " + percent(erp?.current),
      "七年月末同口径分位 " + percent(rank?.percentile) + (rank ? `（${rank.covered_months} / ${rank.expected_months} 月）` : ""),
    ];
    if (erp?.delta_ep != null) readings.push(`较前期贡献：盈利收益率 ${points(erp.delta_ep)}，国债收益率 ${points(erp.negative_delta_y10y)}`);
    return readings;
  }
  if (scenario === "market_mid") {
    return [["macro:tsf_yoy", "社融存量同比", "%"], ["macro:pmi_new_orders", "PMI 新订单", " 点"]].map(([key, name, unit]) => {
      const metric = metrics.series?.[key];
      return name + (metric?.current == null ? " · 缺少可比月度读数" :
        ` ${metric.current}${unit} · ${metric.period_date}（连续可比 ${metric.comparable_months} 月）`);
    });
  }
  const breadth = metrics.breadth;
  const flow = metrics.etf_flow?.windows?.["1"];
  return [
    breadth ? `上涨占比 ${percent(breadth.advancing_share)} · ${breadth.pool} 有效 ${breadth.effective_count} / ${breadth.expected_count} 家` : "上涨占比 · 缺少可比股票池",
    "大小盘收益差（沪深 300 减中证 1000，1 日） " + points(metrics.style_spread?.["1"]),
    "宽基 ETF 估算净申赎额（1 日） " + (flow?.amount_cny == null ? "缺少同窗份额及净值" :
      `${flow.amount_cny.toLocaleString("zh-CN")} 元 · ${flow.fund_count} 只`),
  ];
}

function details(label, ...content) {
  return el("details", {}, el("summary", {}, label), ...content);
}

function gapList(result) {
  return details(result.status === "insufficient_evidence" ? "待补证据" : "缺项部分结论",
    el("ul", {}, result.gaps.map(gap => el("li", {}, el("strong", {}, gap.question + " · " + (reasons[gap.reason] || gap.reason)),
      el("p", {}, gap.required_evidence)))));
}

function versionChange(result, previous) {
  const diff = result.payload.diff_from_previous;
  if (!result.parent_result_id) return details("首版，无上版", "本版为首次研究。");
  return details("相对上版变化", el("p", {}, "上版判断 · " + (previous?.payload.headline || result.parent_result_id)),
    el("p", {}, "本次变化 · " + (diff?.changed_points.join("；") || "已重新核验本版依据")),
    el("p", {}, "保留依据 · " + (diff?.unchanged_points.join("；") || "回包未单列保留项")));
}

function columnView(scenario, layer, today, historical = false) {
  const { current, previous, latest_check: check, attempt, insufficient_result: insufficient } = layer;
  const result = insufficient || current;
  const card = el("article", { class: "card brief-column", "data-scenario": scenario, "data-result-id": result?.result_id },
    el("h3", {}, titles[scenario]));
  if (check) card.append(el("p", { class: "muted" }, "检查时间 " + check.request.requested_at.replace("T", " ").slice(0, 19)));
  if (attempt) card.append(el("p", { role: "status" }, current ? "正在基于今日数据更新…" : "首研进行中…"));
  if (terminal[check?.attempt_status]) card.append(el("p", {}, terminal[check.attempt_status] + " · " + (check.error || "可重新发起")));
  if (!result) {
    if (!attempt) card.append(el("p", { class: "muted" }, "尚无已交付结论"));
    return card;
  }
  const reused = ["reused", "fetch_failed"].includes(check?.decision_reason);
  const basis = result.basis_date || "核心依据缺失";
  const status = historical ? "历史版本" : insufficient ? "证据不足" : reused || attempt || terminal[check?.attempt_status] ? `沿用${basis}结论` :
    result.delivered_at.slice(0, 10) === today ? "今日更新" : `${result.delivered_at.slice(0, 10)} 更新`;
  card.append(el("strong", {}, result.payload.headline), el("p", {}, `${status} · 依据所属期 ${basis}`));
  if (!insufficient) {
    card.append(el("ul", { class: "brief-readings" }, marketReadings(scenario, result.precomputed_metrics).map(text => el("li", {}, text))));
    const findings = result.payload.findings;
    if (findings.length) card.append(el("p", {}, (findings.find(f => f.kind === "interpretation") || findings[0]).statement));
    card.append(versionChange(result, previous));
  }
  if (result.gaps.length) card.append(gapList(result));
  if (check?.decision_reason === "fetch_failed") card.append(el("p", {}, check.gaps.map(g => g.required_evidence).join("；")));
  if (insufficient && current) card.append(details("上次有效结论 · " + current.basis_date, current.payload.headline,
    el("ul", {}, marketReadings(scenario, current.precomputed_metrics).map(t => el("li", {}, t)))));
  return card;
}

export function marketBrief(api) {
  const grid = el("div", { class: "brief-columns" });
  const comparison = el("aside", { class: "brief-comparison" });
  const message = el("p", { class: "muted", role: "status" });
  const showError = err => { if (alive()) message.textContent = err.message; };
  const questions = followupPanel(api, refresh, err => showError(err));
  const action = researchAction(api, target, "生成 / 更新市场研判", refresh, showError);
  const root = el("section", { class: "market-brief stack", "aria-label": "市场环境简报" },
    el("div", { class: "card-head" }, el("h2", { class: "card-title" }, "市场环境简报"), action.form), message, grid, comparison, questions.root);
  let request = 0;

  const cards = new Map();
  const histories = new Map();
  const alive = () => root.isConnected && root.dataset.route === location.hash;
  root.dataset.route = location.hash;
  const subscription = attemptSubscription(api, alive, refresh, error => { message.textContent = error.message; });

  async function refresh() {
    const generation = ++request;
    subscription.stop();
    try {
      const view = await api("/api/research/results", { params: { ...target, include_history: true } });
      if (!alive() || generation !== request) return;
      const attempts = questions.render(view);
      const excerpts = [];
      for (const [scenario, layer] of Object.entries(view.layers)) {
        if (!histories.has(scenario)) {
          histories.set(scenario, researchHistory(api, result => {
            const layer = result.status === "insufficient_evidence" ? { insufficient_result: result } : { current: result };
            const card = columnView(scenario, layer, null, true);
            return el("div", {}, ...Array.from(card.children).slice(1));
          }, id => cards.get(scenario)?.node.toggleAttribute("data-replay", Boolean(id))));
        }
        const history = histories.get(scenario);
        history.update(view.history.filter(h => h.scenario_id === scenario));
        const signature = [layer.current?.result_id, layer.latest_check?.check_id, layer.latest_check?.attempt_status,
          ...layer.attempts.map(a => a.attempt_id + a.status), layer.insufficient_result?.result_id, view.today].join("/");
        if (signature !== cards.get(scenario)?.signature) {
          const node = columnView(scenario, layer, view.today);
          node.toggleAttribute("data-replay", Boolean(history.selected));
          node.append(...questions.controls(layer.attempts));
          node.append(history.root);
          const old = cards.get(scenario)?.node;
          if (old) old.replaceWith(node);
          else grid.append(node);
          cards.set(scenario, { signature, node });
        }
        attempts.push(...layer.attempts.map(a => a.attempt_id));
        const result = layer.current;
        const finding = result?.payload.findings.find(f => f.evidence_refs.length);
        excerpts.push(el("p", {}, el("strong", {}, titles[scenario].split(" · ")[0] + " · "),
          result && finding && !layer.insufficient_result
            ? `${result.basis_date} ${result.payload.headline}。 ${finding.statement} ${marketReadings(scenario, result.precomputed_metrics)[0]}`
            : "缺少本层研判依据"));
      }
      comparison.replaceChildren(el("h3", {}, "跨周期依据对照"), ...excerpts);
      message.textContent = "";
      subscription.watch(attempts);
    } catch (err) { if (alive()) message.textContent = err.message; }
  }

  root.addEventListener("research-updated", refresh);
  root.ready = Promise.resolve().then(refresh);
  return root;
}

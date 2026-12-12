import {el} from "./market-view.js";

// Keep drafts local to this tab, account and security. A temporarily detached
// card can rejoin an in-flight inquiry without submitting the same request.
const drafts = new Map();
const running = new Map();
const firstQuestion = "和保留现金或替代资产相比，这只股票未来 12 个月是否值得占用资金？请核对估值、最强反证和能改变判断的信号。";
const hasAssessment = answer => Boolean(answer?.assessment && Object.keys(answer.assessment).length);

export function holdingQuestion({api,symbol,book,watched=true,autoStart=false}) {
  const key = book + "/" + symbol;
  const path = "/api/research/holdings/"+encodeURIComponent(symbol);
  const savedAttempt = "roll.inquiry/"+key;
  if (!running.has(key)) {
    const attempt_id = sessionStorage.getItem(savedAttempt);
    if (attempt_id) running.set(key,Promise.resolve({attempt_id}));
  }
  let previous = null;
  let adoption = null;
  let saving = false;
  let failures = 0;
  let loading = true;
  let generation = 0;
  const question = el("textarea", {rows:1, maxlength:600, "aria-label":"研究问题",
    placeholder:"选填，例如交付增长能否带来更多现金？",
    oninput:edit});
  question.value = drafts.get(key)?.text || "";
  const once = el("input",{type:"checkbox",checked:drafts.get(key)?.once,onchange:edit});
  const send = el("button",{class:"btn btn-primary",type:"button",onclick:ask},"研究这只股票");
  const adopt = el("button",{class:"btn btn-primary",type:"button",onclick:()=>setAdoption(true)});
  const stop = el("button",{class:"btn btn-sm",type:"button",onclick:()=>setAdoption(false)},"停止跟踪");
  const schedule = el("small",{class:"hq-schedule"});
  const progress = el("ol",{class:"journey-path","aria-label":"研究进度"});
  const feedback = el("div", {role:"status"});
  const result = el("div",{class:"hq-answer"});
  const proposal = el("div", {class:"hq-proposal"});
  const legacy = el("small",{hidden:true},"旧研究未给出资金取舍，可在“研究档案、历史与交易预案”查看。");
  const prompt = el("div",{class:"hq-intro"},el("h3",{},"这只股票值得占用资金吗？"),
    el("p",{},"先和留现金、其他投资比较，再看估值、反证和改变判断的信号。"),legacy);
  const reviews = el("div",{class:"hq-reviews"});
  const input = el("div",{class:"hq-input"},question,
    el("div",{class:"hq-options"},el("label",{},once," 只问一次，不更新主线"),
      el("small",{},"只写公开问题，请勿填写账户、金额、成本或持仓数量。")));
  // Keep the buttons stationary between pointer-down and click on narrow screens.
  input.addEventListener("focusin",()=>input.setAttribute("data-editing",""));
  const node = el("section",{class:"holding-question","aria-label":symbol+" 持仓研究"},
    progress,result, prompt, feedback,
    el("div",{class:"hq-controls"},input,el("div",{class:"hq-line"},adopt,send,stop),schedule),
    reviews,proposal);
  function label() {
    const editing = Boolean(question.value.trim());
    const canonical = previous?.track && previous.result_id;
    const active = adoption?.active;
    const current = active && canonical === adoption.result_id;
    const stage = current ? 2 : canonical ? 1 : 0;
    node.dataset.stage=["research","decision","tracking"][stage];
    progress.hidden = previous?.track===false;
    progress.replaceChildren(...["研究公司","判断资金取舍","跟踪与复核"].map((text,i)=>
      el("li",{"aria-current":i===stage?"step":null,class:i<stage?"complete":""},
        el("span",{},i<stage?"✓":String(i+1)),text)));
    const available = watched && canonical && previous.adoptable !== false && !editing && !once.checked;
    prompt.hidden = Boolean(previous);
    input.toggleAttribute("data-expanded",editing || once.checked);
    send.textContent = !previous ? "研究这只股票" : editing ? "提交追问" : "复核这次判断";
    if (previous) question.placeholder = "追问一个新问题，留空复核上次判断";
    adopt.hidden = !available || current;
    stop.hidden = !active;
    adopt.textContent = active ? "采纳新判断并跟踪" : "采纳并跟踪";
    send.classList.toggle("btn-primary",adopt.hidden);
    const timing = "仅在本地服务运行时，交易日 15:30 收盘复核，周五 16:00 周复盘。不会发布交易计划。";
    if (editing || once.checked || previous?.track === false) schedule.textContent = "";
    else if (active && !current) schedule.textContent = "研究已更新，自动复盘已暂停。"+
      (available ? "重新采纳后，"+timing : "请先复核最新判断。");
    else if (!canonical) schedule.textContent = "";
    else if (current) schedule.textContent = "已采纳。"+timing;
    else if (previous.adoptable === false) schedule.textContent = "本次结果仅供参考，请先完成正式研究再采纳。";
    else if (!watched) schedule.textContent = "加入观察后可采纳这次判断。";
    else schedule.textContent = (adoption ? "已停止跟踪。重新采纳后，" : "采纳后，")+timing;
  }
  function edit() {
    if (!once.checked && previous?.track===false) {
      previous=null;
      result.replaceChildren();
      load();
    }
    drafts.set(key,{text:question.value,once:once.checked});
    result.toggleAttribute("data-previous", Boolean(question.value.trim()));
    label();
  }
  function busy(value) {
    send.disabled = question.disabled = once.disabled = adopt.disabled = value || saving;
    stop.disabled = saving;
    result.toggleAttribute("data-reviewing",running.has(key));
    node.setAttribute("aria-busy", String(value || saving));
  }
  async function setAdoption(active) {
    if (saving) return;
    saving=true;
    const result_id = active ? previous.result_id : adoption.result_id;
    generation++;
    busy(true);
    feedback.textContent = active ? "正在保存跟踪设置…" : "正在停止跟踪…";
    try {
      await api(path+"/adoption",{method:"POST",body:{book_id:book,result_id,active}});
      feedback.textContent = "";
      await load();
      window.dispatchEvent(new CustomEvent("journey-changed",{detail:{symbol,book}}));
    } catch (e) {
      feedback.textContent = e.message;
      await load();
    } finally {
      saving=false;
      busy(running.has(key));
    }
  }
  function present(answer) {
    previous = answer;
    result.toggleAttribute("data-previous", Boolean(question.value.trim()));
    label();
    renderAnswer(result,answer,symbol);
    proposal.replaceChildren();
    if (!answer.track) return;
    const href = "#lab/"+encodeURIComponent(symbol)+"/question";
    function openDraft() {
      const card = [...document.querySelectorAll(".stock-card")].find(c=>
        c.dataset.symbol===symbol && c.dataset.book===book && c.dataset.resultId===answer.result_id &&
        !c.hasAttribute("data-replay"));
      const draft = card?.querySelector(".source-draft:not([hidden])");
      if (!draft) return false;
      const advanced = draft.closest(".journey-advanced");
      if (advanced) advanced.open = true;
      draft.scrollIntoView({block:"center"});
      const start=draft.querySelector(":scope > button:not([hidden])");
      if (start && !start.disabled) start.click();
      else draft.querySelector("button:not([hidden])")?.focus();
      return true;
    }
    const link = el("a",{href,onclick:e=>{
        if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
        if (openDraft()) return e.preventDefault();
        // The reader may mount asynchronously after following the deep link.
        const observer = new MutationObserver(()=>{
          if (location.hash !== href || openDraft()) observer.disconnect();
        });
        observer.observe(document.body,{childList:true,subtree:true,attributes:true,attributeFilter:["hidden","data-result-id"]});
        setTimeout(()=>observer.disconnect(),15000);
      }},"查看研究依据与起草预案");
    proposal.append(link);
  }
  function ask() {
    if (running.has(key)) return;
    autoStart = false;
    generation++;
    feedback.textContent = "正在核对原文、反证和下一次验证条件…";
    const body = {symbol, question:question.value.trim() || previous?.question || firstQuestion, track:!once.checked};
    running.set(key,api("/api/research/ask",{method:"POST",body}).then(receipt=>{
      sessionStorage.setItem(savedAttempt,receipt.attempt_id);
      return receipt;
    }));
    poll();
  }
  async function poll() {
    if (!node.isConnected || !running.has(key)) return;
    const attempt = running.get(key);
    const current = () => node.isConnected && running.get(key) === attempt;
    busy(true);
    try {
      const {attempt_id} = await attempt;
      if (!current()) return;
      let reply;
      try {
        reply = await api("/api/research/inquiries/"+encodeURIComponent(attempt_id));
        failures=0;
      } catch (e) {
        if (!current()) return;
        if (e.status===404 || e.status===400 || e.status===410) throw e;
        failures++;
        if (failures<=3) {
          feedback.textContent="连接中断，正在重新读取本次进度…";
          setTimeout(poll,1000 * 2**(failures-1));
        } else {
          feedback.replaceChildren("暂时无法读取结果。",el("button",{type:"button",class:"btn btn-sm",
            onclick:()=>{failures=0;feedback.textContent="正在重连…";poll();}},"重新连接"));
        }
        return;
      }
      if (!current()) return;
      if (["pending","running","cancelling"].includes(reply.status)) {
        feedback.textContent = "正在核对资料与反证，完成后更新判断。";
        setTimeout(poll,1800);
        return;
      }
      if (!hasAssessment(reply.answer)) throw new Error(reply.error || "本次未交付资金判断，保留上次结果。");
      feedback.textContent = "";
      drafts.delete(key);
      input.removeAttribute("data-editing");
      question.value = "";
      once.checked = !reply.answer.track;
      present(reply.answer);
      if (reply.answer.track) window.dispatchEvent(new CustomEvent("holding-updated",{detail:{symbol,book}}));
    } catch (e) {
      if (!current()) return;
      feedback.textContent=e.message;
      const settings=document.querySelector("#journey-settings");
      if (settings && /真实执行器|研究助手设置|未配置/.test(e.message)) {
        feedback.append(el("button",{class:"btn btn-sm",type:"button",onclick:()=>{
          settings.open=true;
          settings.scrollIntoView({block:"center"});
        }},"选择研究助手"));
      }
    }
    generation++;
    sessionStorage.removeItem(savedAttempt);
    running.delete(key);
    busy(false);
    if (!reviews.hasChildNodes() || previous?.track) load();
  }
  async function load() {
    const current = ++generation;
    try {
      const data = await api(path,{params:{book_id:book}});
      if (!node.isConnected || current !== generation) return;
      adoption = data.adoption;
      const archived = Boolean(data.answer && !hasAssessment(data.answer));
      legacy.hidden = !archived;
      if (previous?.track !== false && !running.has(key)) {
        if (hasAssessment(data.answer)) present(data.answer);
        else if (archived || data.answer === null) {
          previous = null;
          proposal.replaceChildren();
          result.replaceChildren();
        }
      }
      label();
      renderReviews(reviews,data,{api,symbol,book,onQuestion:title=>{
        if (question.disabled) return;
        question.value = ("请核对《"+title+"》原文及更正，是否推翻已有核心假设？").slice(0,600);
        edit();
        question.focus();
      }});
      if (autoStart && (data.answer === null || archived) && !previous && !running.has(key) &&
          !question.value.trim() && !once.checked) ask();
    } catch (e) {
      if (node.isConnected && current === generation && !running.has(key)) feedback.textContent=e.message;
    } finally {
      autoStart = false;
      if (loading) {
        loading = false;
        if (!running.has(key)) busy(false);
      }
    }
  }
  label();
  busy(true);
  if (running.has(key)) autoStart = false;
  queueMicrotask(()=>{ load(); if (running.has(key)) poll(); });
  const update = ()=>{ if(node.isConnected) load(); else window.removeEventListener("research-updated",update); };
  window.addEventListener("research-updated",update);
  return node;
}
function valuationPanel(v,cite) {
  if (!v) return null;
  if (v.status !== "computed") return el("small",{},"估值情景待核　"+v.reason);
  const signed = x=>(x>0?"+":"")+x.toFixed(2);
  const head = (...labels)=>el("thead",{},el("tr",{},labels.map(t=>el("th",{scope:"col"},t))));
  const table = (label,header,rows)=>el("div",{class:"hq-case-table"},
    el("table",{"aria-label":label},header,el("tbody",{},rows)));
  const row = (label,...values)=>el("tr",{},el("th",{scope:"row"},label),values.map(x=>el("td",{},x)));
  const central = v.rows[1];
  return el("details",{class:"hq-case","aria-label":"估值与资金比较"},
    el("summary",{},"12 个月情景测算 · 每万元基准情景相对替代方案 "+signed(central.vs_alternative_per_10000)+" 元"),
    el("p",{},v.trade_date+" 收盘 "+v.reference_price+" 元。按基准 "+central.multiple+" 倍计算，"+
      v.metric+"需达到 "+central.cash_break_even+" 元才能保本，达到 "+central.alternative_break_even+
      " 元才能追平替代方案。"),
    el("p",{},v.alternative+" · 假设收益 "+signed(v.hurdle_pct)+"%，对应股价 "+v.hurdle_price+" 元。"),
    table("不同情景的资金取舍",head("情景","估值（元）","对现金","对替代（百分点）"),
      v.rows.map(r=>row(r.name,r.price.toFixed(2),signed(r.return_pct)+"%",signed(r.excess_pp)))),
    table("每万元资金差额",head("每万元","比现金多／少（元）","比替代多／少（元）"),
      v.rows.map(r=>row(r.name,signed(r.vs_cash_per_10000),signed(r.vs_alternative_per_10000)))),
    v.upside_weight_pct != null && el("p",{},"如果只考虑上行和下行两种结果，上行权重达到 "+
      v.upside_weight_pct+"% 才能追平较高门槛。这是盈亏平衡条件，不是发生概率。"),
    el("small",{},v.basis),
    v.reverse_margins?.length > 0 && el("p",{},"按基准每股收入 "+central.per_share+
      " 元，分别假设以下市盈率，反推需要的净利率。倍数仅用于敏感性分析。"),
    v.reverse_margins?.length ? table("反推净利率",head("假设市盈率","保本所需净利率","追平替代所需净利率"),
      v.reverse_margins.map(r=>row(r.pe+" 倍",r.cash_pct+"%",r.alternative_pct+"%"))) : null,
    el("details",{},el("summary",{},"拆开看经营假设与估值倍数"),
      el("p",{},v.anchor_label+" · 原文 "+v.anchor_value,cite([v.anchor_id])),
      el("p",{},v.assumptions),
      v.rows.map(r=>el("p",{},el("strong",{},r.name+"　"),r.condition)),
      el("p",{},"按行改变"+v.metric+"，按列改变"+v.method+" 倍数。交叉格为估值（元/股）。"),
      table("经营与倍数交叉测算",head(v.metric,...v.rows.map(r=>r.multiple+" 倍")),
        v.rows.map((r,i)=>row(String(r.per_share),...v.sensitivity[i].map(n=>n.toFixed(2)))))));
}

function renderAnswer(node,answer,symbol) {
  const line = (label,value)=>value ? el("p",{},el("strong",{},label+"　"),value) : null;
  const a = answer.assessment || {};
  const stance = {hold:"偏强",reduce:"偏弱",add:"偏强",wait:"等待验证"}[a.stance];
  const cite = (ids=[]) => ids.map(id=>{
    const m = answer.citations?.[id] || {};
    const label = [m.symbol,m.title || m.series,m.period_date,
      m.extraction_version === "focus-mineru-v1" && "MinerU 解析，请核原页",
      m.unverified_table && "表格待核"].filter(Boolean).join(" ");
    const url = m.locator || "";
    return /^https?:\/\//i.test(url) ? el("a",{href:url, target:"_blank",rel:"noreferrer"}," 「"+label+"」") :
      el("small",{}," 「"+(label || id)+" "+url+"」");
  });
  const at = answer.as_of && new Intl.DateTimeFormat("zh-CN", {
    timeZone:"Asia/Shanghai", dateStyle:"short", timeStyle:"short"}).format(new Date(answer.as_of));
  const leads = (answer.web_leads || []).filter(item => item.status !== "verified");
  const check = answer.review;
  const capital = answer.capital_argument;
  const v = answer.valuation_test;
  const margin = v?.reverse_margins?.find(r=>r.pe===30);
  const compact = Boolean(capital && v?.status==="computed");
  const choices = {candidate:"优先研究本股",alternative:"优先替代资产",cash:"优先保留现金",unresolved:"尚未证明值得占用资金"};
  const verdict = {unchanged:"维持",strengthened:"增强",weakened:"削弱",reversed:"反转",unresolved:"待核"};
  node.replaceChildren(...[el("div", {class:"hq-judgment"},
    el("small",{},[symbol,answer.track?"主线研究":"仅本次",at,"研究观点，未改变交易计划"].filter(Boolean).join(" · ")),
    el("h3",{},answer.headline),
    capital && el("div",{class:"hq-choice"},el("small",{},"12 个月资金取舍"),
      el("strong",{},choices[capital.preferred] || choices.unresolved),el("p",{},capital.advantage)),
    margin && line("现价要求什么","假设每股收入 "+v.rows[1].per_share+" 元、退出时市盈率 30 倍，净利率需达到 "+
      margin.cash_pct+"% 才能保本，达到 "+margin.alternative_pct+"% 才能追平 "+v.hurdle_pct+"% 的替代收益假设。"),
    capital?.limits?.length > 0 && line("仍需证明",capital.limits.join("，")),
    stance && el("p",{},el("strong",{}, "20 个交易日观点"),el("span",{},
      el("span",{class:"hq-stance"},stance),
      ({hold:"预计跑赢现金",add:"预计跑赢现金",reduce:"预计跑输现金",wait:"方向优势尚不明确"})[a.stance])),
    !compact && line("选择与代价",a.alternatives), !compact && line("最强反证",a.counterargument),
    !compact && line("判断变化",a.decision_change), !compact && line("判断何时失效",a.thesis_breaker),
    capital && line("改变选择的信号",capital.required_signal),
    line("下次核验",a.next_check)),
    answer.effectiveness && !capital && line("本股方向核验",answer.effectiveness.summary),
    answer.effectiveness && capital && el("details",{},el("summary",{},"历史判断与到期核验"),
    line("本股方向核验",answer.effectiveness?.summary),
    line("资金复盘",answer.effectiveness?.capital?.result_id===answer.result_id && answer.effectiveness?.capital?.start &&
      "按交付后首个完整交易日 "+answer.effectiveness.capital.start+" 开盘起算，实际核验日期以此处为准。"+
      answer.effectiveness.capital.detail),
    answer.effectiveness?.last_annual && answer.effectiveness.last_annual.result_id !== answer.effectiveness.capital?.result_id &&
      line("本股最近到期的资金复盘",answer.effectiveness.last_annual.detail)),
    compact && el("details",{},el("summary",{},"什么情况下会判断错"),
      line("资金取舍的反例",capital.failure),cite(capital.evidence_refs),
      line("选择与代价",a.alternatives),line("最强反证",a.counterargument),
      line("判断变化",a.decision_change),line("判断何时失效",a.thesis_breaker)),
    check && check.verdict !== "initial" && el("details",{},el("summary",{},"对照上次判断 · "+(verdict[check.verdict]||"待核")),
      line("上次证伪条件",check.previous_test),line("上次待核",check.previous_check),
      line("到期记录",check.previous_outcome),line("本次检验",check.prior_test),
      line("修正依据",check.explanation),cite(check.evidence_refs),
      check.attribution && line("基准估值变化","先固定旧倍数，经营假设影响 "+check.attribution.operations+
        " 元，再更新倍数影响 "+check.attribution.multiple+" 元。期间股价变化 "+check.attribution.price+" 元。"),
      check.new_disclosures && el("small",{},"引用中新披露 "+check.new_disclosures.length+
        " 项，补读或日期待核 "+check.further_reading.length+" 项。")),
    valuationPanel(answer.valuation_test,cite),
    el("details",{},el("summary",{},"估值、计算与原始依据"),
      !compact && capital && line("资金取舍的反例",capital.failure),
      !compact && capital && cite(capital.evidence_refs),
      line("上次问题",answer.question),line("经营观察期",a.horizon),line("核验口径",answer.effectiveness?.method),
      line("估值",a.valuation), cite(a.evidence_refs),line("反方待核",answer.challenge?.missing),cite(answer.challenge?.evidence_refs),
      (answer.calculations || []).map(c=>line(c.name,c.status==="computed" ?
        c.left_value+" 与 "+c.right_value+" 的 "+({difference:"差额",ratio:"比值",growth:"增长率"})[c.operation]+
        " 为 "+c.value+"（"+c.basis+"）" : c.reason)),
      (answer.findings || []).map(f=>el("p",{},f.kind==="fact"?"事实　":"判断　",f.statement,cite(f.evidence_refs))),
      (answer.hypotheses || []).map(h=>line(({core:"核心",forecast:"预测",context:"背景"})[h.role] || "假设",
        h.proposition+"。失效条件　"+h.counter_evidence_condition+"。复核　"+h.next_check_event)),
      [...new Set((answer.gaps || []).map(g=>g.required_evidence || g.reason).filter(Boolean))].map(g=>line("未核",g)),
      leads.length ? el("section",{class:"hq-leads","aria-label":"待核网页线索"},
        el("h4",{},"网页线索 · 未作为核实证据"),
        leads.map(m=>el("p",{},/^https?:\/\//i.test(m.url) ?
          el("a",{href:m.url,target:"_blank",rel:"noreferrer"},m.title || m.url) : m.title || "网页来源待核",
          el("small",{}," · 待核")))) : null)].filter(Boolean));
}
const terms = {suspend:"暂停重审价", defensive:"防守减持价", support:"支撑观察价", failure:"突破失守价",
  failed_high:"冲高观察价", breakout:"突破观察价",ratio:"放量倍数",step:"每次调整股数",defensive_cap:"防守股数上限",
  max_shares:"常规股数上限",max_fraction:"仓位上限 (0–1)",max_gap:"开盘偏离上限 (0–1)"};
function renderReviews(node,data,{api,symbol,book,onQuestion}) {
  const message = el("small",{role:"status"});
  const fields = Object.entries(terms).map(([name,label])=>el("label",{},label,
    el("input",{name,type:"number",step:"any",min:"0",required:true,value:data.rules?.[name]})));
  const form = el("form",{onsubmit:e=>{
    e.preventDefault();
    run("daily",Object.fromEntries([...new FormData(form)].map(([k,v])=>[k,Number(v)])));
  }},el("p",{},"仅记录条件观察。人民币价格由低到高填写。不会更改已确认计划或产生委托。"),
  el("div",{class:"hq-fields"},fields),el("button",{class:"btn",type:"submit"},"保存并试算"),
  data.rules && el("button",{class:"btn",type:"button",onclick:()=>run("daily",{})},"停用观察"));
  const render = (name,r)=>r && el("details",{},el("summary",{},name+" · "+
    (r.trade_date && !r.headline.includes(r.trade_date) ? r.trade_date+"　":"")+r.headline),
    r.research?.result_id && r.research.result_id!==data.answer?.result_id &&
      el("small",{},"这份复盘依据此前的研究，尚未核对当前判断。"),
    el("p",{},r.summary),el("p",{},r.next_step),r.evaluation?.summary && el("p",{},r.evaluation.summary),
    r.limitations.map(t=>el("p",{},t)),
    r.observation?.technical_rule && el("p",{},"量价观察　"+r.observation.technical_rule+"，仅用于研究"),
    r.execution && el("p",{},"计划对应成交　"+(r.execution.status==="no_plan"?"无事前计划":
      r.execution.status==="no_action"?"无需交易":r.execution.filled_quantity == null ? "未核实" :
      r.execution.filled_quantity+" 股")+" · 未决委托 "+r.execution.pending_orders.length+" 笔"),
    (r.disclosure?.items || []).map(d=>el("p",{},
      /^https?:\/\//i.test(d.url) ? el("a",{href:d.url,target:"_blank",rel:"noreferrer"},d.title) : d.title,
      el("button",{class:"btn btn-sm",type:"button",onclick:()=>onQuestion(d.title)},"据此追问"))),
    r.recommendation && el("p",{},r.recommendation));
  async function run(period,rules) {
    node.querySelectorAll("button").forEach(b=>b.disabled=true);
    message.textContent="正在核对日线、公告与计划…";
    try {
      const r = await api("/api/research/holdings/"+symbol+"/review",{method:"POST",params:{book_id:book},body:{period,rules}});
      const updated = await api("/api/research/holdings/"+symbol,{params:{book_id:book}});
      renderReviews(node,updated,{api,symbol,book,onQuestion});
      window.dispatchEvent(new CustomEvent("journey-changed",{detail:{symbol,book}}));
      node.prepend(el("p",{role:"status"},r.headline+"　"+r.next_step));
    } catch(e) { message.textContent=e.message; node.querySelectorAll("button").forEach(b=>b.disabled=false); }
  }
  node.replaceChildren(el("div",{class:"hq-line"},["daily","weekly"].map((p,i)=>
    el("button",{class:"btn",type:"button",onclick:()=>run(p)},i?"本周复盘":"收盘核对")),message),
    ...[render("日报",data.daily),render("周报",data.weekly)].filter(Boolean),
    el("details",{},el("summary",{},data.rules?"编辑条件观察（仅影子）":"添加条件观察（仅影子）"),form));
}


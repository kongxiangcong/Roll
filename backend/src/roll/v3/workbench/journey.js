import {el} from "./market-view.js";

export const researchURL = symbol => "#lab/" + encodeURIComponent(symbol) + "/question";

// Navigation alone must never spend a research call. Only an explicit submission
// carries this one-use intent, scoped to the selected book and security.
let launch;
export function beginResearch(book, symbol) {
  launch = {book, symbol};
  location.hash = researchURL(symbol);
}
export function takeLaunch(book, symbol) {
  const match = launch?.book === book && launch.symbol === symbol && location.hash === researchURL(symbol);
  launch = null;
  return match;
}

export function stockEntry(api, book, label, onObserve) {
  const field = el("input", {required:true, maxlength:36, placeholder:"股票名称或代码", "aria-label":label});
  const feedback = el("div", {class:"journey-feedback",role:"status"});
  const choices = el("div", {class:"journey-options"});
  const form = el("form",{class:"journey-entry",onsubmit:submit},
    el("div",{class:"inline-add"},field),
    el("div",{class:"actions"},
      el("button",{class:"btn btn-primary",type:"submit",value:"start"},"加入并研究"),
      el("button",{class:"btn",type:"submit",value:"observe"},"仅观察"),
      el("button",{class:"btn btn-ghost btn-sm",type:"submit",value:"open"},"打开研究")),
    feedback,choices);
  field.oninput=()=>{feedback.textContent="";choices.replaceChildren();};
  async function perform(fn) {
    if (field.disabled) return;
    for (const item of form.elements) item.disabled=true;
    try { await fn(); }
    catch (error) { feedback.textContent=error.message; }
    finally { for (const item of form.elements) item.disabled=false; }
  }
  async function choose(item, mode) {
    if (!form.isConnected) return;
    if (mode==="open") {
      location.hash=researchURL(item.symbol);
      return;
    }
    feedback.textContent="正在加入观察池…";
    const existing=(await api("/api/watchlist")).find(w=>w.symbol===item.symbol);
    if (!form.isConnected) return;
    const saved = existing || await api("/api/watchlist",{method:"POST",body:{symbol:item.symbol,
      name:item.name && item.name!==item.symbol ? item.name : undefined}});
    if (!form.isConnected) return;
    if (mode==="start") beginResearch(book,saved.symbol);
    else onObserve(saved.symbol);
  }
  function submit(event) {
    event.preventDefault();
    const query=field.value.trim();
    const mode=event.submitter?.value || "start";
    if (!query) return field.focus();
    perform(async()=>{
      choices.replaceChildren();
      feedback.textContent="正在查找证券…";
      const {items}=await api("/api/stock-lookup",{params:{q:query}});
      if (!items.length) { feedback.textContent="没有匹配结果，请输入六位代码或完整证券代码。"; return; }
      if (items.length===1 && (!items[0].unverified || mode==="open") && (/^\d{6}(?:\.[a-z]+)?$/i.test(query) || items[0].name===query ||
          items[0].symbol===query.toUpperCase())) return choose(items[0],mode);
      feedback.textContent="请选择要"+({start:"加入并研究",observe:"观察",open:"查看"})[mode]+"的证券";
      choices.replaceChildren(...items.map(item=>el("button",{type:"button",class:"btn btn-sm",
        onclick:()=>perform(()=>choose(item,mode))},item.unverified ? item.symbol+" · 名称未核实" : item.name+" · "+item.symbol)));
    });
  }
  return form;
}

const preference = {candidate:"优先研究本股",alternative:"优先替代资产",cash:"保留现金",unresolved:"资金优势待证"};
export function status(item) {
  if (!item?.result_id) return "待首研";
  if (!item.active) return item.adopted_id===item.result_id ? "已停用" : "待采纳";
  if (item.adopted_id !== item.result_id) return "新判断";
  return item.notice ? "待复核" : "跟踪中";
}

export function journeyBoard(api,book,rows,root) {
  const panel=el("section",{class:"journey-board","aria-label":"研究进展"});
  let sequence=0;
  async function update() {
    const request=++sequence;
    try {
      const {items}=await api("/api/research/journey",{params:{book_id:book}});
      if (sequence!==request || !panel.isConnected) return;
      const names=new Map(rows.map(r=>[r.symbol,r.name]));
      const bySymbol=new Map(items.map(item=>[item.symbol,item]));
      for (const tag of root.querySelectorAll("[data-journey-symbol]")) {
        tag.textContent=status(bySymbol.get(tag.dataset.journeySymbol));
      }
      const ready=items.filter(i=>i.result_id && names.has(i.symbol));
      const changed=ready.filter(i=>i.active && (i.notice || i.adopted_id!==i.result_id));
      const awaiting=ready.filter(i=>status(i)==="待采纳");
      const focus=[...changed,...awaiting];
      const title=el("div",{class:"journey-title"},el("h2",{},"今日关注"),
        el("span",{},changed.length+" 待复核　"+awaiting.length+" 待采纳　"+ready.filter(i=>i.active && i.adopted_id===i.result_id).length+" 跟踪中"));
      const task=i=>el("a",{class:"journey-task",href:researchURL(i.symbol),
          title:i.notice || i.headline},
        el("strong",{},names.get(i.symbol)),el("span",{},i.notice || i.headline),el("b",{},status(i)+" →"));
      const compare=el("details",{class:"journey-compare"},el("summary",{},"对照资金选择 · "+ready.length+" 只"),
        el("p",{},"各股估值假设可能不同。对照改变判断的条件，不按情景收益率排名。"),
        ready.map(i=>el("a",{class:"journey-task",href:researchURL(i.symbol)},
          el("strong",{},names.get(i.symbol)),el("span",{},i.signal || i.next_check || i.headline),
          el("b",{},preference[i.preferred] || "待核"))));
      panel.replaceChildren(title,...focus.slice(0,3).map(task),
        ...(focus.length>3 ? [el("details",{},el("summary",{},"其余 "+(focus.length-3)+" 项"),focus.slice(3).map(task))] : []),
        ...(ready.length>1 ? [compare] : []));
      panel.hidden=!ready.length || (ready.length===1 && status(ready[0])==="已停用");
    } catch {
      if (sequence===request) { panel.hidden=false; panel.textContent="暂时无法读取研究进展，可打开个股核对。"; }
    }
  }
  const controller=new AbortController();
  function refresh() {
    if (!panel.isConnected) return controller.abort();
    update();
  }
  for (const event of ["holding-updated","journey-changed","focus"]) {
    window.addEventListener(event,refresh,{signal:controller.signal});
  }
  const timer=setInterval(()=>{
    if (!panel.isConnected) controller.abort();
    else if (!document.hidden) update();
  },60000);
  controller.signal.addEventListener("abort",()=>clearInterval(timer),{once:true});
  queueMicrotask(refresh);
  return panel;
}

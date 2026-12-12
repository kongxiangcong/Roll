"""Append-only daily observations and weekly reviews. No order or plan writes."""
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import os
import re

import httpx

from roll.market.calendar import extended_sessions, is_session, lookback_sessions
from roll.v3.account import AccountLedger
from roll.v3.conditional_rules import ObservationRules, observe_conditions
from roll.v3.holding_evaluation import evaluate
from roll.v3.market import LIVE_RUN, _SCHEMA as MARKET_SCHEMA, _current_versions, utc_timestamp
from roll.v3.market_sources import TENCENT_KLINE
from roll.v3.plan import PlanLedger
from roll.v3.plan_display import decision_display
from roll.v3.public_evidence import acquire_evidence
from roll.v3.public_research import PublicResearchProvider
from roll.v3.research import ResearchDossiers
from roll.v3.research_result_store import visible_results
from roll.v3.storage import database, ensure_schema, instant, json_text, session_time, timestamp
from roll.v3.watchlist import normalize_symbol


_SCHEMA = """
CREATE TABLE IF NOT EXISTS holding_review (
    review_id TEXT PRIMARY KEY, book TEXT NOT NULL, symbol TEXT NOT NULL, period TEXT NOT NULL,
    anchor TEXT NOT NULL, as_of TEXT NOT NULL, digest TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS holding_review_by_day ON holding_review(book,symbol,period,anchor,as_of)
"""


def _last(db, scope, period, anchor=None):
    row = db.execute("""SELECT * FROM holding_review WHERE book=? AND symbol=? AND period=?
        AND (? IS NULL OR anchor=?) ORDER BY as_of DESC,rowid DESC LIMIT 1""",
        (*scope, period, anchor, anchor)).fetchone()
    return json.loads(row["payload"]) if row else None


def read_reviews(service, symbol, *, book_id="real"):
    scope = book_id, normalize_symbol(symbol)
    with database(service.data_dir) as db:
        ensure_schema(db, _SCHEMA)
        return {p: _last(db, scope, p) for p in ("daily", "weekly", "rules")}


def _append(db, scope, period, anchor, now, value):
    encoded = json_text(value)
    digest = sha256(encoded.encode()).hexdigest()
    previous = db.execute("""SELECT * FROM holding_review WHERE book=? AND symbol=? AND period=?
        AND anchor=? ORDER BY as_of DESC,rowid DESC LIMIT 1""", (*scope, period, anchor)).fetchone()
    if previous and previous["as_of"] > utc_timestamp(now):
        raise ValueError("已有更晚的复盘记录，请核对运行时间后重试")
    if previous and previous["digest"] == digest:
        return json.loads(previous["payload"])
    before = previous["review_id"] if previous else None
    key = sha256(json_text([scope, period, anchor, before, digest]).encode()).hexdigest()
    if period != "rules":
        value = dict(value, review_id=key, previous_id=before, as_of=timestamp(now))
    db.execute("INSERT INTO holding_review VALUES (?,?,?,?,?,?,?,?)",
               (key, *scope, period, anchor, utc_timestamp(now), digest, json_text(value)))
    return value


def _price(value):
    try:
        n = Decimal(str(value))
    except (ValueError, TypeError, InvalidOperation):
        return None
    return n if n.is_finite() and 0 < n < Decimal("1e18") else None


def _bars(db, symbol, day, now, extension):
    """Keep every conflicting usable source. No stale daily mark in place of a final close."""
    dates = lookback_sessions(day, 6, extension)
    bars = []
    for d in dates:
        rows = db.execute("""SELECT * FROM observation WHERE series='daily_bar' AND
            symbol=? AND trade_date=? AND item_id='' ORDER BY seq""", (symbol, d))
        current = _current_versions(rows, {"use_mode": LIVE_RUN}, utc_timestamp(now))
        sources = [r for _, r in current.values() if not r["withdrawn"] and
                   (r["quality"] == "usable" or json.loads(r["payload"]).get("trading_status") == "suspended")]
        prices = [json.loads(r["payload"]) for r in sources]
        bar = dict(trade_date=d, final=False, sources=[dict(source=r["source"], seq=r["seq"],
                   received_at=r["received_at"], source_ref=r["source_ref"]) for r in sources])
        if not prices:
            bars.append(bar)
            continue
        for key in ("open", "high", "low", "close"):
            values = {_price(p.get(key)) for p in prices}
            bar[key] = str(values.pop()) if len(values) == 1 and None not in values else None
        statuses = {p.get("trading_status") for p in prices}
        bar["trading_status"] = statuses.pop() if len(statuses) == 1 else "unknown"
        bar["final"] = bool(now >= session_time(d, 15) and bar["close"]
                            and bar["trading_status"] == "trading"
                            and all(p.get("final", True) is True and instant(r["received_at"]) >= session_time(d, 15)
                                    for p, r in zip(prices, sources)))
        bar["basis_changed"] = any(p.get("adjusted") or p.get("basis_changed") or
            (_price(p.get("pre_close")) and _price(p.get("prior_close"))
             and _price(p["pre_close"]) != _price(p["prior_close"])) for p in prices)
        if len(prices) == 1 and not bar["final"] and bar["trading_status"] == "trading" and not bar["basis_changed"]:
            bar["provisional"] = True
        volumes = set()
        for r, p in zip(sources, prices):
            unit = json.loads(r["unit"]).get("volume") or p.get("volume_unit")
            scale = {"股": 1, "share": 1, "shares": 1, "手": 100}.get(unit)
            value = _price(p.get("volume"))
            if value and scale:
                volumes.add(value * scale)
            elif p.get("volume") is not None:
                volumes.clear()
                break
        bar.update(volume=[str(v) for v in sorted(volumes)], volume_unit="股")
        bars.append(bar)
    return bars


def _public_prices(service, symbol, bars, now):
    """Fill absent days for observation only. The endpoint's raw day series uses board lots."""
    if (not bars or now < session_time(bars[-1]["trade_date"], 15, 5)
            or all(b["sources"] and not b.get("provisional") for b in bars)):
        return
    ticker = symbol[-2:].lower() + symbol[:6]
    start, end = bars[0]["trade_date"], bars[-1]["trade_date"]
    with httpx.Client(transport=service.provider.transport, timeout=8, follow_redirects=False) as client:
        response = client.get(TENCENT_KLINE, params={"param": f"{ticker},day,{start},{end},10,"})
        response.raise_for_status()
        rows = response.json()["data"][ticker]["day"]
    if len({r[0] for r in rows}) != len(rows):
        raise ValueError("日线日期重复")
    by_day = {row[0]: row for row in rows}
    for bar in bars:
        if (bar["sources"] and not bar.get("provisional")) or bar["trade_date"] not in by_day:
            continue
        _, opening, close, high, low, volume = by_day[bar["trade_date"]][:6]
        if (all(_price(x) for x in (opening, close, high, low, volume))
                and _price(low) <= min(_price(close), _price(opening))
                and max(_price(close), _price(opening)) <= _price(high)):
            if bar.pop("provisional", False):
                bar["replaced_provisional"] = dict(close=bar["close"], sources=bar["sources"])
            bar.update(open=opening, close=close, high=high, low=low, volume=volume,
                       volume_unit="手", final=True, trading_status="trading",
                       sources=[{"source": "tencent", "source_ref": TENCENT_KLINE}])


def _disclosures(service, symbol, now, previous, fetch):
    last = (previous or {}).get("disclosure") or {}
    day = str(now.date())
    if not fetch:
        if last.get("checked_on") == day:
            return last
        return dict(status="unchecked", checked_on=None, covered_through=last.get("covered_through"), items=[])
    start = last.get("covered_through") or str(now.date() - timedelta(days=7))
    try:
        found = acquire_evidence(service.data_dir, symbol=symbol, as_of=now, clock=service.clock,
                                 catalog_only=True, start=start, transport=service.provider.transport)
    except (ValueError, httpx.HTTPError, OSError):
        found = dict(status="fetch_failed", documents=[])
    items = [{k: doc.get(k) for k in ("document_id", "revision", "title", "url", "available_at")}
             for doc in found["documents"]]
    if last.get("checked_on") == day:
        items = list({(i["document_id"], json_text(i["revision"])): i for i in last.get("items", []) + items}.values())
    return dict(status=found["status"], checked_on=day, items=items,
                covered_through=day if found["status"] in {"obtained", "empty"} else last.get("covered_through"))


def _reconcile(data_dir, db, scope, day, now):
    book, symbol = scope
    ledger = PlanLedger(data_dir, db=db)
    opening = min(now, session_time(day, 9, 30))
    plans = [p for p in ledger.revisions(book, day, as_of=opening) if p["symbol"] == symbol]
    p = plans[-1] if plans else None
    if p and (p.get("confirmation_status") == "PREVIEW" or instant(p["valid_until"]) <= opening
              or p["action"] == "BUY" and p.get("confirmation_status") != "CONFIRMED"
              or db.execute("""SELECT 1 FROM commitment_event WHERE plan_id=? AND kind='release'
                               AND effective_at<=? AND known_at<=?""",
                            (p["plan_id"], utc_timestamp(opening), utc_timestamp(opening))).fetchone()):
        p = None
    plan = {k: p.get(k) for k in ("plan_id", "session", "action", "quantity", "published_at", "valid_until")} if p else None
    if plan:
        plan["summary"] = decision_display(p)["summary"]
    fills = AccountLedger(data_dir, db=db).effective_fills(book, as_of=now)
    today = [f for f in fills if f["payload"]["symbol"] == symbol and str(instant(f["effective_at"]).date()) == day]
    linked = [f for f in today if p and f["plan_id"] == p["plan_id"] and f["payload"]["side"] == p["action"]]
    filled = sum(f["payload"]["quantity"] for f in linked) if linked else None
    orders = [o for row, _ in ledger._reservation_balances(book, now, now) if row["symbol"] == symbol
              for o in row["orders"] if o["status"] == "pending" and o["remaining_quantity"]]
    if p is None:
        status = "no_plan"
    elif p["action"] not in {"BUY", "SELL"}:
        status = "no_action"
    elif filled is None:
        status = "unreported"
    else:
        status = "partial" if filled < p["quantity"] else "matched" if filled == p["quantity"] else "excess"
    return plan, dict(status=status, filled_quantity=filled, pending_orders=orders,
                      unlinked=len(today) - len(linked),
                      fills=[dict(event_id=f["event_id"], plan_id=f["plan_id"], effective_at=f["effective_at"],
                                  **{k: f["payload"].get(k) for k in ("side", "price", "quantity", "fee")}) for f in today])


def _research(db, data_dir, symbol, now):
    base = dict(target_id=symbol, target_type="stock", purpose=LIVE_RUN, scenario_id="stock_initial")
    result = next((json.loads(r[0]) for r in visible_results(db, base, utc_timestamp(now))
                   if instant(json.loads(r[0])["delivered_at"]) <= now), None)
    doc = ResearchDossiers(data_dir).effective_version(symbol, now, db=db) or {}
    current = bool(doc and (not doc.get("valid_until") or instant(doc["valid_until"]) > now))
    payload = (result or {}).get("payload") or {}
    hypotheses = payload.get("hypotheses") or []
    assessment = payload.get("assessment") or {}
    return dict(result_id=(result or {}).get("result_id"), headline=payload.get("headline"),
                capital_argument=payload.get("capital_argument"), review=payload.get("review"),
                stance=assessment.get("stance"), decision_change=assessment.get("decision_change"),
                thesis_status=doc.get("thesis_status") if current else None,
                dossier_version=doc.get("version"), gate=doc.get("fundamental_gate") if current else None,
                focus=assessment.get("next_check") or next(
                    (h.get("proposition") for h in hypotheses if h.get("status") != "supported"), None),
                counter=assessment.get("thesis_breaker") or assessment.get("counterargument") or next(
                    (h.get("counter_evidence_condition") for h in hypotheses), None))


def _daily(service, db, scope, now, rules, bars, disclosure, extension, errors):
    book, symbol = scope
    day = str(now.date())
    bar = bars[-1] if bars else {}
    market = dict(bar)
    plan, execution = _reconcile(service.data_dir, db, scope, day, now)
    research = _research(db, service.data_dir, symbol, now)
    limits = list(errors)
    closed = not is_session(now.date(), extension) or bar.get("trading_status") == "suspended"
    if not closed and not bar.get("final"):
        limits.append("当日最终收盘未核实，不沿用旧价")
    if any(s.get("source_ref") == TENCENT_KLINE and not s.get("seq") for s in bar.get("sources", [])):
        limits.append("腾讯未复权日线仅供研究观察，未独立交叉核验，不用于发布计划")
    if disclosure["status"] not in {"obtained", "empty"}:
        limits.append("公告目录覆盖未核实，不能认定没有新增风险")
    if disclosure["items"]:
        limits.append("公告目录命中，需对照原件及更正关系后再评估影响")
    if execution["pending_orders"] or execution["status"] == "partial":
        limits.append("外部委托或部分成交待核对，不重复调整")
    if execution["unlinked"]:
        limits.append("有未匹配事前计划的成交，不能推断为本次策略业绩")
    if execution["filled_quantity"] is None and plan and plan["action"] in {"BUY", "SELL"}:
        limits.append("尚无对应成交回报，不按零成交统计")
    observation = None
    if rules and not closed:
        dates = lookback_sessions(day, 2, extension)
        before = _last(db, scope, "daily", dates[0]) if len(dates) == 2 else None
        state = ((before or {}).get("observation") or {}).get("state")
        if state and state.get("rules_hash") != ObservationRules.model_validate(rules).fingerprint:
            state = None
            limits.append("观察条款已变更，旧事件轮次不沿用")
        # A review does not confer risk clearance and cannot activate a trading plan.
        risk = True if research["thesis_status"] == "broken" or research["gate"] == "fail" else None
        observation = observe_conditions(bars, rules, state=state, risk=risk, calendar_extension=extension)
        limits.extend(observation["limitations"])
    status = "closed" if closed else "complete" if bar.get("final") else "pending"
    headline = ("休市或停牌，仅核对公告与未决事项" if closed else
                f"{day} 收盘 {bar['close']} 元" if bar.get("final") else "最终行情待核，未形成收盘信号")
    summary = "未找到开盘前生效的计划" if not plan else "开盘前记录为" + plan["summary"]
    if research.get("decision_change"):
        summary = f"上次研究判断，{research['decision_change']}。{summary}"
    if execution["filled_quantity"] is not None:
        summary += f"。已核对该计划成交 {execution['filled_quantity']} 股"
    if observation:
        labels = {"R0": "复核重大风险", "R1": "暂停旧方案并重审持有前提", "R2": "评估降低持股上限",
                  "R3": "评估减持一步", "R4": "放量突破", "R5": "回踩收复", "R6": "突破后回踩确认",
                  "R7": "量价条件未触发调整"}
        rule = "R0" if observation["rule"] == "R0" else observation.get("technical_rule")
        summary += "。仅作观察，" + labels.get(rule, "量价条件待核") + "，不生成交易计划"
    next_step = ("先核对委托和实际成交回报" if execution["pending_orders"] or execution["status"] == "partial"
                 else "核对新增公告原文和更正" if disclosure["items"] else
                 "等最终行情后再核对" if status == "pending" else research["focus"] or "下次盘后检查事件与持有前提")
    return dict(status=status, trade_date=day, headline=headline, summary=summary, next_step=next_step,
                observation=observation, market=market, evidence_bars=bars, disclosure=disclosure,
                plan=plan, execution=execution, research=research, limitations=list(dict.fromkeys(limits)),
                deviations=dict(market="按事前命题到期核验", execution=execution["status"],
                                strategy="未验证，不推断策略优势", fundamental=research.get("thesis_status"),
                                data=status))


def _weekly(db, scope, now, monday, extension, research):
    days = []
    missing = []
    for n in range(5):
        d = monday + timedelta(days=n)
        if d > now.date() or not is_session(d, extension):
            continue
        daily = _last(db, scope, "daily", str(d))
        if not daily or daily["status"] == "pending":
            missing.append(str(d))
        if daily:
            days.append(daily)
    last = days[-1] if days else {}
    # A weekend recheck can be newer than Friday's last trading session.
    research = research if research.get("result_id") else last.get("research") or research
    pending = [d for d in days if d["execution"]["status"] in ("partial", "excess") or d["execution"]["pending_orders"]]
    risk = (research.get("thesis_status") == "broken" or research.get("gate") == "fail"
            or (last.get("observation") or {}).get("technical_rule") == "R1")
    recommendation = "暂停" if risk else "维持"
    unreported = [d["trade_date"] for d in days if d["execution"]["status"] == "unreported"]
    focus = research.get("focus") or "持有理由是否得到新披露支持，最强反证是什么？"
    limits = ["未取得同起点、同现金流与费用的完整影子对照，暂不评价策略净收益"]
    market = dict(last.get("market") or {})
    # A stock price comparison is not the user's account return. Use the prior
    # week's actual close and only a common sequence of final, unadjusted bars.
    bars = [b for b in last.get("evidence_bars", []) if b["trade_date"] >= str(monday)]
    base = next((b for b in reversed(last.get("evidence_bars", [])) if b["trade_date"] < str(monday)), None)
    if base and bars and all(b.get("final") and not b.get("basis_changed") for b in [base, *bars]):
        first, final = Decimal(base["close"]), Decimal(bars[-1]["close"])
        market.update(start_date=base["trade_date"], end_date=bars[-1]["trade_date"],
                      price_return=float(final / first - 1))
    else:
        market["price_return"] = None
    summary = research.get("decision_change") or research.get("headline") or "尚无可核研究结论"
    summary += f"。{recommendation}原观察范围，不自动修改参数"
    if market["price_return"] is not None:
        summary += f"。截至 {market['end_date']}，标的本周价格收益 {market['price_return']:+.2%}，未计分红"
    if research.get("counter"):
        summary += "。需反查" + research["counter"]
    if missing:
        limits.append("日记录未齐，不从周线倒推每天的信号")
    if unreported:
        limits.append("未回报不等于未成交，不推定执行收益")
    if pending:
        limits.append("委托或成交偏差待核对")
    if any(d["disclosure"]["status"] not in {"obtained", "empty"} for d in days):
        limits.append("本周公告覆盖不完整")
    return dict(trade_date=last.get("trade_date") or str(now.date()), status="pending" if missing else "complete" if days else "closed",
                headline=f"本周已记录 {len(days)} 个交易日，{len(missing)} 日待核",
                summary=summary,
                recommendation=recommendation, focus=focus, next_step="先核对成交与未决委托" if pending else focus,
                missing_days=missing, days=[{k: d.get(k) for k in ("trade_date", "status", "review_id", "headline",
                                                                 "plan", "execution", "observation")} for d in days],
                limitations=limits, research=research, disclosure=last.get("disclosure"), market=market,
                observation=last.get("observation"), plan=last.get("plan"), execution=last.get("execution"),
                deviations=dict(market="长周期结果按到期日核实", execution={"unreported": unreported},
                                strategy="未成熟", fundamental=research.get("thesis_status"), data=missing))


def review(service, symbol, *, book_id="real", period="daily", refresh=False, rules=None, guard=None):
    if period not in ("daily", "weekly"):
        raise ValueError("复盘周期须为 daily 或 weekly")
    symbol = normalize_symbol(symbol)
    scope = book_id, symbol
    now = instant(service.clock())
    day = str(now.date())
    monday = now.date() - timedelta(days=now.weekday())
    with service.database() as db:
        ensure_schema(db, MARKET_SCHEMA)
        ensure_schema(db, _SCHEMA)
        extension = extended_sessions(db)
        prior = _last(db, scope, "daily")
        bars = _bars(db, symbol, day, now, extension) if is_session(now.date(), extension) else []
    if period == "weekly" and ((bars and (prior or {}).get("trade_date") != day) or rules is not None):
        review(service, symbol, book_id=book_id, period="daily", refresh=refresh, rules=rules, guard=guard)
        now = instant(service.clock())
    errors = []
    if period == "daily":
        configured = ObservationRules.model_validate(rules).model_dump(mode="json") if rules else None
        # The observation-only free series is never inserted into production quotes.
        cached = {b["trade_date"]: b for b in (prior or {}).get("evidence_bars", [])
                  if any(s.get("source_ref") == TENCENT_KLINE and not s.get("seq") for s in b["sources"])}
        bars = [cached.get(b["trade_date"], b) if (not b["sources"] or b.get("provisional")) else b for b in bars]
        fetch = refresh and isinstance(service.provider, PublicResearchProvider) and os.environ.get("ROLL_ENV") != "test"
        disclosure = _disclosures(service, symbol, now, prior, fetch)
        if fetch and re.fullmatch(r"(?:6\d{5}\.SH|[03]\d{5}\.SZ)", symbol):
            try:
                _public_prices(service, symbol, bars, now)
            except (ValueError, KeyError, IndexError, TypeError, OSError, httpx.HTTPError):
                errors.append("免费日线补查未完成，保留本地已核数据")
        now = instant(service.clock())
    if day != str(now.date()):
        raise ValueError("复盘期间发生跨日，须重新核实交易日")
    with service.database(write=True) as db:
        if guard:
            guard(db, scope)
        if period == "daily":
            if rules is not None:
                _append(db, scope, "rules", "current", now, configured)
            active = _last(db, scope, "rules")
            report = _daily(service, db, scope, now, active, bars, disclosure, extension, errors)
        else:
            report = _weekly(db, scope, now, monday, extension, _research(db, service.data_dir, symbol, now))
        if guard:
            guard(db, scope, report)
        report["evaluation"] = evaluate(db, symbol, now, record=True)
        report["deviations"]["market"] = report["evaluation"]["summary"]
        report.update(book_id=book_id, symbol=symbol, period=period, week_start=str(monday))
        return _append(db, scope, period, day if period == "daily" else str(monday), now, report)

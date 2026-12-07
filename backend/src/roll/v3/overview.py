"""Aggregated daily overview and non-blocking market sync for the Roll workbench."""
from datetime import date, time, timedelta
from decimal import Decimal, InvalidOperation
from itertools import groupby
import json
import math

from roll.market.calendar import extended_sessions, is_session, latest_session, lookback_sessions
from roll.v3.etf_observations import ETF_SELECTION_RULES
from roll.v3.account import DEFAULT_BOOK_ROLES, AccountLedger
from roll.v3.market import DEFAULT_SOURCE_PRIORITY, LIVE_RUN, _SCHEMA as MARKET_SCHEMA, _choose, _visible_at, utc_timestamp
from roll.v3.native_sync import NativeSyncRunner
from roll.v3.market_sources import INDUSTRY_PROXY, sync_daily_market
from roll.v3.plan import PlanLedger
from roll.v3.research import ResearchDossiers
from roll.v3.review import DecisionLedger
from roll.v3.storage import database, ensure_schema, instant
from roll.v3.strategy import StrategyRegistry
from roll.v3.decision_controls import exit_targets
from roll.v3.watchlist import display_name, list_watchlist


BENCHMARK_SYMBOL = "000300.SH"


def _dec(value):
    if value is None:
        return None
    try:
        num = Decimal(str(value))
    except InvalidOperation:
        return None
    return num if num.is_finite() else None


def latest_visible_bar(rows, cutoff):
    """Keep the last eligible revision of the session, including a withdrawal."""
    visible = (row for row in rows if (at := _visible_at(row, {"use_mode": LIVE_RUN})) and at <= cutoff)
    row = max(visible, key=lambda item: item["seq"], default=None)
    if not row or row["withdrawn"] or row["quality"] != "usable":
        return None
    return json.loads(row["payload"])


def _latest_bars(db, symbol, *, end, cutoff, limit=70):
    rows = db.execute(
        """SELECT * FROM observation
           WHERE series = 'daily_bar' AND symbol = ? AND trade_date <= ? AND item_id = ''
           ORDER BY trade_date DESC, source, seq""",
        (symbol.upper(), end),
    )
    policy = {"use_mode": LIVE_RUN, "source_priority": DEFAULT_SOURCE_PRIORITY}
    bars = []
    for day, versions in groupby(rows, key=lambda row: row["trade_date"]):
        if symbol == BENCHMARK_SYMBOL:
            payload = latest_visible_bar(versions, cutoff)
        else:
            chosen, _ = _choose(list(versions), policy, cutoff)
            payload = chosen["payload"] if chosen else None
        if not payload or payload.get("trading_status") == "suspended":
            continue
        close = _dec(payload.get("close"))
        if close is None or close <= 0:
            continue
        bars.append({
            "trade_date": day,
            "close": float(close),
            "prior_close": float(_dec(payload.get("pre_close") or payload.get("prior_close")) or 0) or None,
            "volume": float(_dec(payload.get("volume")) or 0) or None,
            "amount": float(_dec(payload.get("amount")) or 0) or None,
        })
        if len(bars) >= limit:
            break
    return bars[::-1]


def _series_metrics(bars):
    if not bars:
        return {
            "trade_date": None, "close": None, "change_pct": None,
            "return_5d": None, "return_20d": None, "return_60d": None,
            "volatility_20d": None, "max_drawdown_60d": None, "trend_state": "unknown",
        }
    closes = [row["close"] for row in bars]
    last = bars[-1]
    prev = last["prior_close"] or (closes[-2] if len(closes) >= 2 else None)
    change_pct = (last["close"] - prev) / prev if prev and prev > 0 else None

    def span_return(days):
        if len(closes) <= days:
            return None
        base = closes[-1 - days]
        return (closes[-1] - base) / base if base > 0 else None

    vol_20d = None
    if len(closes) >= 21:
        rets = [(closes[i] - closes[i - 1]) / closes[i - 1] for i in range(len(closes) - 20, len(closes)) if closes[i - 1] > 0]
        if len(rets) >= 2:
            mean = sum(rets) / len(rets)
            var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
            vol_20d = math.sqrt(var) * math.sqrt(252)

    mdd_60d = None
    window = closes[-60:]
    if len(window) == 60:
        peak = window[0]
        worst = 0.0
        for price in window:
            if price > peak:
                peak = price
            elif peak > 0:
                drop = (peak - price) / peak
                if drop > worst:
                    worst = drop
        mdd_60d = worst

    trend_state = "unknown"
    if len(closes) >= 20:
        ma20 = sum(closes[-20:]) / 20
        if len(closes) >= 60:
            ma60 = sum(closes[-60:]) / 60
            if closes[-1] > ma20 and ma20 > ma60:
                trend_state = "uptrend"
            elif closes[-1] < ma20 and ma20 < ma60:
                trend_state = "downtrend"
            else:
                trend_state = "range"
        else:
            trend_state = "uptrend" if closes[-1] > ma20 else "downtrend"

    return {
        "trade_date": last["trade_date"],
        "close": round(last["close"], 4),
        "change_pct": change_pct,
        "return_5d": span_return(5),
        "return_20d": span_return(20),
        "return_60d": span_return(60),
        "volatility_20d": vol_20d,
        "max_drawdown_60d": mdd_60d,
        "trend_state": trend_state,
    }


def _plain_plan_summary(plan):
    if not plan:
        return None
    action = plan.get("action")
    reasons = plan.get("reasons") or {}
    p0, p1, p2, p3 = reasons.get("P0", []), reasons.get("P1", []), reasons.get("P2", []), reasons.get("P3", [])
    if any("SUSPENDED" in code or "CLOSE_UNAVAILABLE" in code for code in p0):
        return "行情或交易状态受限"
    if any("RISK_BUDGET_MISSING" in code for code in p1):
        return "待配置风险预算"
    if any("LIMIT" in code or "CASH_RESERVE" in code for code in p1):
        return "触及资金或仓位上限"
    if any("THESIS_BROKEN" in code or "FUNDAMENTAL_FAIL" in code or "TRIGGER_FIRED" in code for code in p2):
        return "投资逻辑或门禁受阻"
    if any("DOSSIER_MISSING" in code or "DOSSIER_EXPIRED" in code for code in p2):
        return "待更新个股研究结论"
    if any("THESIS_WATCH" in code or "FUNDAMENTAL_UNKNOWN" in code for code in p2):
        return "当前维持观察状态"
    if any("STRATEGY_NOT_ADMITTED" in code or "NO_FEASIBLE_STRATEGY" in code for code in p3):
        return "策略尚在观察期"
    if action == "BUY":
        return f"计划买入 {plan.get('quantity', 0)} 股"
    if action == "SELL":
        return f"计划卖出 {plan.get('quantity', 0)} 股"
    if action == "HOLD":
        return "维持现有持仓"
    return "暂无主动交易动作"


def _read_account(data_dir, book_id, cutoff):
    try:
        return AccountLedger(data_dir).snapshot(book_id, as_of=cutoff)
    except ValueError:
        return None


def _pool_members(data_dir, account):
    saved = list_watchlist(data_dir)
    names = {item["symbol"]: item["name"] for item in saved}
    held = sorted({lot.symbol for lot in account.lots} | {r.symbol for r in account.receivables}) if account else []
    return names, list(dict.fromkeys([*names, *held]))


def tracked_symbols(data_dir, *, book_id="real", as_of=None):
    """Return the watchlist and symbols represented in the visible account."""
    _, symbols = _pool_members(data_dir, _read_account(data_dir, book_id, instant(as_of)))
    return symbols


def _market_metrics(db, symbols, *, end, cutoff):
    result = {}
    for symbol in symbols:
        bars = _latest_bars(db, symbol, end=end, cutoff=cutoff)
        result[symbol] = {**_series_metrics(bars), "closes": {bar["trade_date"]: bar["close"] for bar in bars}}
    return result


def _industry_comparisons(db, symbols, day, cutoff):
    from roll.v3.industry import _active_industries, _close, _visible_bars, _price_unit
    from roll.v3.industry_sources import CLASSIFICATION

    if not symbols or not day:
        return {s: dict(symbol=None, name=None, relative=None, gap="缺少观察日行情") for s in symbols}
    identities = {row["symbol"]: row["payload"] for row in _active_industries(db, day, cutoff)
                  if row["payload"]["classification"] == CLASSIFICATION}
    dates = lookback_sessions(day, 21, extended_sessions(db))
    bars = _visible_bars(db, [*symbols, *identities], dates, cutoff) if dates else {}
    result = {}
    for stock in symbols:
        versions = db.execute("""SELECT * FROM observation WHERE series='industry_membership'
                              AND symbol=? AND trade_date<=? ORDER BY trade_date,item_id,source,seq""", (stock, day))
        indices = set()
        for _, group in groupby(versions, lambda r: (r["trade_date"], r["item_id"])):
            row, _ = _choose(list(group), {"use_mode": LIVE_RUN, "source_priority": DEFAULT_SOURCE_PRIORITY}, cutoff)
            if row and row["source_ref"]:
                payload = row["payload"]
                index = payload.get("index_symbol")
                if (index in identities and payload.get("classification", CLASSIFICATION) == CLASSIFICATION
                        and payload.get("level", 1) == 1 and payload.get("effective_start")
                        and "effective_end" in payload
                        and payload["effective_start"] <= day <= (payload["effective_end"] or day)):
                    indices.add(index)
        if len(indices) != 1:
            result[stock] = dict(symbol=None, name=None, relative=None,
                                 gap="一级行业归属冲突" if indices else "缺少有效一级行业归属")
            continue
        index = indices.pop()
        relative = None
        if len(dates) == 21 and dates[-1] == day and dates[0] >= identities[index]["effective_start"]:
            def span_return(symbol):
                window = [bars[symbol].get(d) for d in dates]
                closes = [_close(row) for row in window]
                if None not in closes and len({_price_unit(row["unit"]) for row in window}) == 1:
                    return closes[-1] / closes[0] - 1
                return None

            stock_return, index_return = span_return(stock), span_return(index)
            if stock_return is not None and index_return is not None:
                relative = float(stock_return - index_return)
        result[stock] = dict(symbol=index, name=identities[index]["name"], relative=relative,
                             gap="缺少同期21个交易日可比行情" if relative is None else None)
    return result


def market_trade_dates(data_dir, *, as_of=None):
    clock = instant(as_of)
    with database(data_dir) as db:
        ensure_schema(db, MARKET_SCHEMA)
        last_closed, _ = latest_session(db, clock.date() - timedelta(days=clock.time() < time(15)))
        extension = extended_sessions(db)
        cutoff = utc_timestamp(clock)
        rows = db.execute(
            """SELECT * FROM observation
               WHERE trade_date <= ? AND received_at <= ?
                 AND series IN ('daily_bar', 'etf_shares', 'etf_nav')
                 AND (series != 'daily_bar' OR item_id = '')
               ORDER BY trade_date DESC, series, symbol""",
            (last_closed.isoformat(), cutoff),
        )
        policy = {"use_mode": LIVE_RUN, "selection_rules_version": ETF_SELECTION_RULES,
                  "source_priority": DEFAULT_SOURCE_PRIORITY}
        latest = next((day for (day, _, _), versions in groupby(
            rows, key=lambda row: (row["trade_date"], row["series"], row["symbol"]),
        ) if is_session(date.fromisoformat(day), extension) and _choose(list(versions), policy, cutoff)[0]), None)
    return {"latest_trade_date": latest, "last_closed_trade_date": last_closed.isoformat()}


def _account_summary(account_snap, book_id, cutoff, watch_map, symbol_metrics):
    holdings_by_symbol = {}
    lots_view = []
    receivables_view = []
    holdings_value = 0.0
    receivables_value = 0.0
    total_cost = 0.0
    has_full_cost = True
    if account_snap is not None:
        for lot in account_snap.lots:
            holdings_by_symbol[lot.symbol] = holdings_by_symbol.get(lot.symbol, 0) + lot.quantity
            price = (symbol_metrics.get(lot.symbol) or {}).get("close")
            mv = price * lot.quantity if price is not None else None
            if mv is not None:
                holdings_value += mv
            cost_val = float(lot.cost) if lot.cost is not None else None
            if cost_val is not None:
                total_cost += cost_val
            else:
                has_full_cost = False
            lots_view.append({
                "symbol": lot.symbol,
                "name": display_name(lot.symbol, watch_map.get(lot.symbol)),
                "quantity": lot.quantity, "tracking_status": "跟踪持仓" if lot.symbol in watch_map else "非跟踪持仓",
                "acquired_on": lot.acquired_on,
                "sellable_quantity": lot.sellable_quantity(cutoff.date()),
                "cost": cost_val,
                "market_value": round(mv, 2) if mv is not None else None,
            })
        for rec in account_snap.receivables:
            val = float(rec.amount)
            if rec.quantity:
                price = (symbol_metrics.get(rec.symbol) or {}).get("close")
                if price is not None:
                    val += price * rec.quantity
            receivables_value += val
            receivables_view.append({
                "symbol": rec.symbol,
                "name": display_name(rec.symbol, watch_map.get(rec.symbol)),
                "kind": rec.kind,
                "amount": float(rec.amount),
                "quantity": rec.quantity,
                "due_date": rec.due_date,
            })
        cash = float(account_snap.cash)
        available_cash = float(account_snap.available_cash) if account_snap.available_cash is not None else None
        total_nav = cash + holdings_value + receivables_value
        position_ratio = holdings_value / total_nav if total_nav > 0 else 0.0
        unrealized_pnl = (holdings_value - total_cost) if (holdings_by_symbol and has_full_cost and total_cost > 0) else None
        unrealized_pnl_pct = (unrealized_pnl / total_cost) if unrealized_pnl is not None and total_cost > 0 else None
        budget = account_snap.risk_budget
        account_summary = {
            "initialized": True,
            "book_id": book_id,
            "cash": round(cash, 2),
            "available_cash": round(available_cash, 2) if available_cash is not None else None,
            "holdings_value": round(holdings_value, 2),
            "receivables_value": round(receivables_value, 2),
            "total_nav": round(total_nav, 2),
            "position_ratio": position_ratio,
            "unrealized_pnl": round(unrealized_pnl, 2) if unrealized_pnl is not None else None,
            "unrealized_pnl_pct": unrealized_pnl_pct,
            "risk_budget": {
                "budget_id": budget.budget_id,
                "cash_reserve": float(budget.cash_reserve),
                "max_total_exposure": float(budget.max_total_exposure),
                "max_symbol_exposure": float(budget.max_symbol_exposure),
                "max_industry_exposure": float(budget.max_industry_exposure),
                "expires_at": budget.expires_at,
            } if budget else None,
            "lots": lots_view,
            "receivables": receivables_view,
        }
    else:
        account_summary = {
            "initialized": False, "book_id": book_id, "cash": None, "available_cash": None,
            "holdings_value": 0.0, "receivables_value": 0.0, "total_nav": None, "position_ratio": None,
            "unrealized_pnl": None, "unrealized_pnl_pct": None, "risk_budget": None, "lots": [], "receivables": [],
        }

    return account_summary, holdings_by_symbol


def _watchlist_rows(data_dir, *, book_id, cutoff_iso, watch_map, ordered_symbols, symbol_metrics,
                    position_data, benchmark_metrics, industry_metrics):
    dossiers = ResearchDossiers(data_dir)
    plans = PlanLedger(data_dir)
    registry = StrategyRegistry(data_dir)
    active_plans = plans.active(book_id, release_cutoff=cutoff_iso)
    latest_plan_by_symbol = {}
    for item in active_plans:
        if item["published_at"] <= cutoff_iso:
            latest_plan_by_symbol[item["symbol"]] = item

    watchlist_rows = []
    for symbol in ordered_symbols:
        m = symbol_metrics[symbol]
        shares, pos_ratio = position_data[symbol]
        dossier = dossiers.active(symbol, cutoff_iso)
        effective = dossier or dossiers.effective_version(symbol, cutoff_iso)
        if dossier:
            dossier_view = {
                "status": "active",
                "version": dossier["version"],
                "fundamental_gate": dossier.get("fundamental_gate", "unknown"),
                "thesis_status": dossier.get("thesis_status", "unknown"),
                "hypothesis": dossier.get("hypothesis"),
                "valid_until": dossier.get("valid_until"),
            }
        elif effective:
            dossier_view = {
                "status": "expired",
                "version": effective["version"],
                "fundamental_gate": effective.get("fundamental_gate", "unknown"),
                "thesis_status": effective.get("thesis_status", "unknown"),
                "hypothesis": effective.get("hypothesis"),
                "valid_until": effective.get("valid_until"),
            }
        else:
            dossier_view = {
                "status": "missing", "version": None, "fundamental_gate": "unknown",
                "thesis_status": "unknown", "hypothesis": None, "valid_until": None,
            }

        plan = latest_plan_by_symbol.get(symbol)
        strategies = registry.for_symbol(symbol, cutoff_iso, include_ineligible=True)
        admitted = [s for s in strategies if s["production_eligible"]]
        accepted = [s for s in strategies if s["status"] == "accepted"]
        stock, benchmark = m["closes"], benchmark_metrics["closes"]
        common = sorted(stock.keys() & benchmark.keys())
        rel_bench = None
        if len(common) >= 21:
            start, end = common[-21], common[-1]
            rel_bench = stock[end] / stock[start] - benchmark[end] / benchmark[start]
        watchlist_rows.append({
            "symbol": symbol,
            "name": display_name(symbol, watch_map.get(symbol)),
            "in_watchlist": symbol in watch_map,
            "trade_date": m["trade_date"],
            "close": m["close"],
            "change_pct": m["change_pct"],
            "holding_shares": shares,
            "position_ratio": pos_ratio,
            "metrics": {**m, "rel_benchmark_20d": rel_bench, "rel_industry_20d": industry_metrics[symbol]["relative"]},
            "industry": industry_metrics[symbol],
            "dossier": dossier_view,
            "latest_plan": {
                "action": plan["action"],
                "quantity": plan["quantity"],
                "session": plan["session"],
                "summary": _plain_plan_summary(plan),
                "confirmation_status": plan.get("confirmation_status"),
                "current": plan["valid_until"] > cutoff_iso,
            } if plan else None,
            "strategy": {
                "total": len(strategies),
                "admitted": len(admitted),
                "accepted": len(accepted),
                "status": "admitted" if admitted else "accepted" if accepted else ("frozen" if strategies else "none"),
            },
            "probability": None,
        })

    return watchlist_rows


def _position_data(symbols, account_summary, holdings, metrics, *, unavailable=None):
    total_nav = account_summary["total_nav"] or 0
    result = {}
    for symbol in symbols:
        shares = holdings.get(symbol, 0)
        close = metrics[symbol]["close"]
        ratio = shares * close / total_nav if close is not None and total_nav else unavailable
        result[symbol] = (shares, ratio)
    return result


def build_market_watchlist(data_dir, *, book_id="real", trade_date=None, as_of=None):
    now = instant()
    cutoff = instant(as_of) if as_of else now
    cutoff_iso = utc_timestamp(cutoff)
    end = cutoff.date().isoformat()
    account = _read_account(data_dir, book_id, cutoff)
    watch_map, symbols = _pool_members(data_dir, account)
    observed_day = trade_date or market_trade_dates(data_dir, as_of=cutoff)["latest_trade_date"]
    with database(data_dir) as db:
        ensure_schema(db, MARKET_SCHEMA)
        if trade_date:
            day = date.fromisoformat(trade_date)
            last_closed, _ = latest_session(db, cutoff.date() - timedelta(days=cutoff.time() < time(15)))
            if day > last_closed or not is_session(day, extended_sessions(db)):
                raise ValueError("请选择已收盘的交易日")
        market_symbols = tuple(dict.fromkeys([BENCHMARK_SYMBOL, *symbols]))
        current = _market_metrics(db, market_symbols, end=end, cutoff=cutoff_iso)
        metrics = (
            _market_metrics(db, market_symbols, end=trade_date, cutoff=cutoff_iso)
            if trade_date and trade_date != end else current
        )

        from roll.v3.industry import benchmark_closes
        benchmarks = benchmark_closes(db, [str(date.fromisoformat(observed_day) - timedelta(days=120)), observed_day],
                                      cutoff_iso) if observed_day else {}
        comparisons = _industry_comparisons(db, symbols, observed_day, cutoff_iso)

    account_summary, holdings = _account_summary(account, book_id, cutoff, watch_map, current)
    positions = _position_data(symbols, account_summary, holdings, current)
    return {
        "trade_date": observed_day, "benchmarks": benchmarks,
        "watchlist_as_of": utc_timestamp(now),
        "account_as_of": account.effective_at if account else None,
        "book_id": book_id,
        "rows": _watchlist_rows(
            data_dir, book_id=book_id, cutoff_iso=cutoff_iso, watch_map=watch_map, ordered_symbols=symbols,
            symbol_metrics=metrics, position_data=positions, benchmark_metrics=metrics[BENCHMARK_SYMBOL],
            industry_metrics=comparisons,
        ),
    }


def build_overview(data_dir, *, book_id="real", as_of=None, include_watchlist=True):
    cutoff = instant(as_of)
    cutoff_iso = utc_timestamp(cutoff)
    account = _read_account(data_dir, book_id, cutoff)
    watch_map, ordered_symbols = _pool_members(data_dir, account)
    latest_trade_date = market_trade_dates(data_dir, as_of=cutoff)["latest_trade_date"]
    with database(data_dir) as db:
        ensure_schema(db, MARKET_SCHEMA)
        metrics = _market_metrics(
            db, tuple(dict.fromkeys([BENCHMARK_SYMBOL, *ordered_symbols])),
            end=cutoff.date().isoformat(), cutoff=cutoff_iso,
        )
        comparisons = _industry_comparisons(db, ordered_symbols, latest_trade_date, cutoff_iso) if include_watchlist else {}
    account_summary, holdings = _account_summary(account, book_id, cutoff, watch_map, metrics)
    role = AccountLedger(data_dir).baseline_role(book_id)
    account_summary["simulated"] = role if role is not None else DEFAULT_BOOK_ROLES.get(book_id, False)
    if account:
        summary = PlanLedger(data_dir).commitment_summary(book_id, as_of=cutoff, include_confirmed_buys=True)
        account_summary.update({field: summary[field] for field in (
            "cash_available_to_allocate", "remaining_commitment", "broker_frozen_offset", "net_commitment",
            "unpaid_outflows", "reserve_total", "scheduled_outflows", "cash_contributions")})
    watchlist_rows = []
    if include_watchlist:
        positions = _position_data(ordered_symbols, account_summary, holdings, metrics, unavailable=0.0)
        watchlist_rows = _watchlist_rows(
            data_dir, book_id=book_id, cutoff_iso=cutoff_iso, watch_map=watch_map, ordered_symbols=ordered_symbols,
            symbol_metrics=metrics, position_data=positions,
            benchmark_metrics=metrics[BENCHMARK_SYMBOL], industry_metrics=comparisons,
        )

    # Review todos (concise actionable reminders)
    decisions = DecisionLedger(data_dir)
    recent_reviews = decisions.registrations(book_id=book_id, as_of=cutoff_iso)
    todos = []
    latest_review = recent_reviews[-1] if recent_reviews else None
    if latest_review:
        for entry in latest_review["plans"]:
            actual_status = entry["actual"]["status"]
            if entry["shadow"] is None:
                todos.append({
                    "kind": "settle",
                    "symbol": entry["symbol"],
                    "name": display_name(entry["symbol"], watch_map.get(entry["symbol"])),
                    "decision_date": latest_review["decision_date"],
                    "registration_id": latest_review["registration_id"],
                    "label": "待结算影子",
                })
            elif actual_status in ("PENDING", "UNREPORTED"):
                todos.append({
                    "kind": "outcome",
                    "symbol": entry["symbol"],
                    "name": display_name(entry["symbol"], watch_map.get(entry["symbol"])),
                    "decision_date": latest_review["decision_date"],
                    "registration_id": latest_review["registration_id"],
                    "label": "待确认执行",
                })
    if not todos:
        todos.append({
            "kind": "register",
            "symbol": ordered_symbols[0] if ordered_symbols else "600362.SH",
            "name": display_name(ordered_symbols[0], watch_map.get(ordered_symbols[0])) if ordered_symbols else "江西铜业",
            "decision_date": latest_trade_date,
            "registration_id": None,
            "label": "登记今日盘后计划" if account_summary["initialized"] else "待初始化账户",
        })

    targets = exit_targets(data_dir, book_id, cutoff)
    carried = {target["symbol"] for target in targets if target["status"] == "pending"}
    held = {lot.symbol for lot in account.lots} if account else set()
    latest_plans = {p["symbol"]: p for p in PlanLedger(data_dir).active(book_id, release_cutoff=cutoff)
                    if p["symbol"] in held - carried and p["published_at"] <= cutoff_iso}
    invalidated = [{"symbol": p["symbol"], "plan_id": p["plan_id"], "choices": p["comparison"]["holding_exits"]}
                   for p in latest_plans.values() if p.get("comparison", {}).get("holding_exits")]
    return {
        "trade_date": latest_trade_date,
        "as_of": cutoff_iso,
        "market_env": {
            "benchmark": {"symbol": BENCHMARK_SYMBOL, "name": "沪深 300", **metrics[BENCHMARK_SYMBOL]},
            "sentiment": None,
            "broad_etf_flow": None,
        },
        "account_summary": account_summary,
        "confirmed_buys": summary["confirmed_buys"] if account else {},
        "watchlist": watchlist_rows,
        "review_todos": todos[:4],
        "risk_exits": [t for t in targets if t["status"] == "pending"],
        "invalidated_holdings": invalidated,
    }


class MarketSyncRunner(NativeSyncRunner):
    """Non-blocking daily market acquisition."""

    def __init__(self, data_dir, *, sync_fn=sync_daily_market):
        self.data_dir = data_dir
        self._sync_fn = sync_fn
        super().__init__()
        self._state = {
            "status": "idle", "last_synced_at": None, "appended": 0,
            "symbols": [], "error": None,
        }

    def start(self, symbols=None, *, start="2020-01-02", refresh=False, on_complete=None):
        with self._lock:
            if on_complete:
                self._on_complete.append(on_complete)
            if self._state["status"] == "running":
                return dict(self._state)
            chosen = list(dict.fromkeys([
                *(s.upper() for s in (symbols or [item["symbol"] for item in list_watchlist(self.data_dir)])),
                BENCHMARK_SYMBOL,
                INDUSTRY_PROXY,
            ]))
            self._state = {
                "status": "running", "last_synced_at": self._state["last_synced_at"],
                "appended": 0, "symbols": chosen, "error": None,
            }

        def _worker():
            try:
                result = self._sync_fn(self.data_dir, symbols=chosen, start=start, refresh=refresh)
                final = {
                    "status": "done", "last_synced_at": utc_timestamp(None), "appended": result.get("appended", 0),
                    "error": None if not result.get("failures") else f"{len(result['failures'])} 项区间未拉取成功",
                }
            except Exception as error:
                final = {"status": "error", "error": str(error)}
            self._finish(final)

        self._start_worker(_worker, "roll-market-sync")
        return self.status()

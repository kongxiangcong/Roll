"""Acquire native quotes and matched short-horizon statistics on a declared pool."""
from datetime import date, time, timedelta
from decimal import DecimalException
from json import JSONDecodeError
import re
import os

import httpx

from roll.config import load_runtime_environment
from roll.market.calendar import extended_sessions, lookback_sessions
from roll.v3.market import available_dates, stock_turnover_applies
from roll.v3.market_sources import FUYAO, INDUSTRY_PROXY, TENCENT_KLINE, _bars, _factors, _tencent_bars, fetch_turnover
from roll.v3.research_short import INDICES
from roll.v3.public_receipts import source_receipt
from roll.v3.storage import database, instant, sessions, timestamp

# A fixed research universe. Its membership is independent of quote availability.
BANK_POOL = ("600000.SH", "601288.SH", "601398.SH", "601939.SH", "601988.SH")
POOL_NAME = "沪市五家银行固定观察池 v1"
MARGIN_URL = "https://query.sse.com.cn/marketdata/tradedata/queryMargin.do"
SOURCE_ERRORS = (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError, DecimalException)


def _quotes(client, token, symbol, days, extension, clock, *, index=False):
    """Walk back across capped historical responses using disjoint date windows."""
    pending = sorted(set(days))
    if not pending:
        return []
    start, end = date.fromisoformat(pending[0]), date.fromisoformat(pending[-1])
    tencent = symbol == INDUSTRY_PROXY or (index and not token)
    if not token and not tencent:
        raise ValueError("FUYAO_API_KEY 未配置")
    factors = {} if index or tencent else _factors(client, token, symbol, start, end, clock)
    result = list(factors.values())
    while pending:
        left, right = date.fromisoformat(pending[0]), date.fromisoformat(pending[-1])
        if not tencent:
            rows = list(_bars(client, token, symbol, left, right, index=index, factors=factors,
                              extension=extension, clock=clock))
        else:
            rows = list(_tencent_bars(client, symbol, left, right, extension, clock))
        selected = set(pending)
        result.extend(row for row in rows if row["trade_date"] in selected)
        covered = {r["trade_date"] for r in rows if r["series"] == "daily_bar"}
        if not covered.intersection(selected):
            break
        pending = [day for day in pending if day not in covered]
    return result


def _record(series, day, value, source, locator, clock, unit, basis):
    received = timestamp(clock())
    return dict(series=series, period_date=day, value=value, source=source, locator=locator,
                unit=unit, basis_version=basis, received_at=received, available_at=received)


def _margin(client, day):
    found = {}
    page = 1
    while True:
        response = client.get(MARGIN_URL, params={"isPagination": "true", "tabType": "mxtype",
            "detailsDate": day.replace("-", ""), "stockCode": "", "pageHelp.pageSize": 5000,
            "pageHelp.pageNo": page}, headers={"Referer": "https://www.sse.com.cn/"})
        response.raise_for_status()
        data = response.json()
        for item in data["result"]:
            symbol = str(item["stockCode"]) + ".SH"
            if symbol in BANK_POOL and str(item["opDate"]).replace("-", "") == day.replace("-", ""):
                if symbol in found:
                    raise ValueError("交易所返回重复的标的记录")
                found[symbol] = float(item["rzmre"])
        if page >= int((data.get("pageHelp") or {}).get("pageCount") or 1):
            return found
        page += 1


def collect_short(request, *, client, clock, data_dir, commit=None, benchmark_receipt=None):
    deps = {d["series"] for d in request["dependencies"]}
    missing = request["missing_sessions"]
    cutoff = instant(request["as_of"])
    end = cutoff.date().isoformat()
    closed = (cutoff.date() - timedelta(days=cutoff.time() < time(15, 5))).isoformat()
    with database(data_dir) as db:
        extension = extended_sessions(db)
    load_runtime_environment()
    token = os.environ.get("FUYAO_API_KEY")
    native, observations, gaps = [], [], []
    quotes = {}
    days_by_symbol = {}
    indices = set(INDICES)
    for symbol in INDICES:
        key = "index:" + symbol
        if key in deps:
            days_by_symbol[symbol] = {d for d in missing.get(key, []) if d <= closed}
    if request["target_type"] == "stock" and "daily_bar" in deps:
        stock_days = set(missing.get("daily_bar", [])) | set(missing.get("adjustment_factor", []))
        days_by_symbol[request["target_id"]] = {d for d in stock_days if d <= closed}
    if "daily_bar" in request.get("native_series", []):
        days = list(sessions("2020-01-02", closed, extension))
        overview_symbols = {*request.get("watch_symbols", []), "000300.SH", INDUSTRY_PROXY}
        for symbol in sorted(overview_symbols) if days else ():
            cached = available_dates(data_dir, series="daily_bar", symbol=symbol, start=days[0], end=end,
                                     as_of=request["as_of"], use_mode=request["purpose"])
            days_by_symbol.setdefault(symbol, set()).update(set(days) - cached)
    if options := request.get("etf"):
        from roll.v3.etf_basket import member_applies
        from roll.v3.etf_basket_versions import resolve_comparison_basket
        from roll.v3.etf_sync import _requested_indexes
        from roll.v3.market import utc_timestamp

        day = options["trade_date"]
        with database(data_dir) as db:
            basket = resolve_comparison_basket(db, cutoff=utc_timestamp(cutoff), version=options.get("basket_version"))
        selected = _requested_indexes([m for m in basket["members"] if member_applies(m, day)])
        for symbol in {s for s in selected.values() if s}:
            indices.add(symbol)
            cached = available_dates(data_dir, series="daily_bar", symbol=symbol, start=day, end=day,
                                     as_of=cutoff, use_mode=request["purpose"])
            if day <= closed and (options.get("refresh") or day not in cached):
                days_by_symbol.setdefault(symbol, set()).add(day)
    if benchmark_receipt:
        # The industry collector owns precisely the sessions it attempted, including warmup.
        benchmark = benchmark_receipt["symbol"]
        remaining = set(benchmark_receipt["remaining_periods"])
        days_by_symbol.get(benchmark, set()).difference_update(remaining, benchmark_receipt["covered_periods"])
        if remaining.intersection(missing.get("index:" + benchmark, [])):
            gaps.append(dict(series="index:" + benchmark, reason="fetch_failed",
                             required_evidence="核对行业补库回执中的沪深 300 缺失交易日"))
    breadth_days = [d for d in missing.get("market:breadth", []) if d <= closed]
    # SSE publishes daily security detail on the following trading day.
    previous = lookback_sessions(end, 2, extension)
    margin_days = []
    cached = set()
    margin_window = None
    unpublished = []
    if "market:margin_buy" in deps and len(previous) == 2:
        refresh = request.get("refresh_range")
        scope = next((w for w in request.get("scope", ()) if w["series"] == "market:margin_buy"
                      and w.get("symbol", request["target_id"]) == request["target_id"]), None)
        last = previous[-2]
        if refresh:
            start, last = refresh[0], min(refresh[1], last)
        else:
            anchor = min(end, scope["end"]) if scope else end
            start = (date.fromisoformat(anchor) - timedelta(days=364)).isoformat()
        if scope:
            start, last = max(start, scope["start"]), min(last, scope["end"])
        window_end = min(end, refresh[1] if refresh else end, scope["end"] if scope else end)
        margin_window = [start, window_end]
        unpublished = [d for d in sessions(start, window_end, extension) if d > previous[-2]]
        margin_days = list(sessions(start, last, extension))
        if not refresh:
            margin_days = margin_days[-252:]
        if margin_days:
            cached = available_dates(data_dir, series="market:margin_buy", symbol=request["target_id"],
                                     start=margin_days[0], end=margin_days[-1], as_of=request["as_of"],
                                     use_mode=request["purpose"])
            if not refresh:
                margin_days = [d for d in margin_days if d not in cached]
        margin_days.reverse()
        if unpublished and not margin_days:
            gaps.append(dict(series="market:margin_buy", reason="not_yet_published",
                             expected_release_window="下一交易日上交所实际发布明细后"))
    for symbol in BANK_POOL:
        if breadth_days:
            days_by_symbol.setdefault(symbol, set()).update([*breadth_days, *margin_days])
    stopped = set()
    failed_datasets = set()

    def load_quotes(windows):
        for symbol, days in windows.items():
            if not days:
                continue
            upstream = TENCENT_KLINE if symbol == INDUSTRY_PROXY or (symbol in indices and not token) else FUYAO
            dataset = (upstream, "index" if symbol in indices else "stock" if symbol != INDUSTRY_PROXY else "proxy")
            rows = []
            try:
                if upstream in stopped or dataset in failed_datasets:
                    raise ValueError("该来源的采集已停止")
                for year in sorted({day[:4] for day in days}):
                    rows.extend(_quotes(client, token, symbol, [d for d in days if d.startswith(year)],
                                        extension, clock, index=symbol in indices))
            except SOURCE_ERRORS as error:
                if (isinstance(error, httpx.RequestError)
                    or isinstance(error, httpx.HTTPStatusError) and error.response.status_code in {401, 403, 429}
                    or isinstance(error, JSONDecodeError) and re.search(
                        r"验证码|访问验证|安全验证|captcha|access denied|just a moment", error.doc, re.I)):
                    stopped.add(upstream)
                else:
                    failed_datasets.add(dataset)
                series = "index:" + symbol if symbol in INDICES else "daily_bar"
                if series in deps:
                    gaps.append(dict(series=series, reason="source_unconnected" if not token and symbol not in INDICES else "fetch_failed",
                                     required_evidence=f"核验 {symbol} 原始日线及公司行动，来源扶摇或腾讯指数行情"))
            native.extend(rows)
            for row in rows:
                if row["series"] == "daily_bar":
                    payload = row["payload"]
                    if row["quality"] != "usable":
                        payload = {"trading_status": "suspended" if payload["trading_status"] == "suspended" else "unknown"}
                    quotes[symbol, row["trade_date"]] = payload

    load_quotes(days_by_symbol)
    for day in breadth_days:
        bars = {}
        for member in BANK_POOL:
            if bar := quotes.get((member, day)):
                bars[member] = {k: float(bar[k]) if bar.get(k) is not None else None for k in ("close", "pre_close")}
                bars[member]["trading_status"] = bar["trading_status"]
        if bars:
            for member in BANK_POOL:
                bars.setdefault(member, dict(close=None, pre_close=None, trading_status="unknown"))
            partial = any(bar["trading_status"] != "suspended" and
                          (bar["trading_status"] != "trading" or not bar["close"] or not bar["pre_close"])
                          for bar in bars.values())
            observations.append(_record("market:breadth", day, dict(pool=POOL_NAME, members=list(BANK_POOL),
                                        bars=bars, partial=partial),
                                        "fuyao", FUYAO + "/api/a-share/prices/historical#" + day,
                                        clock, "家、比例", POOL_NAME))
        else:
            gaps.append(dict(series="market:breadth", reason="fetch_failed" if token else "source_unconnected",
                             required_evidence="扶摇五家银行日线、参考昨收与交易状态"))
    margin_failures = []
    completed = []
    need_margin_quotes = not breadth_days
    for day in margin_days:
        try:
            buys = _margin(client, day)
        except SOURCE_ERRORS as error:
            reason = "timeout" if isinstance(error, httpx.TimeoutException) else "fetch_failed"
            margin_failures.append(dict(date=day, reason=reason))
            gaps.append(dict(series="market:margin_buy", reason="fetch_failed",
                             required_evidence=f"{day} 上交所融资融券明细 {MARGIN_URL} ({reason})"))
            break
        if not buys and day == previous[-2]:
            unpublished.append(day)
            gaps.append(dict(series="market:margin_buy", reason="not_yet_published",
                             expected_release_window="下一交易日上交所实际发布明细后"))
            continue
        if need_margin_quotes and set(buys) == set(BANK_POOL):
            load_quotes({member: margin_days for member in BANK_POOL})
            need_margin_quotes = False
        amounts = [quotes.get((symbol, day), {}).get("amount") for symbol in BANK_POOL]
        if set(buys) != set(BANK_POOL) or None in amounts:
            margin_failures.append(dict(date=day, reason="incomplete_members" if set(buys) != set(BANK_POOL) else "missing_turnover"))
            gaps.append(dict(series="market:margin_buy", reason="fetch_failed",
                             required_evidence=f"{day} 上交所逐证券融资买入额及扶摇同池成交额"))
            continue
        row = _record("market:margin_buy", day, dict(pool=POOL_NAME, members=list(BANK_POOL),
                                    buy_amount=sum(buys.values()), turnover=sum(map(float, amounts))),
                                    "上交所两融明细 / 扶摇行情", MARGIN_URL + "?detailsDate=" + day.replace("-", ""),
                                    clock, "元", POOL_NAME)
        completed.append(day)
        if commit:
            commit([row])
        else:
            observations.append(row)
    receipts = []
    targets = set(request.get("watch_symbols", ()))
    if request["target_type"] == "stock" and "daily_bar" in deps:
        targets.add(request["target_id"])
    for symbol in sorted(targets):
        if not stock_turnover_applies(symbol):
            continue
        window = next((w for w in request.get("scope", ()) if w["series"] == "daily_bar"
                       and w["symbol"] == symbol), {})
        start = window.get("start", "2020-01-02")
        with database(data_dir) as db:
            stored = {r[0] for r in db.execute("SELECT DISTINCT trade_date FROM observation WHERE "
                "series='daily_bar' AND symbol=? AND trade_date BETWEEN ? AND ?", (symbol, start, closed))}
            known = {r[0] for r in db.execute("SELECT trade_date FROM observation WHERE "
                "series='stock:turnover_rate' AND symbol=? AND source='eastmoney'", (symbol,))}
        dates = (stored | {day for code, day in quotes if code == symbol}) - known
        if not dates:
            continue
        try:
            fetched = fetch_turnover(client, symbol, dates, clock)
            native.extend(fetched)
            remaining = sorted(dates - {r["trade_date"] for r in fetched})
            receipts.append(dict(series="stock:turnover_rate", source="eastmoney", symbol=symbol,
                                 status="partial" if remaining else "obtained", remaining_periods=remaining))
        except SOURCE_ERRORS as error:
            receipts.append(dict(series="stock:turnover_rate", source="eastmoney", symbol=symbol,
                                 status="fetch_failed", error=type(error).__name__, remaining_periods=sorted(dates)))
    if margin_window:
        receipts.append(source_receipt("上交所", "market:margin_buy", margin_window,
                                       set(margin_days) | cached | set(unpublished), cached, completed,
                                       margin_failures, unpublished))
    return dict(native_observations=native, observations=observations, gaps=gaps,
                stopped_sources=stopped, source_receipts=receipts)

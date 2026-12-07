"""Compute participation and index comparisons on common exchange sessions."""
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from statistics import fmean

from roll.market.calendar import lookback_sessions
from roll.v3.etf import estimate_etf_amounts


INDICES = ("000300.SH", "000852.SH")
WINDOWS = (1, 5, 20)


def _dependency(series, question, required, window, unit, basis, cadence="交易日盘后"):
    return dict(series=series, question=question, required=required, window=window,
                unit=unit, basis=basis, cadence=cadence)


SHORT_DEPENDENCIES = [
    *[_dependency("index:" + code, "指数与风格", True, 21, "点、元", "同一宽基收盘及成交额")
      for code in INDICES],
    _dependency("market:breadth", "市场参与广度", True, 1, "家、比例", "声明股票池及当日可比参考昨收"),
    _dependency("market:etf_flow", "宽基 ETF 申赎", False, 22, "份、元/份、元",
                "声明宽基基金名单及逐基金份额、单位净值和折算比例，或已估算净申赎额（含实物申赎）"),
    _dependency("market:margin_buy", "融资参与", False, 252, "元", "融资买入额与同池成交额", "T+1"),
    _dependency("market:futures_basis", "期指基差", False, 1, "指数点、天", "交割前预期分红点数"),
]


def _breadth(record):
    if record is None:
        return None
    pool = record["value"]
    members = set(pool["members"])
    changes = [bar["close"] - bar["pre_close"] for symbol, bar in pool["bars"].items()
               if symbol in members and bar.get("pre_close") and bar.get("close")
               and bar.get("trading_status", "trading") == "trading"]
    return {"period_date": record["period_date"], "pool": pool["pool"], "expected_count": len(members),
            "effective_count": len(changes), "share_denominator": len(changes),
            "members": sorted(members), "pool_version": record["basis_version"], "partial": pool.get("partial", False),
            "advancing_share": sum(x > 0 for x in changes) / len(changes) if changes else None,
            "declining_share": sum(x < 0 for x in changes) / len(changes) if changes else None}


def _index_metrics(rows, days):
    returns = {}
    for window in WINDOWS:
        dates = days[-window-1:]
        bars = [rows[day] for day in dates if day in rows]
        value = None
        if len(bars) == window + 1 and len({r["basis_version"] for r in bars}) == 1:
            closes = [r["value"].get("close") for r in bars]
            if all(closes):
                value = float(closes[-1]) / float(closes[0]) - 1
        returns[str(window)] = value
    amounts = [rows[day]["value"].get("amount") for day in days[-20:] if day in rows]
    change = None
    if len(amounts) == 20 and None not in amounts:
        amounts = list(map(float, amounts))
        mean = fmean(amounts)
        change = amounts[-1] / mean - 1 if mean else None
    return returns, change


def _decimal_field(record, key):
    value = record.get(key)
    return Decimal(str(value)) if value is not None else None


def _fund_flows(record, previous):
    payload = record["value"]
    estimates = payload.get("flows_cny", {})
    funds = payload.get("funds", {})
    # The legacy flows_cny contract declares its keys as the reporting wide-index basket.
    universe = payload.get("wide_index_funds", estimates if not funds else ())
    amounts, refs = {}, {}
    for symbol in sorted(set(universe)):
        if symbol not in funds:
            estimate = _decimal_field(estimates, symbol)
            if estimate is not None:
                amounts[symbol], refs[symbol] = estimate, [record["id"]]
            continue
        if previous is None:
            continue
        today = funds[symbol]
        prior = previous["value"].get("funds", {}).get(symbol, {})
        split = _decimal_field(today, "split_ratio")
        changed = prior.get("share_basis") != today.get("share_basis")
        comparable = split is not None or not (changed or today.get("split_required"))
        _, flow, _ = estimate_etf_amounts(_decimal_field(today, "shares"), _decimal_field(prior, "shares"),
                                          _decimal_field(today, "nav"), split, comparable_basis=comparable)
        if flow is not None:
            amounts[symbol], refs[symbol] = flow, [previous["id"], record["id"]]
    return amounts, refs


def _etf_flow(rows, days):
    windows, by_day, refs = {}, {}, {}
    for i, day in enumerate(days):
        if day in rows:
            previous = rows.get(days[i - 1]) if i else None
            by_day[day], refs[day] = _fund_flows(rows[day], previous)
    for window in (1, 5, 21):
        amounts = [by_day[day] for day in days[-window:] if day in by_day]
        funds = set.intersection(*(set(row) for row in amounts)) if len(amounts) == window else set()
        total = sum(row[fund] for fund in sorted(funds) for row in amounts) if funds else None
        windows[str(window)] = {"amount_cny": float(total) if total is not None else None, "fund_count": len(funds)}
    return {"windows": windows, "source_refs": refs,
            "scope": "估算额含实物申赎，不能视为等额现金流或识别资金主体"}


def _financing(rows, end):
    start = (date.fromisoformat(end) - timedelta(days=365)).isoformat()
    samples = [(day, row["value"]["buy_amount"] / row["value"]["turnover"])
               for day, row in sorted(rows.items()) if start < day <= end and row["value"].get("turnover")
               and row["value"].get("buy_amount") is not None]
    if samples:
        day, latest = samples[-1]
        record = rows[day]
        value = record["value"]
        pool = {"pool": value["pool"], "pool_version": record["basis_version"],
                "members": sorted(value["members"]), "turnover": value["turnover"]} if "pool" in value and "members" in value else {}
        return {**pool, "period_date": day, "buy_share": latest, "covered_sessions": len(samples),
                "percentile": sum(value <= latest for _, value in samples) / len(samples)}


def _basis(row):
    if row:
        item = row["value"]
        if item.get("spot") and item.get("days_to_expiry") and item.get("dividend") is not None:
            return (item["future"] + item["dividend"] - item["spot"]) / item["spot"] * 365 / item["days_to_expiry"]


def calculate_short(observations, calendar_extension=()):
    series = defaultdict(dict)
    for row in observations:
        series[row["series"]][row["period_date"]] = row
    dates = [day for key in ("index:000300.SH", "index:000852.SH", "market:breadth") for day in series[key]]
    if not dates:
        return {}
    end = max(dates)
    days = lookback_sessions(end, 22, calendar_extension)
    returns, amount = {}, {}
    for code in INDICES:
        returns[code], amount[code] = _index_metrics(series["index:" + code], days)
    depth = {}
    for code in INDICES:
        history = series["index:" + code]
        for window in WINDOWS:
            dates = days[-window-1:]
            usable = sum(bool(history.get(day, {}).get("value", {}).get("close")) for day in dates)
            depth[f"{code}_return_{window}d"] = dict(periods=usable, threshold=window+1,
                                                    sufficient=returns[code][str(window)] is not None)
    spread = {}
    for window in map(str, WINDOWS):
        large, small = (returns[code][window] for code in INDICES)
        spread[window] = large - small if None not in (large, small) else None
    return {"period_date": end, "depth": depth, "index_returns": returns, "amount_change_20d": amount,
            "etf_flow": _etf_flow(series["market:etf_flow"], days),
            "financing": _financing(series["market:margin_buy"], end),
            "annualized_basis_ex_dividend": _basis(series["market:futures_basis"].get(end)),
            "style_spread": spread, "breadth": _breadth(series["market:breadth"].get(end))}


def short_findings(public):
    metrics = public["precomputed_metrics"]
    citations = defaultdict(list)
    for row in public["observations"]:
        citations[row["series"]].append(row["id"])
    findings = []

    def fact(series, dimension, statement):
        findings.append(dict(dimension=dimension, kind="fact", statement=statement, evidence_refs=citations[series]))

    for code, returns in metrics.get("index_returns", {}).items():
        series = "index:" + code
        if citations[series]:
            windows = "、".join(f"{days} 日 {value:.1%}" for days, value in returns.items() if value is not None)
            fact(series, "指数", f"{code} {windows or '已取得收盘，收益比较窗口覆盖不足'}。")
    spread = metrics.get("style_spread", {})
    comparisons = "、".join(f"{window} 日 {value:.1%}" for window, value in spread.items() if value is not None)
    if comparisons:
        findings.append(dict(dimension="风格", kind="fact", statement=f"沪深 300 减中证 1000 同窗收益差：{comparisons}。",
                             evidence_refs=citations["index:000300.SH"] + citations["index:000852.SH"]))
    breadth = metrics.get("breadth")
    if breadth:
        statement = f"{breadth['pool']} 内有效可比 {breadth['effective_count']} 家，应覆盖 {breadth['expected_count']} 家。"
        if breadth["effective_count"]:
            statement += f"上涨占比 {breadth['advancing_share']:.1%}，下跌占比 {breadth['declining_share']:.1%}。"
        fact("market:breadth", "广度", statement)
    etf = metrics.get("etf_flow", {}).get("windows", {}).get("1")
    if etf and etf["fund_count"]:
        fact("market:etf_flow", "申赎", f"覆盖 {etf['fund_count']} 只基金，当日估算 {etf['amount_cny']:,.0f} 元。"
             + metrics["etf_flow"]["scope"])
    financing = metrics.get("financing")
    if financing:
        scope = (f"{financing['pool']}，同池当日成交额 {financing['turnover']:,.2f} 元。"
                 if "pool" in financing else "")
        fact("market:margin_buy", "融资", scope + f"{financing['period_date']} 融资买入占比 {financing['buy_share']:.1%}，"
             f"近一年覆盖 {financing['covered_sessions']} 个交易日，样本分位 {financing['percentile']:.1%}。")
    return findings

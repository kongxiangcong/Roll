"""Market environment metrics computed from selected observation versions."""
from collections import defaultdict
from datetime import date
from itertools import pairwise
from math import isclose

CREDIT = "macro:tsf_yoy"
DEMAND = "macro:pmi_new_orders"


def monthly(series, question, unit, basis, required=False):
    return dict(series=series, question=question, required=required, window="36个月", lookback_days=1120,
                cadence="月度发布窗口", unit=unit, basis=basis)


MID_DEPENDENCIES = [
    monthly("macro:cpi_yoy", "通胀差", "%", "CPI 同比"),
    monthly("macro:ppi_yoy", "通胀差", "%", "PPI 同比"),
    monthly("macro:cn10y", "中美十年期利差", "% 或小数", "中国十年期国债到期收益率"),
    monthly("macro:us10y", "中美十年期利差", "% 或小数", "美国十年期国债到期收益率"),
    monthly("macro:usd_cny", "汇率", "CNY/USD", "美元兑人民币"),
    monthly("policy:notice", "政策措施", "原文", "带发布日期、措施、对象和生效时间的政策原文"),
    monthly(CREDIT, "信用变化", "%", "社融存量同比", True),
    monthly("macro:m1_yoy", "货币口径", "%", "可比 M1 同比"),
    monthly(DEMAND, "需求印证", "点", "制造业 PMI 新订单", True),
]


def grouped(rows):
    series = defaultdict(list)
    for row in sorted(rows, key=lambda r: r["period_date"]):
        series[row["series"]].append(row)
    return series


def _month(day):
    period = date.fromisoformat(day)
    return period.year * 12 + period.month


def _direction(a, b):
    return "up" if b > a else "down" if b < a else "flat"


def monthly_metric(history):
    latest = history[-1]
    comparable = [latest] if latest["value"] is not None else []
    break_reason = None
    for row in reversed(history[:-1]):
        if not comparable or row["value"] is None or len(comparable) >= 36 or _month(comparable[-1]["period_date"]) - _month(row["period_date"]) != 1:
            break
        if (row["basis_version"], row["unit"]) != (latest["basis_version"], latest["unit"]):
            break_reason = "incomparable_basis"
            break
        comparable.append(row)
    changes = [_direction(previous["value"], current["value"]) for current, previous in pairwise(comparable)]
    streak = 0
    for change in changes:
        if change != changes[0]:
            break
        streak += 1
    return dict(period_date=latest["period_date"], disclosed_at=latest["disclosed_at"],
                current=latest["value"], previous=comparable[1]["value"] if changes else None,
                direction=changes[0] if changes else None, streak=streak, comparable_months=len(comparable), break_reason=break_reason)


def calculate_mid(rows, calendar_extension=()):
    series = grouped(rows)
    metrics = {key: monthly_metric(series[key]) for key in (CREDIT, DEMAND, "macro:m1_yoy", "macro:cpi_yoy", "macro:ppi_yoy") if series[key]}
    dates = [metrics[k]["period_date"] for k in (CREDIT, DEMAND) if k in metrics]
    result = {"series": metrics, "basis_date": max(dates, default=None)}
    result["cpi_minus_ppi"] = paired_spread(series["macro:cpi_yoy"], series["macro:ppi_yoy"], monthly=True)
    if spread := result["cpi_minus_ppi"]:
        spread["percentage_points"] = spread["current"] * 100
    result["cn_us_10y_spread"] = paired_spread(series["macro:cn10y"], series["macro:us10y"])
    if series["macro:usd_cny"]:
        fx = series["macro:usd_cny"][-1]
        result["usd_cny"] = {"period_date": fx["period_date"], "current": fx["value"], "unit": fx["unit"]}
    result["policy"] = statements(series["policy:notice"])
    return result


POLICY_FIELDS = ("measure", "target", "effective_at")


def missing_statement_fields(value, disclosed_at):
    missing = [] if disclosed_at else ["disclosed_at"]
    return missing + [key for key in POLICY_FIELDS if not isinstance(value, dict) or not value.get(key)]


def statements(history):
    return [dict(period_date=r["period_date"], disclosed_at=r["disclosed_at"],
                 **{k: r["value"][k] for k in POLICY_FIELDS})
            for r in history if not missing_statement_fields(r["value"], r["disclosed_at"])]


def paired_spread(left, right, *, monthly=False):
    if monthly and left and right and left[-1]["period_date"] != right[-1]["period_date"]:
        return None
    right_dates = {r["period_date"]: r for r in right}
    values = []
    for row in left:
        other = right_dates.get(row["period_date"])
        if other is None:
            continue
        a, b = _fraction(row), _fraction(other)
        if a is not None and b is not None:
            values.append((row["period_date"], a-b, row["basis_version"], other["basis_version"]))
    if not values:
        return None
    latest = values[-1]
    previous = values[-2] if len(values) >= 2 else None
    comparable = previous and previous[2:] == latest[2:]
    if monthly and comparable:
        comparable = _month(latest[0]) == _month(previous[0]) + 1
    return dict(period_date=latest[0], current=latest[1], change=latest[1]-previous[1] if comparable else None)



def mid_findings(public):
    findings = []
    core = []
    for key, dimension in ((CREDIT, "信用变化"), (DEMAND, "需求印证")):
        metric = public["precomputed_metrics"]["series"].get(key)
        if metric and metric["comparable_months"] >= 12:
            refs = [r["id"] for r in public["observations"] if r["series"] == key]
            direction = {"up": "上升", "down": "下降", "flat": "持平"}[metric["direction"]]
            findings.append(dict(dimension=dimension, kind="fact", evidence_refs=refs,
                                 statement=f"{metric['period_date']} 从 {metric['previous']} 到 {metric['current']}，"
                                           f"连续 {metric['streak']} 期{direction}。"))
            core.extend(refs[-1:])
    if core:
        statement = "信用或需求一端缺少连续可比依据，传导待核验。" if len(core) == 1 else "信用与需求应分列观察，传导时滞仍待验证。"
        findings.append(dict(dimension="传导时滞", kind="interpretation", evidence_refs=core, statement=statement))
    for key, label in (("macro:m1_yoy", "M1"), ("macro:cpi_yoy", "CPI"), ("macro:ppi_yoy", "PPI")):
        metric = public["precomputed_metrics"]["series"].get(key)
        if not metric or metric["direction"] is None:
            continue
        direction = {"up": "上升", "down": "下降", "flat": "持平"}[metric["direction"]]
        refs = [r["id"] for r in public["observations"] if r["series"] == key]
        findings.append(dict(dimension=label, kind="fact", evidence_refs=refs,
                             statement=f"{metric['period_date']} {label} 同比为 {metric['current']}，"
                                       f"连续 {metric['streak']} 个统计期{direction}。"))
    for policy in public["precomputed_metrics"].get("policy", []):
        refs = [r["id"] for r in public["observations"] if r["series"] == "policy:notice"
                and r["period_date"] == policy["period_date"]]
        findings.append(dict(dimension="政策措施", kind="fact", evidence_refs=refs,
                             statement=f"{policy['disclosed_at']} 公布面向{policy['target']}的措施"
                                       f"“{policy['measure']}”，{policy['effective_at']} 生效。"))
    return findings


def horizon_gaps(scenario, metrics):
    gaps = []
    for dep in scenario.dependencies:
        metric = metrics.get("series", {}).get(dep["series"], {})
        if metric and dep["required"] and metric["comparable_months"] < 12:
            gaps.append(dict(series=dep["series"], question=dep["question"], blocking=True,
                             reason=metric.get("break_reason") or "source_unconnected",
                             required_evidence=f"补齐 {dep['basis']} 最近至少12个月的连续同口径回溯"))
        elif metric.get("break_reason") == "incomparable_basis":
            gaps.append(dict(series=dep["series"], question=dep["question"], blocking=dep["required"],
                             reason="incomparable_basis", required_evidence=f"导入同口径的{dep['basis']}月度回溯序列"))
    for interval in metrics.get("membership_gaps", []):
        gaps.append(dict(series="industry_membership", question="历史申万归属", blocking=False,
                         reason="incomplete_history", required_evidence=(
                             f"核实 {interval['start']} 至 {interval['end']} 唯一有效的申万行业归属及成员出处")))
    if metrics.get("pair_gap"):
        gaps.append(dict(series=PE, question="股债估值代理利差", blocking=True, reason=metrics["pair_gap"],
                         required_evidence="补入同一宽基同日同步的 PE_TTM 和单位可核验的十年期国债收益率"))
    if day := metrics.get("basis_break"):
        gaps.append(dict(series=PE, question="估值历史分位", blocking=False, reason="incomparable_basis",
                         required_evidence=f"补入跨越 {day} 口径断点的同口径回溯序列"))
    if day := metrics.get("unpaired_latest"):
        gaps.append(dict(series=PE, question="股债估值代理利差", blocking=False, reason="unpaired_dates",
                         required_evidence=f"补入 {day} 估值与国债收益率的同日读数"))
    erp = metrics.get("erp")
    if erp:
        full = erp["full_history"]
        if full["covered_months"] < full["expected_months"]:
            gaps.append(dict(series=PE, question="全样本估值分位", blocking=False, reason="incomplete_history",
                             required_evidence=f"全样本覆盖 {full['covered_months']}/{full['expected_months']} 个月，补入缺月的同日读数"))
    if erp and erp["seven_years"]["percentile"] is None:
        gaps.append(dict(series=PE, question="估值历史分位", blocking=False,
                         reason="source_unconnected", required_evidence="补入七年连续同步、同口径的月末估值和国债收益率"))
    return gaps


PE = "valuation:000300.SH:pe_ttm"
CN10Y = "macro:cn10y"


def historical(series, question, unit, basis, required=False):
    return dict(series=series, question=question, required=required, window=7500, history_start="1990-01-01",
                cadence="同日收盘", unit=unit, basis=basis)


VALUATION = "valuation:000300.SH:"
PE_VARIANTS = (VALUATION + "pe_equal_weight", VALUATION + "pe_ex_financial")
RISK = ("risk:epu", "risk:tpu", "risk:gpr")
LONG_DEPENDENCIES = [historical(PE, "股债估值代理利差", "倍", "沪深300 PE_TTM", True),
                     historical(CN10Y, "十年国债收益率", "% 或小数", "中国10年国债到期收益率", True),
                     *[historical(key, "替代口径估值", "倍", "同日同一宽基 PE_TTM") for key in PE_VARIANTS],
                     historical(VALUATION + "pb", "账面估值", "倍", "同口径 PB"),
                     historical(VALUATION + "roe", "净资产收益率", "%", "同口径 ROE"),
                     historical(VALUATION + "earnings", "盈利分量", "元", "对应指数盈利"),
                     historical(VALUATION + "price", "价格分量", "元", "对应指数价格"),
                     *[historical(key, "外部不确定性", "点", "原始指数") for key in RISK],
                     historical("policy:plan", "规划措施", "原文", "具发布日期和生效时间的规划原文")]


def _fraction(row):
    if row["value"] is None:
        return None
    if row["unit"] in ("%", "percent", "百分比"):
        return row["value"] / 100
    if row["unit"] in ("fraction", "decimal", "比例", "小数"):
        return row["value"]
    return None


def _rank(months, expected, minimum):
    start, end = months[0][0], months[-1][0]
    level = months[-1][1]
    return dict(start=start, end=end, covered_months=len(months), expected_months=expected,
                percentile=(sum(round(v - level, 12) <= 0 for _, v in months) / len(months)
                            if len(months) >= minimum else None))


def calculate_long(rows, calendar_extension=()):
    series = grouped(rows)
    rates = {r["period_date"]: r for r in series[CN10Y]}
    pairs = [(pe, rates[pe["period_date"]]) for pe in series[PE] if pe["period_date"] in rates]
    if not pairs:
        return {"pair_gap": "source_unconnected"} if series[PE] and series[CN10Y] else {}
    latest_basis = tuple(r["basis_version"] for r in pairs[-1])
    pair_date = pairs[-1][0]["period_date"]
    last_break = max((r["period_date"] for key, basis in zip((PE, CN10Y), latest_basis)
                      for r in series[key] if r["basis_version"] != basis and r["period_date"] <= pair_date),
                     default="")
    latest_date = max(series[PE][-1]["period_date"], series[CN10Y][-1]["period_date"])
    samples = []
    for pe, rate in pairs:
        if pe["period_date"] <= last_break:
            continue
        if pe["unit"] not in ("倍", "multiple", "ratio", "x") or not pe["value"]:
            continue
        y = _fraction(rate)
        if y is not None:
            samples.append((pe["period_date"], 1 / pe["value"], y))
    if not samples or samples[-1][0] != pairs[-1][0]["period_date"]:
        return {"pair_gap": "incomparable_basis"}
    period, ep, y = samples[-1]
    monthly_levels = {_month(day): (day, sample_ep - sample_rate) for day, sample_ep, sample_rate in samples}
    selected = [v for m, v in monthly_levels.items() if m > _month(period) - 84]
    prior_dates = sorted({r["period_date"] for key in (PE, CN10Y) for r in series[key] if r["period_date"] < period})
    consecutive = (len(samples) >= 2 and samples[-2][0] == prior_dates[-1]
                   and _month(period) - _month(samples[-2][0]) <= 1)
    delta_ep = ep - samples[-2][1] if consecutive else None
    negative_delta = samples[-2][2] - y if consecutive else None
    variants = {}
    for key in PE_VARIANTS:
        for row in series[key][-1:]:
            if row["period_date"] == period and row["unit"] in ("倍", "multiple", "ratio", "x") and row["value"]:
                variants[key] = dict(period_date=period, erp=1 / row["value"] - y)
    readings = {key: {k: series[key][-1][k] for k in ("value", "unit", "period_date", "basis_version")}
                for key in (*RISK, VALUATION+"pb", VALUATION+"roe") if series[key]}
    return {"basis_date": period, "valuation_variants": variants, "other_readings": readings,
            "basis_break": last_break or None, "unpaired_latest": latest_date if latest_date > period else None,
            "plans": statements(series["policy:plan"]),
            "depth": {"erp_current": dict(periods=1, threshold=1, sufficient=True),
                      "erp_change": dict(periods=2 if consecutive else 1, threshold=2, sufficient=consecutive),
                      "erp_seven_years": dict(periods=len(selected), threshold=84, sufficient=len(selected) == 84)},
            "erp": dict(period_date=period, components=price_earnings_components(series, samples, latest_basis[0]) if consecutive else None, ep=ep, y10y=y, current=ep-y,
                        change=delta_ep + negative_delta if delta_ep is not None else None,
                        delta_ep=delta_ep, negative_delta_y10y=negative_delta,
                        seven_years=_rank(selected, 84, 84),
                        full_history=_rank(list(monthly_levels.values()), _month(period) - min(monthly_levels) + 1, 2))}


def price_earnings_components(series, samples, basis):
    if len(samples) < 2:
        return None
    dates = [sample[0] for sample in samples[-2:]]
    components = []
    units = set()
    for suffix in ("earnings", "price"):
        indexed = {r["period_date"]: r for r in series[VALUATION + suffix] if r["basis_version"] == basis}
        if any(d not in indexed or indexed[d]["value"] is None for d in dates):
            return None
        components.append([indexed[d]["value"] for d in dates])
        units.update(indexed[d]["unit"] for d in dates)
    (e0, e1), (p0, p1) = components
    if (len(units) != 1 or not p0 or not p1 or not isclose(e0/p0, samples[-2][1])
            or not isclose(e1/p1, samples[-1][1])):
        return None
    return dict(earnings=(e1-e0)/p1, price=e0*(1/p1-1/p0))


def long_findings(public):
    erp = public["precomputed_metrics"].get("erp")
    if not erp:
        return []
    refs = [row["id"] for row in public["observations"] if row["series"] in (PE, CN10Y)]
    text = f"{erp['period_date']} 沪深300股债估值代理利差 {erp['current']:.2%}。"
    if erp["change"] is not None:
        text += f"盈利收益率变动 {erp['delta_ep']:+.2%}，国债收益率变动贡献 {erp['negative_delta_y10y']:+.2%}。"
    rank = erp["seven_years"]["percentile"]
    if rank is not None:
        text += f"最近七年月末可比样本分位 {rank:.1%}。"
    findings = [dict(dimension="估值与直接驱动", kind="fact", evidence_refs=refs, statement=text)]
    for key, reading in public["precomputed_metrics"]["other_readings"].items():
        if key in RISK:
            refs = [r["id"] for r in public["observations"] if r["series"] == key
                    and r["period_date"] == reading["period_date"]]
            findings.append(dict(dimension="外部不确定性", kind="fact", evidence_refs=refs,
                                 statement=f"{reading['period_date']} {key.split(':')[1].upper()} 为 "
                                           f"{reading['value']} {reading['unit']}。"))
    return findings


def has_core(scenario_id, metrics):
    if scenario_id == "market_mid":
        return any(metrics["series"].get(key, {}).get("comparable_months", 0) >= 12 for key in (CREDIT, DEMAND))
    if scenario_id == "market_long":
        return bool(metrics.get("erp"))
    return bool(metrics)

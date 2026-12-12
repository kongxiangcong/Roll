"""Stock snapshot comparisons on consecutive exchange sessions and historical memberships."""
from collections import defaultdict
from math import prod
import re

from roll.v3.industry_sources import INDUSTRIAL_METALS, STOCK as JIANGXI_COPPER
from roll.v3.market_research import _coverage, _daily_return, _effective, _number, _windows
from roll.market.calendar import lookback_sessions
from roll.v3.research_short import _dependency


WINDOWS = (1, 5, 20, 60, 120)
STOCK_DEPENDENCIES = [
    _dependency("daily_bar", "个股相对表现", True, 121, "元", "原始收盘、换手率与成交额"),
    _dependency("index:000300.SH", "沪深300基准", False, 121, "点", "指数收盘"),
    _dependency("adjustment_factor", "公司行动", False, 121, "乘数与偏移", "除权日参考价", "权益生效日"),
    {**_dependency("industry_membership", "历史申万归属", False, 121, "行业代码", "带有效期的申万成分", "归属变更"),
     "history_start": "1900-01-01"},
    _dependency("commodity:copper", "铜价", False, 121, "元/吨", "同口径铜价", "旬度公布"),
]


def calculate_stock(rows, calendar_extension=()):
    observations = defaultdict(dict)
    memberships = []
    for row in rows:
        if row["series"] == "industry_membership":
            memberships.append({**row["value"], "symbol": row["symbol"], "id": row["id"]})
        else:
            observations[row["series"]][row["period_date"]] = {**row, "payload": row["value"],
                "unit": row["unit"] if isinstance(row["unit"], dict) else {}}
    bars = observations["daily_bar"]
    if not bars:
        return {}
    days = lookback_sessions(max(bars), 121, calendar_extension)
    adjustments = observations["adjustment_factor"]
    stock = _windows(days, bars, adjustments, WINDOWS)
    benchmark = _windows(days, observations["index:000300.SH"], {}, WINDOWS)
    daily_factors, sector_factors, membership_gaps = [], [], []
    for previous, day in zip(days, days[1:]):
        if _effective(bars.get(previous)) and _effective(bars.get(day)):
            ratio, basis = _daily_return(float(bars[previous]["value"]["close"]), bars[day], adjustments.get(day))
            daily_factors.append(dict(date=day, factor=ratio, basis=basis, bar_id=bars[day]["id"],
                                      previous_id=bars[previous]["id"], adjustment_id=adjustments.get(day, {}).get("id")))
        covering = [m for m in memberships if m["effective_start"] <= day <= (m.get("effective_end") or days[-1])]
        detail = [m for m in covering if m.get("level", 2) == 2]
        codes = {m["index_symbol"] for m in detail or [m for m in covering if m.get("level") == 1]}
        if len(codes) != 1:
            if membership_gaps and membership_gaps[-1]["end"] == previous:
                membership_gaps[-1]["end"] = day
            else:
                membership_gaps.append(dict(start=day, end=day))
        industry = observations["industry:" + next(iter(codes))] if len(codes) == 1 else {}
        sector_factors.append(_daily_return(float(industry[previous]["value"]["close"]), industry[day], None)[0]
                              if _effective(industry.get(previous)) and _effective(industry.get(day)) else None)
    windows = {}
    for n in WINDOWS:
        s, b = stock[str(n)].get("return"), benchmark[str(n)].get("return")
        segment = sector_factors[-n:]
        i = prod(segment)-1 if len(segment) == n and None not in segment else None
        windows[str(n)] = dict(stock=s, industry=i, benchmark=b,
            stock_minus_industry=s-i if s is not None and i is not None else None,
            stock_minus_benchmark=s-b if s is not None and b is not None else None)
    latest = bars[days[-1]]["value"]
    amount = _number(latest.get("amount"))
    mean = stock["20"].get("average_amount")
    return dict(basis_date=days[-1], windows=windows, daily_factors=daily_factors, memberships=memberships,
                membership_gaps=membership_gaps,
                turnover_rate=_number(latest.get("turnover_rate")), amount_to_mean20=amount/mean if mean and amount is not None else None,
                max_drawdown_60=stock["60"].get("max_drawdown"),
                coverage=_coverage(days[0], days[-1], days, [], bars, [], symbol=next(iter(bars.values()))["symbol"], windows=WINDOWS))


def financial_sections(materials):
    for material in materials:
        for section in material.get("sections", []):
            if (section["kind"] in ("segment", "financial", "operations") or
                    any(term in section["title"] + material["title"] for term in
                        ("财报", "半年报", "年报", "年度报告", "季度报告", "分部", "主营", "财务"))):
                yield material, section


def disclosure_gap():
    return dict(series="stock:financial_disclosure", question="主营及分部经营", required=False,
                blocking=False, reason="source_unconnected", treatment="limit_scope",
                required_evidence="导入公开财报的主营分部表和经营讨论，注明披露来源、页码、表号和单位。")


def stock_findings(public):
    m = public["precomputed_metrics"]
    if not m.get("windows"):
        return [dict(dimension="公开材料", kind="fact", evidence_refs=[material["id"]],
                     statement="已取得《" + material["title"] + "》，行情不参与本次核对。")
                for material in public["materials"] if material.get("title")][:3]
    windows = m["windows"]
    if public["target_type"] == "industry":
        refs = [r["id"] for r in public["observations"] if r["series"].startswith("industry:")]
        return [dict(dimension="行业收益", kind="fact", evidence_refs=refs,
                     statement=f"行业指数截至 {m['basis_date']} 的五日收益为 {_pct(windows['5']['industry'])}。")]
    window = windows["5"]
    refs = [r["id"] for r in public["observations"] if r["series"] != "commodity:copper"]
    findings = [dict(dimension="相对表现", kind="fact", evidence_refs=refs,
                 statement=(f"截至 {m['basis_date']}，个股五日收益 {_pct(window['stock'])}，"
                            f"对同期行业及沪深300的收益差分别为 {_pct(window['stock_minus_industry'])} 和 "
                            f"{_pct(window['stock_minus_benchmark'])}。"
                            f"窗口内有效收盘 {m['coverage']['effective_count']}/{m['coverage']['expected_count']} 日。"))]

    copper = [r for r in public["observations"] if r["series"] == "commodity:copper"]
    if copper:
        latest = max(copper, key=lambda row: row["period_date"])
        findings.append(dict(dimension="产业价格", kind="fact", evidence_refs=[latest["id"]],
                             statement=f"{latest['period_date']} 铜价读数 {latest['value']}，口径 {latest['unit']}。"))
    return findings


def _pct(value):
    return "覆盖不足" if value is None else f"{value * 100:.2f}%"


def initial_hypotheses(public):
    question = public.get("question") or ""
    memberships = public["precomputed_metrics"].get("memberships", [])
    tags = ["industry:" + m["index_symbol"] for m in memberships if m["effective_start"] <= public["basis_date"]
            <= (m.get("effective_end") or public["basis_date"])]
    copper_context = (not question and public["target_id"] == JIANGXI_COPPER and
                      (f"industry:{INDUSTRIAL_METALS}" in tags or
                       any(row["series"] == "commodity:copper" for row in public["observations"]) or
                       any("铜" in section["markdown"] for _, section in financial_sections(public["materials"]))))
    topics = []
    if copper_context or ("自产" in question and "铜" in question):
        topics.append(("mine-margin", "自产矿是否受益铜价？", "自产铜精矿分部毛利随铜价上升", "分部毛利下降或披露显示价格收益被成本抵消"))
    if copper_context or "外购" in question or "TC/RC" in question.upper():
        topics.append(("smelting-margin", "外购精矿冶炼毛利能否抵御 TC/RC 下行压力？", "加工费下行时冶炼分部仍能保持毛利",
                       "加工费下降且冶炼利润受压"))
    if not topics:
        topics.append(("relative-performance", question or "相对行业表现能否延续？", "后续同窗相对收益持续改善",
                       "后续同窗相对收益转弱"))
    return [dict(id=key, proposition=prop, status="pending_evidence", expected_signal=signal,
                 counter_evidence_condition=counter, depends_on=sorted(set(tags)),
                 next_check_event="下期公开财报的主营分部表与经营讨论" if key != "relative-performance" else "下一完整交易日行情")
            for key, prop, signal, counter in topics]


def stock_recheck(public):
    excerpts = [(material, section, line.strip()) for material, section in financial_sections(public["materials"])
                if material["id"] in public["changed_material_ids"]
                for line in re.split(r"[。；\n]", section["markdown"]) if line.strip()]
    hypotheses, findings = [], []
    for previous in public["active_hypotheses"]:
        hypothesis = {**previous, "status": "pending_evidence"}
        for material, section, body in excerpts:
            if previous["id"] == "smelting-margin" and "已停止外购精矿冶炼" in body:
                status = "falsified"
            elif previous["id"] == "mine-margin" and "自产" in body and "铜" in body:
                if any(term in body for term in ("毛利增长", "毛利上升", "毛利增加", "毛利提升")):
                    status = "supported"
                elif any(term in body for term in ("毛利下降", "毛利减少", "毛利下滑")):
                    status = "weakened"
                else:
                    continue
            elif (previous["id"] == "smelting-margin" and re.search(r"(?:加工费|TC/RC)(?:同比|环比|水平|持续|明显|大幅|进一步|\s)*(?:下降|下行|下滑|走低|减少)", body, re.I)
                  and any(term in body for term in ("受到挤压", "利润受压", "利润下降", "毛利下滑"))):
                status = "weakened"
            else:
                continue
            findings.append(dict(dimension="反证" if status in ("weakened", "falsified") else "分部披露", kind="interpretation",
                                 statement=f"{section['title']}（{section['locator']}）：{body}",
                                 evidence_refs=[material["id"]], hypothesis_ids=[previous["id"]]))
            rank = {"pending_evidence": 0, "supported": 1, "weakened": 2, "falsified": 3}
            if rank[status] > rank[hypothesis["status"]]:
                hypothesis["status"] = status
        hypotheses.append(hypothesis)
    findings.sort(key=lambda f: f["dimension"] != "反证")
    return findings, hypotheses


def calculate_industry(rows, calendar_extension=()):
    quotes = {row["period_date"]: {"payload": row["value"], "unit": row["unit"] if isinstance(row["unit"], dict) else {}}
              for row in rows if row["series"].startswith("industry:")}
    if not quotes:
        return {}
    days = lookback_sessions(max(quotes), 121, calendar_extension)
    windows = _windows(days, quotes, {}, WINDOWS)
    return dict(basis_date=days[-1], windows={w: {"industry": v.get("return")} for w, v in windows.items()},
                memberships=[{**r["value"], "symbol": r["symbol"], "id": r["id"]}
                             for r in rows if r["series"] == "industry_membership"])

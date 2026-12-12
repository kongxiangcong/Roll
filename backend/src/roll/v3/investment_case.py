"""Public, reproducible valuation sensitivity and ex-ante judgment review."""
from decimal import Decimal, ROUND_HALF_UP
import re
from typing import Literal

from pydantic import Field

from roll.v3.research_harness import Contract


class ScenarioAssumptions(Contract):
    per_share: float
    multiple: float
    condition: str = Field(min_length=1)


class ValuationInputs(Contract):
    metric: Literal["PE", "PS", "PB"]
    anchor_id: str
    anchor_value: str
    anchor_label: str
    assumptions: str
    alternative: str
    hurdle_pct: float
    downside: ScenarioAssumptions
    central: ScenarioAssumptions
    upside: ScenarioAssumptions


class Revision(Contract):
    verdict: Literal["initial", "unchanged", "strengthened", "weakened", "reversed", "unresolved"]
    prior_test: str
    explanation: str
    evidence_refs: list[str]


class CapitalArgument(Contract):
    choice: Literal["candidate", "alternative", "cash", "unresolved"]
    advantage: str = Field(min_length=1)
    failure: str = Field(min_length=1)
    required_signal: str = Field(min_length=1)
    evidence_refs: list[str] = Field(min_length=1)


VALUATION_PROMPT = (
    "若有 valuation_close 且问题涉及资金取舍，构建 valuation_inputs，缺乏基础可返回 null。"
    "以今天起12个月后的价格做情景压力测试。给出同一口径的下行、基准、上行条件，不能按现价倒推三组数。"
    "每种给出每股指标假设 per_share（元/股）与估值倍数 multiple，二者均为正，三组价格严格递增。"
    "盈利可持续用 PE（正常化全年每股收益），亏损或微利用 PS（全年每股收入）或 PB（期末每股净资产），"
    "必须说明利润率或ROE如何支撑倍数。anchor_id 必须是本公司材料ID，anchor_value 逐字复制其中一个关键原始数字"
    "（保留小数与千分位，不带单位），anchor_label 写期间、单位、指标和原页。assumptions 说明从披露到每股预测的算式、"
    "股数口径、周期、稀释和倍数依据，不能把假设伪装成事实。现金严格按0%（零息）计算，不得另设非零现金回报。"
    "alternative 只写一种非现金替代资产或宽基及风险差异，"
    "hurdle_pct 是该替代方案的12个月假设收益门槛，按百分数填，说明假设理由。由系统复算，勿把门槛说成预测。"
)

DECISION_PROMPT = (
    "next_check 只写经营和披露核验时点。不要自行填写收益复盘日期，系统从交付后的首个完整交易日开盘起算。"
    "统一用零息现金衡量保本，替代资产收益只作假设。若上版口径冲突要指出。"
    "PS 模型中请用 reverse_margins 检验利润率是否有历史或业务依据，主动挑战给定倍数，"
    "说明什么情况下市场可能是对的。不可将估值压力测试当作股价预测或直接推导20日涨跌。"
    "请用 capital_argument 回答：如果今天没有持仓，同一笔可自由支配的钱，未来12个月为什么该给这家公司？"
    "候选公司、替代资产、现金或未决，明确只能优先选其一，写明风险补偿、胜过另一选择需要的现实条件、"
    "最大反例、可以触发改变的可观察信号和原件引用。引用须包含估值基数原件。不能仅用品牌或乐观情景推论有超额回报。"
    "没有证据支撑基准倍数和每股指标就保留未决，不能给假设分配伪精确概率。"
    "先读 valuation_test，若已计算则在 valuation 解释哪个经营变量必须兑现，区分每股盈利和营收、倍数和经营改善。"
    "alternatives 比较下行情景损失、守住现金和超过替代门槛需要什么，12个月假设不替代20日观点。"
    "估值不足仍给经营判断及可验证的补证条件，不给无来源目标价。"
    "review 是纠错记录。对照 prior_case 中上次证伪条件及到期核验，说明哪条判断错了、为何修正或维持。"
    "首次 verdict=initial。持有旧观点本身不算新证据，判断改变须引用本轮证据。"
    "区分新披露与旧材料补读，短期行情判断错误不直接证伪经营假设。"
)


def _rounded(value, digits=2):
    return float(value.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP))


def valuation_test(public, proposed):
    price = public.get("valuation_close")
    if not price or not proposed:
        return {"status": "unavailable", "reason": "没有已核收盘价" if not price else "未形成有据的估值假设"}
    item = next((m for m in public["materials"] if m["id"] == proposed["anchor_id"]
                 and m.get("symbol") == public["target_id"] and not m.get("unverified_table")), None)
    raw = proposed["anchor_value"].strip()
    if (not item or not re.fullmatch(r"-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?", raw)
            or not re.search(r"(?<![\d.,-])" + re.escape(raw) + r"(?![\d.,])", item.get("content", ""))):
        return {"status": "unverified", "reason": "未在本公司可读原文中定位估值基数，请先核对指标、期间和单位"}
    p, h = Decimal(str(price["price"])), Decimal(str(proposed["hurdle_pct"]))
    if not (0 < p < 10**8 and -100 < h <= 1000):
        return {"status": "unverified", "reason": "价格或替代收益门槛无法比较"}
    target = p * (1 + h / 100)
    rows, last = [], Decimal(0)
    for key, name in (("downside", "下行"), ("central", "基准"), ("upside", "上行")):
        case = proposed[key]
        unit, multiple = Decimal(str(case["per_share"])), Decimal(str(case["multiple"]))
        if not (0 < unit <= 10**6 and 0 < multiple <= 10**5 and unit*multiple > last):
            return {"status": "unverified", "reason": "情景价格次序或每股口径冲突，不能据此比较"}
        last = unit * multiple
        change = (last / p - 1) * 100
        rows.append(dict(**case, name=name, price=_rounded(last), return_pct=_rounded(change),
                         excess_pp=_rounded(change-h), cash_break_even=_rounded(p/multiple, 4),
                         alternative_break_even=_rounded(target/multiple, 4),
                         multiple_break_even=_rounded(p/unit)))
    metric = {"PE": "每股收益", "PS": "每股收入", "PB": "每股净资产"}[proposed["metric"]]
    # Vary operating performance and the exit multiple independently.
    grid = [[_rounded(Decimal(str(a["per_share"])) * Decimal(str(b["multiple"]))) for b in rows] for a in rows]
    stronger = max(p, target)
    floor = Decimal(str(rows[0]["per_share"])) * Decimal(str(rows[0]["multiple"]))
    threshold = (stronger - floor) / (last - floor)
    margins = []
    if proposed["metric"] == "PS":
        sales = Decimal(str(rows[1]["per_share"]))
        for pe in (20, 30, 40):
            margins.append(dict(pe=pe, cash_pct=_rounded(100*p/(pe*sales)),
                                alternative_pct=_rounded(100*target/(pe*sales))))
    for r in rows:
        value = Decimal(str(r["per_share"])) * Decimal(str(r["multiple"]))
        r["vs_cash_per_10000"] = _rounded((value-p) / p * 10000)
        r["vs_alternative_per_10000"] = _rounded((value-target) / p * 10000)
    return dict(status="computed", metric=metric, method=proposed["metric"], anchor_id=item["id"],
                anchor_value=raw, anchor_label=proposed["anchor_label"], source=item["locator"],
                assumptions=proposed["assumptions"], reference_price=float(p), trade_date=price["trade_date"],
                alternative=proposed["alternative"], hurdle_pct=float(h), hurdle_price=_rounded(target),
                rows=rows, sensitivity=grid,
                reverse_margins=margins, cash_pct=0,
                stress="upside_short" if threshold>1 else "downside_clears" if threshold<0 else "crosses",
                upside_weight_pct=_rounded(threshold*100) if 0 <= threshold <= 1 else None,
                stronger_hurdle=_rounded(stronger),
                central_clears=rows[1]["vs_cash_per_10000"] > 0 and rows[1]["vs_alternative_per_10000"] > 0,
                basis="12 个月价格情景。现金按零息，替代门槛为假设，不计股息、税费及交易成本。")


def capital_check(public, reply):
    argument = reply.get("capital_argument")
    case = public.get("valuation_test") or {}
    if not argument:
        return None
    refs = set(argument["evidence_refs"])
    if refs.difference(public["evidence_ids"]):
        raise ValueError("资金取舍引用了未冻结的证据")
    company = any(m["id"] in refs and m.get("symbol") == public["target_id"]
                  and not m.get("unverified_table") for m in public["materials"])
    limits = []
    if not company:
        limits.append("未引用本公司可读原件")
    if case.get("status") != "computed":
        limits.append("缺少可复算的经营与估值情景")
    elif case["anchor_id"] not in refs:
        limits.append("资金判断未引用估值基数原件")
    elif case.get("stress") == "upside_short":
        limits.append("上行情景也未超过现金和替代资产中较高的门槛")
    elif not case["central_clears"]:
        limits.append("基准情景未同时超过现金和替代资产门槛")
    core = [h for h in reply["hypotheses"] if h["role"] == "core"]
    if any(h["status"] in ("weakened", "falsified") for h in core):
        limits.append("持有的核心前提已削弱或被证伪")
    elif not core or any(h["status"] != "supported" for h in core):
        limits.append("核心前提尚未全部获得支持")
    elif any(not any(h["id"] in f["hypothesis_ids"] and set(f["evidence_refs"]) & refs
                     for f in reply["findings"]) for h in core):
        limits.append("核心前提与资金选择缺少共同的可核依据")
    preferred = argument["choice"]
    if preferred == "candidate" and limits:
        preferred = "unresolved"
    return dict(**argument, preferred=preferred, limits=limits)


def prior_case(service, previous):
    from roll.v3.holding_evaluation import effectiveness

    payload = previous["payload"]
    evaluation = effectiveness(service, previous["target_id"]) if previous["purpose"] == "LIVE_RUN" else {}
    latest = next((r for r in evaluation.get("rows", []) if r["result_id"] == previous["result_id"]), {})
    return dict(delivered_at=previous["delivered_at"], assessment=payload.get("assessment"),
                capital_argument=payload.get("capital_argument"),
                last_annual=(evaluation.get("last_annual") or {}).get("detail"),
                valuation=previous["public_input"].get("valuation_test"), outcome=latest.get("detail"),
                last_mature=(evaluation.get("latest_mature") or {}).get("detail"),
                core=[h for h in payload["hypotheses"] if h.get("role") == "core"])


def reconcile(public, reply):
    """Do not turn a changed price or a newly read old report into a new disclosure."""
    from roll.v3.storage import instant

    review = reply.get("review")
    prior = public.get("prior_case")
    if not prior:
        return {"verdict": "initial", "explanation": "首次研究，保留今天的判断供后续核对。"}
    refs = set((review or {}).get("evidence_refs", []))
    if refs.difference(public["evidence_ids"]):
        raise ValueError("判断修正引用了未冻结的证据")
    if not review or review["verdict"] == "initial" or not refs:
        return {"verdict": "unresolved", "explanation": "尚未完成对上次判断的证据核对"}
    cutoff = instant(prior["delivered_at"])
    fresh, reread = [], []
    for item in public["materials"]:
        if item["id"] not in refs or item["id"] in public.get("prior_material_ids", []):
            continue
        when = item.get("disclosed_at")
        (fresh if when and instant(when) > cutoff else reread).append(item["id"])
    before, after = prior.get("assessment") or {}, reply["assessment"]
    old = (prior.get("valuation") or {})
    new = public.get("valuation_test") or {}
    attribution = None
    if old.get("status") == new.get("status") == "computed" and old["method"] == new["method"]:
        a, b = old["rows"][1], new["rows"][1]
        u, v = Decimal(str(a["per_share"])), Decimal(str(b["per_share"]))
        x, y = Decimal(str(a["multiple"])), Decimal(str(b["multiple"]))
        attribution = dict(operations=_rounded((v-u)*x), multiple=_rounded(v*(y-x)),
                           price=_rounded(Decimal(str(new["reference_price"]))-Decimal(str(old["reference_price"]))))
    return dict(**review, new_disclosures=fresh, further_reading=reread, attribution=attribution,
                before=before.get("stance"), after=after["stance"], previous_test=before.get("thesis_breaker"),
                previous_check=before.get("next_check"), previous_outcome=prior.get("outcome"))


"""Versioned public research scenarios and their read-only delivery contract."""
from dataclasses import dataclass
from typing import Callable, Literal

from pydantic import Field

from roll.v3.research_harness import Contract, Gap
from roll.v3.research_horizons import (LONG_DEPENDENCIES, MID_DEPENDENCIES, calculate_long, calculate_mid,
                                       long_findings, mid_findings)
from roll.v3.research_stock import STOCK_DEPENDENCIES, calculate_stock, calculate_industry, stock_findings, initial_hypotheses, stock_recheck
from roll.v3.research_short import SHORT_DEPENDENCIES, calculate_short, short_findings


class Finding(Contract):
    dimension: str
    statement: str
    kind: Literal["fact", "interpretation"]
    evidence_refs: list[str] = Field(min_length=1)
    hypothesis_ids: list[str] = Field(default_factory=list, description="本判断直接支持、削弱或证伪的本版假设 ID")


class Hypothesis(Contract):
    id: str
    proposition: str
    status: Literal["pending_evidence", "supported", "weakened", "falsified"]
    expected_signal: str
    counter_evidence_condition: str
    depends_on: list[str]
    next_check_event: str


class Difference(Contract):
    previous_result_id: str | None
    change_type: str
    changed_points: list[str]
    unchanged_points: list[str]


class ScenarioReply(Contract):
    scenario_id: str
    prompt_version: str
    headline: str
    findings: list[Finding]
    hypotheses: list[Hypothesis]
    diff_from_previous: Difference
    gaps: list[Gap]


@dataclass(frozen=True)
class Scenario:
    scenario_id: str
    dependencies: list
    calculate: Callable
    prompt: str
    prompt_version: str
    calc_version: str
    depends_on: tuple[str, ...]


SCENARIO_BASE = (
    "仅使用本次输入 JSON 中提供的 precomputed_metrics、observations、materials 与 gaps 回答问题，严禁心算或编造外部事实。"
    "输出的 scenario_id 与 prompt_version 须与输入一致；findings[].evidence_refs 必须且只能引用输入 evidence_ids 中的确切字符串 ID，"
    "严禁自造或改写 ID；严格区分 fact 与 interpretation；hypotheses[].depends_on 仅从 allowed_dependencies 选取。"
)

SHORT = Scenario("market_short", SHORT_DEPENDENCIES, calculate_short,
                 "先比较指数、风格剪刀差和参与广度是否背离，广度解释仅限声明的池。"
                 "再核对资金数据，注明融资所属交易日与 T+1 可见性。ETF 净申赎估算含实物申赎，"
                 "不做等额现金或资金主体归因。缺少资金读数时保留有依据的广度结论。"
                 "使用冻结证据 ID，区分事实、解释与待核实假设。" + SCENARIO_BASE,
                 "market_short@v1", "market_short@v1", tuple(d["series"] for d in SHORT_DEPENDENCIES))
MID = Scenario("market_mid", MID_DEPENDENCIES, calculate_mid,
               "分列信用、需求印证、传导时滞及相对上版变化。缺一端标传导待核验。政策仅提措施、对象及生效时点。" + SCENARIO_BASE,
               "market_mid@v1", "market_mid@v1", tuple(d["series"] for d in MID_DEPENDENCIES))
LONG = Scenario("market_long", LONG_DEPENDENCIES, calculate_long,
                "说明股债估值代理利差位置、走阔收窄及直接驱动，单列外部不确定性；高分位不能推断见底或胜率。" + SCENARIO_BASE,
                "market_long@v1", "market_long@v1", tuple(d["series"] for d in LONG_DEPENDENCIES))
STOCK_INITIAL = Scenario("stock_initial", STOCK_DEPENDENCIES, calculate_stock,
                         "描述同窗相对表现和覆盖，经营判断须引用可读披露。提出一至三条可证伪跟踪假设。" + SCENARIO_BASE,
                         "stock_initial@v1", "stock@v1", ("macro:tsf_yoy", "macro:pmi_new_orders", "commodity:copper"))
STOCK_RECHECK = Scenario("stock_recheck", STOCK_DEPENDENCIES, calculate_stock,
                         "先找不利证据，再逐条对照活跃假设、预期信号与证伪条件。引用新材料位置，"
                         "给出 supported/weakened/falsified/pending_evidence、变化及下次核对事件。缺新依据时保持待查。" + SCENARIO_BASE,
                         "stock_recheck@v1", "stock@v1", STOCK_INITIAL.depends_on)
INDUSTRY_CONTEXT = Scenario("industry_context", [d for d in STOCK_DEPENDENCIES if d["series"] in ("daily_bar", "industry_membership")],
                            calculate_industry, "说明行业指数同窗收益及历史成分覆盖。" + SCENARIO_BASE, "industry_context@v1", "industry@v1", ())
SCENARIOS = {s.scenario_id: s for s in (SHORT, MID, LONG, STOCK_INITIAL, STOCK_RECHECK, INDUSTRY_CONTEXT)}


class OfflineExecutor:
    model_id = "offline@v1"

    def __init__(self):
        self.calls = 0

    def __call__(self, request):
        self.calls += 1
        public = request["public_input"]
        is_short = public["scenario_id"] == "market_short"
        headlines = {"stock_recheck": "个股反证重核", "industry_context": "行业研究上下文", "stock_initial": "个股初次研究", "market_short": "短期市场环境简报", "market_mid": "中期市场环境简报", "market_long": "长期市场环境简报"}
        find = {"stock_recheck": stock_findings, "industry_context": stock_findings, "stock_initial": stock_findings, "market_short": short_findings, "market_mid": mid_findings, "market_long": long_findings}
        findings = find[public["scenario_id"]](public)
        hypotheses = []
        if public["scenario_id"] == "stock_initial":
            hypotheses = initial_hypotheses(public)
        elif public["scenario_id"] == "stock_recheck":
            disclosures, hypotheses = stock_recheck(public)
            hypotheses = [{k: v for k, v in h.items() if k != "role"} for h in hypotheses]
            findings = disclosures + findings
        if is_short and findings:
            findings.append(dict(dimension="参与范围", kind="interpretation",
                                 evidence_refs=findings[0]["evidence_refs"],
                                 statement="指数表现需与池内可比家数和风格差核对，覆盖限于冻结范围。"))
            hypotheses.append(dict(id="breadth-confirmation", proposition="指数走势能否得到参与广度印证？",
                                   status="pending_evidence", expected_signal="池内上涨占比与指数同向",
                                   counter_evidence_condition="指数走高而多数可比股票下跌",
                                   depends_on=["market:breadth"], next_check_event="下个交易日池内可比收盘"))
        return dict(scenario_id=public["scenario_id"], prompt_version=public["prompt_version"],
                    headline="离线模板 · " + headlines[public["scenario_id"]], findings=findings, hypotheses=hypotheses,
                    diff_from_previous=dict(previous_result_id=public["parent_result_id"],
                                            change_type=public["decision_reason"],
                                            changed_points=public.get("changed_points", []), unchanged_points=[]),
                    gaps=[{k: gap[k] for k in ("reason","required_evidence","blocking")} for gap in public["gaps"]])

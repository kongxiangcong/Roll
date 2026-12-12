from types import SimpleNamespace
import json

import pytest

from roll.v3.codex_research import MODEL, configure_model
from roll.v3.investment_case import capital_check, reconcile, valuation_test
from roll.v3.holding_research import Challenge


def inputs():
    def scenario(unit, multiple):
        return dict(per_share=unit, multiple=multiple, condition="经营假设")
    return dict(metric="PS", anchor_id="report", anchor_label="营业收入", anchor_value="12,000",
                assumptions="收入除以股数", alternative="沪深300", hurdle_pct=10,
                downside=scenario(2, 3), central=scenario(2.5, 4), upside=scenario(3, 5))


def facts():
    return dict(target_id="002292.SZ", evidence_ids=["report"], valuation_close={"price":10,"trade_date":"2026-12-11"},
                materials=[dict(id="report", symbol="002292.SZ", content="营业收入 12,000 元", locator="p1",
                                disclosed_at="2026-12-01")])


def test_valuation_asks_what_has_to_be_true():
    v = valuation_test(facts(),inputs())
    assert v["sensitivity"] == [[6,8,10],[7.5,10,12.5],[9,12,15]]
    assert [r["vs_alternative_per_10000"] for r in v["rows"]] == [-5000,-1000,4000]
    assert v["rows"][1]["alternative_break_even"] == 2.75
    assert v["rows"][1]["cash_break_even"] == 2.5
    assert v["upside_weight_pct"] == 55.56
    assert not v["central_clears"]
    assert v["reverse_margins"][0] == dict(pe=20,cash_pct=20,alternative_pct=22)


@pytest.mark.parametrize("failure", ["source","quote","order","period"])
def test_no_spurious_target(failure):
    f, p = facts(), inputs()
    if failure == "source":
        f["materials"][0]["symbol"]="600150.SH"
    if failure == "quote":
        f.pop("valuation_close")
    if failure == "order":
        p["central"]["per_share"] = 4
    if failure == "period":
        p["anchor_value"]="2,000"
    assert "rows" not in valuation_test(f,p)


def test_preference_requires_outperformance_and_original():
    f, p = facts(), inputs()
    reply = dict(capital_argument=dict(choice="candidate",evidence_refs=["report"]),
                 findings=[dict(hypothesis_ids=["sales"],evidence_refs=["report"])],
                 hypotheses=[dict(role="core",status="supported",id="sales")])
    f["valuation_test"] = valuation_test(f,p)
    assert capital_check(f,reply)["preferred"]=="unresolved"
    p["central"]["multiple"]=5
    f["valuation_test"]=valuation_test(f,p)
    assert capital_check(f,reply)["preferred"]=="candidate"
    f["valuation_test"]["anchor_id"]="different"
    assert capital_check(f,reply)["preferred"]=="unresolved"
    f["valuation_test"]["anchor_id"]="report"
    reply["hypotheses"]=[dict(role="core",status="falsified")]
    assert capital_check(f,reply)["preferred"]=="unresolved"
    reply["capital_argument"]["evidence_refs"]=["invented"]
    with pytest.raises(ValueError):
        capital_check(f,reply)


def test_revision_separates_rereads_price_and_assumptions():
    f,p = facts(),inputs()
    f["prior_case"]=dict(delivered_at="2026-12-10", valuation=valuation_test(f,p))
    p["central"].update(multiple=5,per_share=2.6)
    f["valuation_close"]["price"]=11
    f["valuation_test"]=valuation_test(f,p)
    diff=reconcile(f,dict(review=dict(evidence_refs=["report"],verdict="weakened"),assessment=dict(stance="wait")))
    assert not diff["new_disclosures"] and diff["further_reading"]==["report"]
    assert diff["attribution"] == dict(operations=.4,multiple=2.6,price=1)


def test_cached_model_changes_do_not_change_running_research(tmp_path,monkeypatch):
    assert MODEL=="gpt-6.3-astra"
    monkeypatch.setenv("CODEX_HOME",str(tmp_path))
    cache=tmp_path/"models_cache.json"
    cache.write_text(json.dumps({"models":[{"slug":MODEL}]}))
    run=lambda *a,**k:SimpleNamespace(stdout=b'{"models":[]}',returncode=0)
    source=configure_model("codex",tmp_path,{},run,"",Challenge,web=True)
    pin=(source,(tmp_path/"catalog.json").read_bytes())
    cache.write_text("{}")
    configure_model("codex",tmp_path,{},run,"",Challenge,pinned=pin)
    model=json.loads((tmp_path/"catalog.json").read_text())["models"][0]
    assert model["slug"]==MODEL and model["supports_search_tool"] is False


def test_one_year_uses_actual_next_open_and_same_window(tmp_path):
    from roll.v3.holding_evaluation import _capital_outcome
    from roll.v3.storage import instant, sessions
    from roll.v3.market import append_observations
    from roll.v3.research_pipeline import ResearchService
    from test_holding_evaluation import bar

    days = list(sessions("2025-10-15","2026-10-15"))
    entry = dict(result_id="r1", preference="cash", symbol="002292.SZ", watermark=0, hurdle=8)
    service = ResearchService(tmp_path)
    now = instant("2026-10-15T15:30:00+08:00")
    def score(as_of):
        with service.database() as db:
            return _capital_outcome(db,entry,days[0],as_of,set())
    assert score(instant("2026-10-15T14:59:00+08:00"))["status"]=="pending"
    append_observations(tmp_path,[bar(day,entry["symbol"],"11") for day in days])
    assert score(now)["status"]=="unverified"
    append_observations(tmp_path,[bar(day,"000300.SH","12") for day in days])
    result=score(now)
    assert result["status"]=="mature"
    assert (result["vs_cash"],result["vs_index"],result["vs_assumption"])==(1000,-1000,200)


def test_refresh_exact_model_in_isolated_home(tmp_path,monkeypatch):
    from roll.v3 import codex_research
    monkeypatch.setenv("CODEX_HOME",str(tmp_path))
    monkeypatch.setattr(codex_research,"attach_login",lambda home,env:None)
    def run(cmd, **kwargs):
        models = [] if "--bundled" in cmd else [{"slug":MODEL}]
        return SimpleNamespace(stdout=json.dumps(dict(models=models)),returncode=0)
    assert configure_model("codex",tmp_path,{"CODEX_HOME":str(tmp_path)},run,"",Challenge)=="refreshed"


def test_weekend_research_reaches_weekly_without_fabricating_daily_bars(tmp_path, monkeypatch):
    from datetime import datetime
    from roll.v3 import holding_review
    from roll.v3.research_pipeline import ResearchService

    current = dict(result_id="weekend", capital_argument={"preferred": "unresolved"})
    monkeypatch.setattr(holding_review, "_research", lambda *args: current)
    service = ResearchService(tmp_path, clock=lambda: datetime.fromisoformat("2026-12-12T16:00:00+08:00"))
    report = holding_review.review(service, "002292.SZ", period="weekly")
    assert report["research"] == current
    assert not report["days"] and len(report["missing_days"]) == 5


from roll.v3.research_pipeline import OfflineExecutor, ResearchService
from test_pipeline_short import observation


def test_display_confirmation_archives_only_closed_hypotheses_and_keeps_replay(tmp_path):
    day = "2026-07-03"
    rows = [observation("daily_bar", day, {"close": 100, "amount": 20}, {"price": "CNY"})]
    offline = OfflineExecutor()

    def execute(request):
        reply = offline(request)
        reply["hypotheses"] = [
            dict(id=label, proposition=label, status=status, expected_signal="分部利润同比上升",
                 counter_evidence_condition="利润下降", depends_on=[], next_check_event="半年报")
            for label, status in (("falsified", "falsified"), ("fulfilled", "supported"), ("tracking", "supported"))]
        return reply

    service = ResearchService(tmp_path, provider=lambda _: {"observations": rows}, executor=execute,
                              clock=lambda: day + "T18:00:00+08:00")
    args = dict(target_type="stock", target_id="600362.SH", as_of=day + "T18:00:00+08:00")
    result = service.run(**args)
    first = result["result_id"]
    assert len(service.active_hypotheses("600362.SH")) == 3
    receipt = service.confirm_display(first, fulfilled_ids=["fulfilled"])
    assert service.confirm_display(first) == receipt
    assert [h["id"] for h in service.active_hypotheses("600362.SH")] == ["tracking"]
    assert {r["hypothesis"]["id"] for r in service.hypothesis_history("600362.SH")} == {"falsified", "fulfilled"}
    rows[0] = dict(rows[0], value={"close": 101, "amount": 20})
    next_result = service.run(**args)
    assert [h["id"] for h in next_result["public_input"]["active_hypotheses"]] == ["tracking"]
    assert service.replay(first)["raw_reply"] == result["raw_reply"]


def test_earlier_stock_recheck_uses_hypotheses_open_at_its_cutoff(tmp_path):
    days = ["2026-07-01", "2026-07-02", "2026-07-03"]
    rows = [observation("daily_bar", day, {"close": 100 + i, "amount": 20}, {"price": "CNY"})
            for i, day in enumerate(days)]
    offline = OfflineExecutor()

    def execute(request):
        reply = offline(request)
        reply["hypotheses"] = [dict(id="margin", proposition="利润增加", status="supported",
              expected_signal="利润增加", counter_evidence_condition="利润下降", depends_on=[], next_check_event="半年报")]
        return reply

    service = ResearchService(tmp_path, provider=lambda _: {"observations": rows}, executor=execute,
                              clock=lambda: days[-1] + "T19:00:00+08:00")
    def stock(day):
        return service.run(target_type="stock", target_id="600362.SH", as_of=day + "T18:00:00+08:00")
    first = stock(days[0])
    future = stock(days[-1])
    service.confirm_display(future["result_id"], fulfilled_ids=["margin"])
    prior = stock(days[1])
    assert prior["parent_result_id"] == first["result_id"]
    assert [h["id"] for h in prior["public_input"]["active_hypotheses"]] == ["margin"]
    assert service.stock_status("600362.SH", as_of=days[0] + "T17:00:00+08:00")["consumed_waterline"] == 0

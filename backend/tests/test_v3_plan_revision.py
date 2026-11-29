"""The decision API preserves the basis and permissions of each same-session revision."""
from fastapi.testclient import TestClient

from roll.v3.web import create_app
from test_v3_decision_flow import clock, publish
from test_v3_plan import SYMBOL, _seed_trend


def post_plan(client, endpoint, request):
    response = client.post("/api/plans/" + endpoint, json=request)
    assert response.is_success, response.text
    plan, = response.json()["plans"]
    return plan


def test_recheck_preserves_referenced_research_and_both_plan_permissions(tmp_path, clock):
    version = _seed_trend(tmp_path, "paper")
    request = {"book_id": "paper", "symbols": [SYMBOL], "simulated": True, "strategy_versions": [version]}
    publish(tmp_path, "before", "watch", gate="unknown", extra="""strategy_whitelist: [old, keep]
invalidation_triggers:
  - {id: copper, threshold: 9}
  - {id: retired}""")
    with TestClient(create_app(tmp_path)) as client:
        first = post_plan(client, "recheck", request)
        assert first["revision_comparison"]["kind"] == "first"
        assert first["revision_comparison"]["previous"] is None
        clock[0] = "2026-11-27T17:01:00+08:00"
        publish(tmp_path, "after", "intact", extra=f"""strategy_whitelist: [{version}, keep]
invalidation_triggers:
  - {{id: copper, threshold: 8}}
  - {{id: added}}""", valid_until="2026-12-25T00:00:00+08:00")
        second = post_plan(client, "recheck", request)
        diff = second["revision_comparison"]
        before, after = diff["previous"], diff["current"]
        assert diff["kind"] == "revision"
        assert (before["plan_id"], after["plan_id"]) == (first["plan_id"], second["plan_id"])
        assert (before["dossier_version"], after["dossier_version"]) == ("before", "after")
        assert before["source_result_id"] is None
        assert (before["action"], before["quantity"], before["confirmable"]) == ("WATCH", 0, False)
        assert before["confirmation_status"] == "PENDING"
        changes = diff["research_changes"]
        assert set(changes) == {"fundamental_gate", "thesis_status", "strategy_whitelist", "invalidation_triggers", "valid_until"}
        assert changes["fundamental_gate"] == {"previous": "unknown", "current": "pass"}
        assert changes["thesis_status"] == {"previous": "watch", "current": "intact"}
        assert changes["valid_until"]["current"].startswith("2026-12-24")
        assert changes["strategy_whitelist"]["added"] == [version]
        assert changes["strategy_whitelist"]["removed"] == ["old"]
        triggers = changes["invalidation_triggers"]
        assert triggers["removed"] == [{"id": "retired"}]
        assert triggers["added"] == [{"id": "added"}]
        assert triggers["modified"] == [{"previous": {"id": "copper", "threshold": 9},
                                         "current": {"id": "copper", "threshold": 8}}]
        clock[0] = "2026-11-27T17:02:00+08:00"
        publish(tmp_path, "later", "broken")
        third = post_plan(client, "recheck", request)
        assert third["replaces_plan_id"] == second["plan_id"]
        assert client.get("/api/plans/" + second["plan_id"]).json()["revision_comparison"] == diff


def test_budget_revision_changes_buy_quantity_and_compare_reads_same_ledger_chain(tmp_path, clock):
    from roll.v3.account import AccountLedger

    version = _seed_trend(tmp_path, "paper")
    publish(tmp_path, "stable", "intact", extra=f"strategy_whitelist: [{version}]")
    account = AccountLedger(tmp_path)
    account.record_cash("paper", event_id="cash", delta=2200, broker_available_after=4400,
                        effective_at=clock[0], known_at=clock[0])
    request = {"book_id": "paper", "symbols": [SYMBOL], "simulated": True, "strategy_versions": [version]}
    with TestClient(create_app(tmp_path)) as client:
        first = post_plan(client, "recheck", request)
        clock[0] = "2026-11-27T17:01:00+08:00"
        account.set_risk_budget("paper", budget_id="reserve", effective_at=clock[0], known_at=clock[0],
                                cash_reserve=2200, max_total_exposure=1, max_symbol_exposure=1, max_industry_exposure=1)
        second = post_plan(client, "recheck", request)
        diff = second["revision_comparison"]
        assert diff["research_changes"] == {}
        assert diff["budget_changes"] == {"cash_reserve": {"previous": "0", "current": "2200"}}
        assert (diff["previous"]["quantity"], diff["current"]["quantity"]) == (300, 100)
        assert first["action"] == second["action"] == "BUY"
        assert diff["current"]["confirmable"] and diff["current"]["confirmation_status"] == "PREVIEW"
        trial = post_plan(client, "compare", request)
        assert "plan_id" not in trial and trial["active_revision_comparison"] == diff


def test_resolving_one_hard_condition_preserves_other_blockers(tmp_path, clock):
    from roll.v3.decision_controls import open_condition

    version = _seed_trend(tmp_path, "paper")
    key = open_condition(tmp_path, "paper", SYMBOL, "entry_condition", "库存待核实")
    open_condition(tmp_path, "paper", SYMBOL, "entry_condition", "负债待核实")
    publish(tmp_path, "evidence", "intact", extra=f"strategy_whitelist: [{version}]")
    request = {"book_id": "paper", "symbols": [SYMBOL], "simulated": True, "strategy_versions": [version]}
    with TestClient(create_app(tmp_path)) as client:
        first = post_plan(client, "recheck", request)
        clock[0] = "2026-11-27T17:01:00+08:00"
        response = client.post(f"/api/conditions/{SYMBOL}/{key}/resolve",
                               params={"book_id": "paper", "evidence_version": "evidence"})
        assert response.is_success, response.text
        revised = post_plan(client, "recheck", request)
        diff = revised["revision_comparison"]
        assert diff["research_changes"] == diff["budget_changes"] == {}
        assert diff["condition_changes"] == [{"id": key, "kind": "entry_condition", "reason": "库存待核实",
                                               "previous": "active", "current": "resolved"}]
        assert diff["previous"]["plan_id"] == first["plan_id"]
        assert "库存待核实" in diff["previous"]["blocking_reasons"]
        assert "库存待核实" not in diff["current"]["blocking_reasons"]
        assert "负债待核实" in diff["current"]["blocking_reasons"]
        assert not diff["current"]["confirmable"]


def test_workbench_displays_recorded_pair_alongside_independent_preview(tmp_path, clock):
    from playwright.sync_api import expect
    from test_v3_workbench_decision_flow import admit
    from workbench_browser import workbench_browser

    admit(tmp_path)
    with workbench_browser(create_app(tmp_path)) as (page, client):
        page.goto("http://roll.test/#decision/" + SYMBOL)
        recheck = page.get_by_role("button", name="研究发布后重核")
        recheck.click()
        card = page.get_by_role("region", name="已落账修订")
        expect(card).to_contain_text("首版", timeout=2000)
        old, = client.get("/api/plans").json()
        clock[0] = "2026-11-27T17:01:00+08:00"
        publish(tmp_path, "revised", "watch", valid_until="2026-12-25T00:00:00+08:00")
        recheck.click()
        expect(card).to_contain_text("revised")
        new, = client.get("/api/plans").json()
        for value in (old["plan_id"], new["plan_id"], "intact", "watch", "来源缺失",
                      new["revision_comparison"]["current"]["research"]["valid_until"]):
            expect(card).to_contain_text(value)
        page.get_by_role("button", name="独立试算").click()
        expect(page.get_by_text("独立试算预览", exact=False)).to_be_visible()
        expect(card).to_contain_text(new["plan_id"])


def test_recheck_of_pre_stage_b_plan_uses_its_frozen_budget(tmp_path, clock):
    from roll.v3.storage import database
    from test_v3_workbench_decision_flow import admit

    admit(tmp_path)
    with TestClient(create_app(tmp_path)) as client:
        first = post_plan(client, "recheck", {"symbols": [SYMBOL]})
        # Restore the payload layout used before revisions recorded budget pause conditions.
        with database(tmp_path, write=True) as db:
            db.execute("""UPDATE plan_revision
                       SET payload=json_remove(payload, '$.revision_comparison', '$.account_constraints.pause_conditions')
                       WHERE plan_id=?""", (first["plan_id"],))
        clock[0] = "2026-11-27T17:01:00+08:00"
        publish(tmp_path, "reassessed", "watch")
        revised = post_plan(client, "recheck", {"symbols": [SYMBOL]})
        assert revised["revision_comparison"]["budget_changes"] == {}
        assert revised["revision_comparison"]["previous"]["budget"]["pause_conditions"] == []

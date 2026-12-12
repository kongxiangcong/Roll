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
        expect(card).to_have_attribute("data-previous-plan", old["plan_id"])
        new, = client.get("/api/plans").json()
        assert new["dossier_version"] == "revised"
        expect(card).to_have_attribute("data-plan-id", new["plan_id"])
        for value in ("intact", "watch", new["revision_comparison"]["current"]["research"]["valid_until"]):
            expect(card).to_contain_text(value)
        for plan in (old, new):
            assert plan["revision_comparison"]["current"]["budget_id"] == plan["budget_id"]
        for name, plan in [("复算前版", old), ("复算本版", new)]:
            card.get_by_role("button", name=name).click()
            expect(card).to_contain_text(f"复算一致 · {plan['action']} · {plan['quantity']} 股")
        page.get_by_role("button", name="独立试算").click()
        expect(page.get_by_text("独立试算预览", exact=False)).to_be_visible()
        expect(card).to_have_attribute("data-plan-id", new["plan_id"])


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


def test_recheck_compares_the_two_reviewed_terms_and_frozen_stop_losses(tmp_path, clock):
    from test_v3_subjective_plans import TERMS, URL

    _seed_trend(tmp_path, "real")
    publish(tmp_path, "account-plan", "intact")
    request = {"symbols": [SYMBOL]}
    with TestClient(create_app(tmp_path)) as client:
        def review(maximum, stop, previous):
            draft = dict(terms={**TERMS, "target_fraction": "1", "max_shares": maximum, "stop_loss": stop},
                         previous_version=previous)
            client.put(URL + "/draft", json=draft).raise_for_status()
            return client.post(URL + "/confirm", json={**draft, "confirmed_by": "林"}).json()

        first_terms = review(200, "8", None)
        client.put(URL + "/association", json={"associated": True}).raise_for_status()
        first = post_plan(client, "recheck", request)
        clock[0] = "2026-11-27T17:01:00+08:00"
        second_terms = review(100, "9", first_terms["version"])
        second = post_plan(client, "recheck", request)
        diff = second["revision_comparison"]
        for side, plan, terms in (("previous", first, first_terms), ("current", second, second_terms)):
            assert diff[side]["subjective_plan"] == terms
            for key in ("account_snapshot_id", "snapshot_id", "budget_id", "cash_reserved"):
                assert diff[side][key] == plan[key]
        assert diff["term_changes"]["max_shares"] == {"previous": 200, "current": 100}
        assert diff["risk_changes"]["stop_price"] == {"previous": "8", "current": "9"}
        assert diff["risk_changes"]["candidate_loss"] == {"previous": "300", "current": "200"}


def test_same_session_recheck_after_fill_links_later_research_once_and_keeps_the_decision(tmp_path, clock):
    version = _seed_trend(tmp_path, "paper")
    publish(tmp_path, "review-before-fill", "intact", extra=f"strategy_whitelist: [{version}]")
    request = {"book_id": "paper", "symbols": [SYMBOL], "simulated": True, "strategy_versions": [version]}
    with TestClient(create_app(tmp_path)) as client:
        confirmed = client.post("/api/plans/confirm", json={**request, "confirm_symbols": [SYMBOL]})
        confirmed.raise_for_status()
        first, = confirmed.json()["confirmed"]
        clock[0] = "2026-11-30T09:31:00+08:00"
        client.post("/api/account/paper/fills", json=dict(
            plan_id=first["plan_id"], event_id="executed", effective_at=clock[0], known_at=clock[0],
            side="BUY", symbol=SYMBOL, quantity=first["quantity"], price="11", fee="5")).raise_for_status()
        clock[0] = "2026-11-30T09:35:00+08:00"
        publish(tmp_path, "after-execution", "broken")
        for _ in range(2):
            returned = post_plan(client, "recheck", request)
            assert returned["plan_id"] == first["plan_id"]
        details = client.get("/api/plans/" + first["plan_id"]).json()
        links = details.pop("followup_research")
        assert details == first
        link, = links
        assert link["dossier_version"] == "after-execution"
        assert link["source_result_id"] is None
        assert link["subjective_version"] is None
        assert returned["followup_research"] == links
        assert post_plan(client, "compare", request)["followup_research"] == links
        at_fill = post_plan(client, "compare", {**request, "as_of": "2026-11-30T09:31:00+08:00"})
        assert not at_fill.get("followup_research")
        assert client.get("/api/plans", params={"book_id": "paper"}).json()[0]["plan_id"] == first["plan_id"]


def test_recheck_one_symbol_keeps_the_other_holdings_confirmed_cash_in_shared_budget(tmp_path, clock):
    from roll.v3.account import AccountLedger
    from test_v3_subjective_plans import TERMS, URL

    _seed_trend(tmp_path, "real")
    account = AccountLedger(tmp_path)
    account.record_fill("real", event_id="initial-buy", effective_at=clock[0], known_at=clock[0],
                        symbol=SYMBOL, side="BUY", quantity=10, price="10", fee="5",
                        broker_available_after="2095")
    publish(tmp_path, "one", "intact")
    with TestClient(create_app(tmp_path)) as client:
        draft = dict(terms={**TERMS, "target_fraction": "1"}, previous_version=None)
        client.put(URL + "/draft", json=draft).raise_for_status()
        client.post(URL + "/confirm", json={**draft, "confirmed_by": "李"}).raise_for_status()
        client.put(URL + "/association", json={"associated": True}).raise_for_status()
        confirmed = client.post("/api/plans/confirm", json={"symbols": [SYMBOL], "confirm_symbols": [SYMBOL]})
        confirmed.raise_for_status()
        first, = confirmed.json()["confirmed"]
        result = client.post("/api/plans/recheck", json={"symbols": ["600036.SH"]})
        result.raise_for_status()
        other, = result.json()["plans"]
        assert other["account_constraints"]["existing_reservations_net_of_broker"] == first["cash_reserved"]
        assert result.json()["current_executable_versions"][SYMBOL] == first["plan_id"]


def test_completed_plan_links_only_the_sources_of_the_changed_confirmation_groups(tmp_path, clock):
    from roll.v3.research_scenarios import OfflineExecutor
    from test_v3_subjective_plans import TERMS, URL
    from test_v3_workbench_stock_card import submit

    _seed_trend(tmp_path, "real")
    notices = []
    app = create_app(tmp_path, research_provider=lambda _: {"materials": notices},
                     scenario_executor=OfflineExecutor(), clock=lambda: clock[0])
    with TestClient(app) as client:
        def source(ref):
            notices.append(dict(document_id=str(ref), title="公告", source=SYMBOL, locator="第二页",
                                received_at=clock[0], excerpt=f"已确认合同额为 {ref} 亿元"))
            return submit(client, target_id=SYMBOL, as_of=clock[0])

        def confirm_terms(result, prior):
            draft = dict(terms={**TERMS, "target_fraction": "1"}, previous_version=prior, source_result_id=result)
            client.put(URL + "/draft", json=draft).raise_for_status()
            reply = client.post(URL + "/confirm", json={**draft, "confirmed_by": "李"})
            reply.raise_for_status()
            return reply.json()["version"]

        initial = source(11)
        publish(tmp_path, "initial", "intact", extra=f"source_result_id: {initial}")
        terms = confirm_terms(initial, None)
        client.put(URL + "/association", json={"associated": True}).raise_for_status()
        request = {"symbols": [SYMBOL]}
        first, = client.post("/api/plans/confirm", json={**request, "confirm_symbols": [SYMBOL]}).json()["confirmed"]
        clock[0] = "2026-11-30T09:31:00+08:00"
        client.post("/api/account/real/fills", json=dict(plan_id=first["plan_id"], event_id="fill",
            effective_at=clock[0], known_at=clock[0], side="BUY", symbol=SYMBOL, quantity=first["quantity"],
            price="11", fee="5")).raise_for_status()
        revised = source(12)
        assert initial != revised
        terms = confirm_terms(revised, terms)
        one, = post_plan(client, "recheck", request)["followup_research"]
        assert (one["source_result_id"], one["source_groups"]) == (revised, ["subjective"])
        publish(tmp_path, "later", "broken", extra=f"source_result_id: {revised}")
        confirm_terms(initial, terms)
        links = post_plan(client, "recheck", request)["followup_research"]
        assert len(links) == 3
        assert {link["source_result_id"]: link["source_groups"] for link in links[1:]} == {
            initial: ["subjective"], revised: ["dossier"]}

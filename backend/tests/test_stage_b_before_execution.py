"""An announcement returned before execution changes permissions only after human verification."""
import json
from threading import Event

from playwright.sync_api import expect

from roll.v3.research_scenarios import OfflineExecutor
from roll.v3.web import create_app
from test_stage_b_announcements import fill_inventory_notice
from test_v3_decision_flow import clock
from test_v3_workbench_decision_flow import admit
from test_v3_review import SYMBOL
from workbench_browser import workbench_browser


def test_return_to_original_announcement_publish_verify_and_recheck(tmp_path, clock):
    admit(tmp_path)
    ordinary, hard = "存货计量方式是否变化？", "新增存货减值已核实？"
    started, release = Event(), Event()
    hard_calls = []
    def execute(request):
        if request["public_input"]["question"] == ordinary:
            started.set()
            assert release.wait(25)
        else:
            hard_calls.append(request)
            if len(hard_calls) == 1:
                raise RuntimeError("演练中断")
        return OfflineExecutor()(request)

    with workbench_browser(create_app(tmp_path, scenario_executor=execute)) as (page, api):
        page.set_default_timeout(5000)
        button = lambda name: page.get_by_role("button", name=name, exact=True)
        confirm = button("确认 " + SYMBOL)
        def rows():
            return api.get("/api/announcements/" + SYMBOL, params={"registration_id": rid}).json()
        def active():
            return api.get("/api/conditions/" + SYMBOL).json()
        def dossier():
            return api.get("/api/research/" + SYMBOL + "/dossiers").json()
        page.goto("http://roll.test/#decision/" + SYMBOL)
        button("盘后登记").click()
        page.get_by_role("button", name="预览整本账登记").click()
        page.get_by_role("button", name="确认整本账登记").click()
        expect(page.locator("#toast")).to_contain_text("已登记盘后计划")
        review, = api.get("/api/reviews").json()
        rid = review["registration_id"]
        original = review["plans"][0]["real_plan"]
        assert original["action"] == "BUY" and original["quantity"] == 100
        page.goto("http://roll.test/#decision/" + SYMBOL + "/review/" + rid)
        page.get_by_placeholder("公告线索或跟进问题").fill(ordinary)
        fill_inventory_notice(page)
        try:
            button("发起公告跟进").click()
            expect(confirm).to_be_enabled()
            assert started.wait(3)
        finally:
            release.set()
        ordinary_row = page.get_by_role("region", name=ordinary)
        expect(ordinary_row.get_by_role("button", name="打开本次研究结果")).to_be_visible()
        clock[0] = "2026-11-27T17:01:00+08:00"
        page.get_by_placeholder("公告线索或跟进问题").fill(hard)
        page.get_by_label("待核实权限").select_option("entry_condition")
        page.get_by_label("暂停新增风险").check()
        button("发起公告跟进").click()
        expect(confirm).to_be_disabled()
        hard_row = page.get_by_role("region", name=hard)
        retry = hard_row.get_by_role("button", name="重试本次研究")
        expect(retry).to_be_visible()
        page.reload()
        button("查看待核实事项").click()
        button("撤回个人暂停").click()
        expect(button("撤回个人暂停")).to_have_count(0)
        button("独立试算").click()
        expect(confirm).to_be_disabled()
        assert {r["kind"] for r in active()} == {"question", "entry_condition"}
        retry.click()
        expect(hard_row.get_by_role("button", name="打开本次研究结果")).to_be_visible()
        question_item, hard_item = rows()
        assert question_item["plan_id"] == original["plan_id"]
        assert [attempt["status"] for attempt in hard_item["attempts"]] == ["failed", "delivered"]
        result_id = hard_item["result_id"]
        assert result_id != question_item["result_id"]
        resolve = button("核实并关闭").and_(page.locator("div").filter(has_text="入场硬条件 · " + hard).locator("> button"))
        resolve.click()
        expect(page.locator("#toast")).to_contain_text("新发布")
        # The previous plan for comparison reflects the remaining hard condition alone.
        button("研究发布后重核").click()
        prior, = api.get("/api/plans").json()
        assert prior["action"] == "WATCH"
        def open_source(row):
            row.get_by_role("button", name="打开本次研究结果").click()
            row.get_by_role("button", name="据此起草/更新交易档案约束").click()
        def publish_source(row, version, gate):
            row.get_by_label("草稿名称", exact=True).fill(version)
            row.get_by_label("基本面门禁", exact=True).select_option(gate)
            evidence = json.loads(row.get_by_label("引用材料", exact=True).input_value())
            notice = next(e for e in evidence if e.get("document_id") == "JC-2026-11")
            basis = json.loads(row.get_by_label("约束依据", exact=True).input_value())
            basis["fundamental_gate"] = {"evidence_refs": [notice["id"]]}
            row.get_by_label("约束依据", exact=True).fill(json.dumps(basis))
            row.get_by_label("有效期截止", exact=True).fill("2027-01-15T16:00")
            previous = dossier()["version"]
            row.get_by_role("button", name="保存草稿").click()
            expect(row).to_contain_text("草稿已保存")
            assert dossier()["version"] == previous
            row.get_by_label("确认人", exact=True).fill("走查研究者")
            row.get_by_role("button", name="确认发布").click()
            expect(row).to_contain_text("已发布新版本研究档案")
            return dossier()
        clock[0] = "2026-11-27T17:03:00+08:00"
        open_source(hard_row)
        expect(hard_row.locator("[data-source-result]")).to_have_attribute("data-source-result", result_id)
        insufficient = publish_source(hard_row, "insufficient", "unknown")
        assert insufficient["source_result_id"] == result_id
        resolve.click()
        expect(page.locator("#toast")).to_contain_text("新发布")
        assert hard_item["followup_id"] in {r["id"] for r in active()}
        clock[0] = "2026-11-27T17:04:00+08:00"
        hard_row.get_by_role("button", name="据此起草/更新交易档案约束").click()
        verified = publish_source(hard_row, "inventory-verified", "pass")
        assert verified["source_result_id"] == result_id
        assert verified["reviewer"] == "走查研究者"
        button("独立试算").click()
        expect(confirm).to_be_disabled()
        resolve.click()
        expect(resolve).to_have_count(0)
        assert [r["id"] for r in active()] == [question_item["followup_id"]]
        button("研究发布后重核").click()
        expect(confirm).to_be_enabled()
        revised, = api.get("/api/plans").json()
        diff = api.get("/api/plans/" + revised["plan_id"]).json()["revision_comparison"]
        assert revised["book_id"] == "real" and revised["session"] == original["session"]
        before, after = diff["previous"], diff["current"]
        assert (before["plan_id"], after["plan_id"]) == (prior["plan_id"], revised["plan_id"])
        assert (before["dossier_version"], after["dossier_version"]) == ("entry", verified["version"])
        assert (before["source_result_id"], after["source_result_id"]) == (None, result_id)
        assert (before["action"], before["quantity"], before["confirmable"]) == ("WATCH", 0, False)
        assert (after["action"], after["quantity"], after["confirmable"]) == ("BUY", 100, True)
        assert set(diff["research_changes"]) == {"valid_until"}
        assert diff["condition_changes"] == [dict(id=hard_item["followup_id"], reason=hard,
            kind="entry_condition", previous="active", current="resolved")]
        card = page.get_by_role("region", name="已落账修订")
        expect(card).to_have_attribute("data-plan-id", after["plan_id"])
        expect(card).to_have_attribute("data-previous-plan", before["plan_id"])
        for side in [before, after]:
            for value in [side["research"]["valid_until"], side["action"]]:
                expect(card).to_contain_text(value)
        expect(card.get_by_role("row", name="股数 0 100")).to_be_visible()
        expect(card.get_by_role("row", name="允许确认 否 是")).to_be_visible()
        expect(card).to_contain_text(hard_item["followup_id"])
        expect(card).to_contain_text("延长档案适用时间")
        expect(card).to_contain_text("解除该项新增风险限制")


def test_announcement_hard_condition_blocks_an_otherwise_confirmable_addition(tmp_path, clock):
    from roll.v3.account import AccountLedger, PositionLot

    admit(tmp_path)
    AccountLedger(tmp_path).record_shares("real", event_id="existing-shares", effective_at=clock[0],
        known_at=clock[0], lot=PositionLot("held", SYMBOL, 100, known_sellable=100))
    with workbench_browser(create_app(tmp_path)) as (page, api):
        page.goto("http://roll.test/#decision/" + SYMBOL)
        page.get_by_role("button", name="盘后登记").click()
        page.get_by_role("button", name="预览整本账登记").click()
        page.get_by_role("button", name="确认整本账登记").click()
        expect(page.locator("#toast")).to_contain_text("已登记盘后计划")
        review, = api.get("/api/reviews").json()
        plan = review["plans"][0]["real_plan"]
        assert (plan["action"], plan["current_quantity"], plan["quantity"]) == ("BUY", 100, 100)
        page.goto("http://roll.test/#decision/" + SYMBOL + "/review/" + review["registration_id"])
        page.get_by_role("button", name="独立试算").click()
        confirm = page.get_by_role("button", name="确认 " + SYMBOL, exact=True)
        expect(confirm).to_be_enabled()
        fill_inventory_notice(page)
        page.get_by_placeholder("公告线索或跟进问题").fill("新增存货减值已核实？")
        page.get_by_label("待核实权限").select_option("entry_condition")
        page.get_by_role("button", name="发起公告跟进").click()
        expect(confirm).to_be_disabled()
        blocked, = api.get("/api/plans").json()
        assert (blocked["action"], blocked["current_quantity"], blocked["quantity"]) == ("WATCH", 100, 0)
        assert "新增存货减值已核实？" in blocked["comparison"]["blocking_reasons"]


def test_forward_registration_shows_account_wide_scope_and_freezes_selected_versions(tmp_path, clock):
    from roll.v3.account import AccountLedger, PositionLot
    from roll.v3.strategy import StrategyRegistry

    copper, bank = "600362.SH", "600036.SH"
    ledger = AccountLedger(tmp_path)
    ledger.initialize("real", cash=2200, effective_at=clock[0], known_at=clock[0],
                      lots=[PositionLot(symbol, symbol, 100, known_sellable=100) for symbol in (copper, bank)])
    registry = StrategyRegistry(tmp_path)
    bank_version = registry.freeze_default(symbol=bank, frozen_at=clock[0])["strategy"]["version"]
    registry.freeze_default(symbol=copper, frozen_at=clock[0])
    copper_version = registry.freeze_default(symbol=copper, frozen_at=clock[0],
                                              fast=5, slow=30)["strategy"]["version"]
    with workbench_browser(create_app(tmp_path)) as (page, api):
        api.post("/api/watchlist", json={"symbol": bank}).raise_for_status()
        earliest = "http://roll.test/#decision/"
        for symbol in (bank, copper):
            page.goto("about:blank")
            page.goto(earliest + symbol)
            page.get_by_role("button", name="盘后登记", exact=True).click()
            expect(page.get_by_label(copper + " 影子策略版本")).to_be_visible()
            expect(page.get_by_label(bank + " 影子策略版本")).to_be_visible()
        page.get_by_label(copper + " 影子策略版本").select_option(copper_version)
        page.get_by_label(bank + " 影子策略版本").select_option(bank_version)
        page.get_by_role("button", name="预览整本账登记").click()
        page.get_by_role("button", name="确认整本账登记").click()
        expect(page.locator("#toast")).to_contain_text("已登记盘后计划")
        record, = api.get("/api/reviews").json()
        assert set(record["strategy_versions"]) == {copper_version, bank_version}
        assert {plan["symbol"] for plan in record["plans"]} == {copper, bank}
        page.get_by_role("button", name="盘后登记", exact=True).click()
        expect(page.get_by_text("已登记 " + clock[0][:10], exact=False)).to_be_visible()
        assert len(api.get("/api/reviews").json()) == 1

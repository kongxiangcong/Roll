import json
from threading import Event
from time import monotonic, sleep

from fastapi.testclient import TestClient

from roll.v3.research_scenarios import OfflineExecutor
from roll.v3.review import DecisionLedger
from roll.v3.web import create_app
from test_v3_decision_flow import clock
from test_v3_workbench_decision_flow import admit
from test_v3_review import SYMBOL


def fill_inventory_notice(page):
    page.get_by_text("附公开公告材料", exact=True).click()
    for field, value in [("公告标题", "存货说明"), ("发布来源", "江西铜业"),
                         ("公开网址或文号", "JC-2026-11"), ("页码或段落", "第 2 页"),
                         ("公告原文摘录", "公司披露已按核验口径计提存货减值。")]:
        page.get_by_placeholder(field).fill(value)


def wait_for(read, predicate):
    until = monotonic() + 8
    while monotonic() < until:
        value = read()
        if predicate(value):
            return value
        sleep(.02)
    raise AssertionError(value)


def test_review_announcement_returns_permission_and_traces_its_own_public_delivery(tmp_path, clock):
    admit(tmp_path)
    registration = DecisionLedger(tmp_path).register(symbols=[SYMBOL])
    plan_id = registration["plans"][0]["real_plan"]["plan_id"]
    started, release = Event(), Event()
    received = []

    def execute(request):
        received.append(request["public_input"])
        started.set()
        assert release.wait(10)
        return OfflineExecutor()(request)

    request = dict(book_id="real", registration_id=registration["registration_id"], question="存货估值变动？",
                   followup_kind="question", materials=[dict(title="存货说明", source="公司",
                   locator="第 2 页", document_id="inventory", excerpt="本期存货成本上升。", received_at=clock[0])])
    path = "/api/announcements/" + SYMBOL
    app = create_app(tmp_path, scenario_executor=execute)
    with TestClient(app) as client:
        try:
            response = client.post(path, json=request)
            assert response.status_code == 200, response.text
            first = response.json()
            assert first["decision"]["plans"][0]["comparison"]["confirmable"]
            assert first["plan_id"] == plan_id
            assert started.wait(3)
        finally:
            release.set()
        def items():
            return client.get(path, params={"registration_id": registration["registration_id"]}).json()
        first, = wait_for(items, lambda rows: rows and rows[0]["status"] == "delivered")
        second = client.post(path, json={**request, "question": "现金流是否改变？",
                                         "followup_kind": "entry_condition"}).json()
        assert not second["decision"]["plans"][0]["comparison"]["confirmable"]
        a, b = wait_for(items, lambda rows: len(rows) == 2 and rows[1]["status"] == "delivered")
        assert a["result_id"] == first["result_id"] != b["result_id"]
        for row, public in zip((a, b), received, strict=True):
            assert public["question"] == row["question"]
            assert any(m["content"] == "本期存货成本上升。" for m in public["materials"])
            assert public["snapshot"]["snapshot_id"]
            serialized = json.dumps(public)
            for private in (row["plan_id"], row["followup_id"], row["registration_id"], "risk_budget", "trade_log"):
                assert private not in serialized
            result = client.get("/api/research/results", params={"result_id": row["result_id"]}).json()
            assert result["attempt_id"] == row["attempts"][-1]["attempt_id"]


def test_original_review_can_retry_cancel_and_open_the_delivered_attempt(tmp_path, clock):
    from playwright.sync_api import expect
    from workbench_browser import workbench_browser

    admit(tmp_path)
    registration = DecisionLedger(tmp_path).register(symbols=[SYMBOL])
    calls, cancelled = [], Event()
    def execute(request):
        calls.append(request)
        if len(calls) == 1:
            raise RuntimeError("演练中断")
        if len(calls) == 2:
            assert cancelled.wait(15)
        return OfflineExecutor()(request)

    with workbench_browser(create_app(tmp_path, scenario_executor=execute)) as (page, api):
        page.goto("http://roll.test/#decision/" + SYMBOL + "/review/" + registration["registration_id"])
        page.get_by_placeholder("公告线索或跟进问题").fill("公告导致存货减值？")
        page.get_by_label("待核实权限").select_option("entry_condition")
        page.get_by_role("button", name="发起公告跟进").click()
        expect(page.get_by_role("button", name="重试本次研究")).to_be_visible(timeout=4000)
        page.get_by_role("button", name="重试本次研究").click()
        try:
            expect(page.get_by_text("运行中", exact=True)).to_be_visible()
            from threading import Timer
            release = Timer(.4, cancelled.set)
            release.start()
            page.get_by_role("button", name="取消本次研究").click()
        finally:
            cancelled.set()
        expect(page.get_by_text("已取消", exact=True)).to_be_visible()
        page.get_by_role("button", name="重试本次研究").click()
        expect(page.get_by_role("button", name="打开本次研究结果")).to_be_visible()
        page.reload()
        page.get_by_role("button", name="打开本次研究结果").click()
        item, = api.get("/api/announcements/" + SYMBOL).json()
        expect(page.get_by_text("研究结果 " + item["result_id"], exact=True)).to_be_visible()
        page.get_by_role("button", name="确认已读本次结果").click()
        expect(page.get_by_text("已读本次结果", exact=True)).to_be_visible()
        assert [a["status"] for a in item["attempts"]] == ["failed", "cancelled", "delivered"]
        assert api.get("/api/conditions/" + SYMBOL).json()[0]["kind"] == "entry_condition"


def test_entry_condition_leaves_triggered_exit_executable_for_sellable_quantity(tmp_path, clock):
    from playwright.sync_api import expect
    from roll.v3.account import AccountLedger, PositionLot
    from roll.v3.market import append_observations
    from test_v3_decision_flow import publish
    from workbench_browser import workbench_browser

    AccountLedger(tmp_path).initialize("real", cash=100, available_cash=100, effective_at=clock[0],
        known_at=clock[0], lots=[PositionLot("held", SYMBOL, 1000, known_sellable=400)])
    publish(tmp_path, "preset", "intact", extra="""
invalidation_triggers:
  - id: stop
    feature: close
    operator: "<="
    threshold: 10
    effect: risk_exit""")
    append_observations(tmp_path, [dict(series="daily_bar", symbol=SYMBOL, trade_date=clock[0][:10],
        source="fixture", received_at=clock[0], payload={"close": "10", "trading_status": "trading"})])
    restored = Event()
    def available_prices(request):
        if restored.is_set():
            return {}
        return {"gaps": [{"series": "daily_bar", "reason": "source_unconnected"}]}

    with workbench_browser(create_app(tmp_path, research_provider=available_prices)) as (page, client):
        page.goto("http://roll.test/#decision/" + SYMBOL)
        page.get_by_role("button", name="冻结登记").click()
        page.get_by_role("button", name="预览整本账登记").click()
        page.get_by_role("button", name="确认整本账冻结登记").click()
        expect(page.locator("#toast")).to_contain_text("已冻结并登记")
        registration, = client.get("/api/reviews").json()
        page.goto("http://roll.test/#decision/" + SYMBOL + "/review/" + registration["registration_id"])
        page.get_by_placeholder("公告线索或跟进问题").fill("新增存货减值已核实？")
        fill_inventory_notice(page)
        page.get_by_label("待核实权限").select_option("entry_condition")
        page.get_by_role("button", name="发起公告跟进").click()
        exit_button = page.get_by_role("button", name="进入可执行卖出（400 股）")
        expect(exit_button).to_be_enabled(timeout=3000)
        exit_button.click()
        expect(page.get_by_label("录入类型")).to_have_value("SELL")
        plan_id = page.get_by_label("下单计划版本").input_value()
        plan = client.get("/api/plans/" + plan_id).json()
        assert (plan["action"], plan["quantity"]) == ("SELL", 400)
        row = page.get_by_role("region", name="新增存货减值已核实？")
        expect(row.get_by_text("证据不足", exact=True)).to_be_visible()
        row.get_by_role("button", name="打开本次研究结果").click()
        expect(row).to_contain_text("核心依据不足")
        expect(row.get_by_role("button", name="据此起草/更新交易档案约束")).to_have_count(0)
        control = page.locator("div").filter(has_text="入场硬条件 · 新增存货减值已核实？").locator("> button")
        page.get_by_role("button", name="核实并关闭").and_(control).click()
        expect(page.locator("#toast")).to_contain_text("新发布")
        item, = client.get("/api/announcements/" + SYMBOL).json()
        result = client.get("/api/research/results", params={"result_id": item["result_id"]}).json()
        assert any(m.get("document_id") == "JC-2026-11" for m in result["public_input"]["materials"])
        active = client.get("/api/conditions/" + SYMBOL).json()
        assert item["followup_id"] in {condition["id"] for condition in active}
        # A later public supplement can support verification of this earlier insufficient result.
        restored.set()
        clock[0] = "2026-11-27T17:20:00+08:00"
        supplement = "补充公告如何核实存货减值？"
        page.get_by_placeholder("公告线索或跟进问题").fill(supplement)
        page.get_by_label("待核实权限").select_option("question")
        page.get_by_placeholder("公开网址或文号").fill("JC-2026-11-S")
        page.get_by_placeholder("公告原文摘录").fill("经核对，存货减值金额与已披露明细一致。")
        page.get_by_role("button", name="发起公告跟进").click()
        later = page.get_by_role("region", name=supplement)
        later.get_by_role("button", name="打开本次研究结果").click()
        later.get_by_role("button", name="据此起草/更新交易档案约束").click()
        citation = next(e["id"] for e in json.loads(later.get_by_label("引用证据", exact=True).input_value())
                        if e.get("document_id") == "JC-2026-11-S")
        basis = json.loads(later.get_by_label("约束依据", exact=True).input_value())
        basis["fundamental_gate"] = {"evidence_refs": [citation]}
        later.get_by_label("约束依据", exact=True).fill(json.dumps(basis))
        later.get_by_role("button", name="保存草稿").click()
        later.get_by_label("确认人", exact=True).fill("演练研究者")
        later.get_by_role("button", name="确认发布").click()
        expect(later).to_contain_text("已发布新版本研究档案")
        publication = client.get("/api/research/" + SYMBOL + "/dossiers").json()
        original, subsequent = client.get("/api/announcements/" + SYMBOL).json()
        assert original["status"] == "insufficient_evidence" and not original["attempts"]
        assert publication["source_result_id"] == subsequent["result_id"] != original["result_id"]
        resolve = page.get_by_role("button", name="核实并关闭").and_(control)
        resolve.click()
        expect(resolve).to_have_count(0)
        assert item["followup_id"] not in {r["id"] for r in client.get("/api/conditions/" + SYMBOL).json()}



def test_failed_handoff_can_resume_after_restart_without_duplicate_conditions(tmp_path, clock):
    admit(tmp_path)
    path = "/api/announcements/" + SYMBOL

    def unavailable(_request):
        raise ValueError("公告来源待恢复")

    with TestClient(create_app(tmp_path, research_provider=unavailable)) as client:
        item = client.post(path, json={"question": "公告存货披露不足", "followup_kind": "entry_condition"}).json()
        failed, = wait_for(lambda: client.get(path).json(), lambda rows: rows[0]["status"] == "failed")
        assert failed["attempts"] == [] and failed["error"]
    with TestClient(create_app(tmp_path)) as client:
        response = client.post(path + "/" + item["followup_id"] + "/retry")
        assert response.is_success, response.text
        done, = wait_for(lambda: client.get(path).json(), lambda rows: rows[0]["status"] == "delivered")
        assert done["request_id"] == item["request_id"] and len(done["attempts"]) == 1
        assert len(client.get("/api/conditions/" + SYMBOL).json()) == 1


def test_repeated_public_question_stays_bound_to_each_registration_request(tmp_path, clock):
    from playwright.sync_api import expect
    from workbench_browser import workbench_browser

    admit(tmp_path)
    path = "/api/announcements/" + SYMBOL
    with workbench_browser(create_app(tmp_path)) as (page, client):
        page.goto("http://roll.test/#decision/" + SYMBOL)
        for n in (1, 2):
            assert client.post(path, json={"question": "核对存货披露"}).is_success
            rows = wait_for(lambda: client.get(path).json(), lambda rows: len(rows) == n
                            and rows[-1]["status"] == "delivered")
        for item in rows:
            result = client.get("/api/research/results", params={"result_id": item["result_id"]}).json()
            assert result["public_input"]["request_id"] == item["request_id"]
        assert len({r["result_id"] for r in rows}) == 2
        page.reload()
        regions = page.get_by_role("region", name="核对存货披露", exact=True)
        for index, row in enumerate(rows):
            regions.nth(index).get_by_role("button", name="打开本次研究结果").click()
            expect(regions.nth(index).get_by_text("研究结果 " + row["result_id"], exact=True)).to_be_visible()


def test_replaying_announcement_submission_returns_original_decision_once(tmp_path, clock):
    from concurrent.futures import ThreadPoolExecutor

    admit(tmp_path)
    path = "/api/announcements/" + SYMBOL
    payload = dict(question="公告是否影响新增风险？", followup_kind="entry_condition",
                   user_pause=True, submission_key="operation-1")
    with TestClient(create_app(tmp_path)) as client, ThreadPoolExecutor(max_workers=2) as pool:
        def submit(body):
            response = client.post(path, json=body)
            assert response.is_success, response.text
            return response.json()
        first, simultaneous = pool.map(submit, [payload, payload])
        assert simultaneous == first
        first_item, = wait_for(lambda: client.get(path).json(), lambda rows: rows[0]["status"] == "delivered")
        assert len(first_item["attempts"]) == 1
        assert len(client.get("/api/conditions/" + SYMBOL).json()) == 2
        clock[0] = "2026-11-27T17:10:00+08:00"
        assert submit(payload) == first
        assert client.post(path, json={**payload, "question": "不同的问题"}).status_code == 400
        second = submit({**payload, "submission_key": "operation-2"})
        assert first["followup_id"] != second["followup_id"]
        assert len(client.get("/api/conditions/" + SYMBOL).json()) == 4


def test_browser_retries_lost_announcement_response_as_the_same_submission(tmp_path, clock):
    from playwright.sync_api import expect
    from workbench_browser import workbench_browser

    admit(tmp_path)
    path = "/api/announcements/" + SYMBOL
    with workbench_browser(create_app(tmp_path)) as (page, client):
        page.goto("http://roll.test/#decision/" + SYMBOL)
        page.get_by_placeholder("公告线索或跟进问题").fill("收盘后公告")
        submit = page.get_by_role("button", name="发起公告跟进")
        first = []
        def lose_response(route):
            if route.request.method == "POST" and not first:
                response = client.post(path, json=route.request.post_data_json)
                assert response.is_success
                first.append(response.json())
                route.abort()
            else:
                route.fallback()
        page.route("**" + path, lose_response)
        was_disabled = submit.evaluate("(button) => { button.click(); const busy = button.disabled; button.click(); return busy; }")
        assert was_disabled
        expect(submit).to_be_enabled()
        submit.click()
        expect(page.get_by_role("region", name="收盘后公告")).to_have_count(1)
        item, = client.get(path).json()
        assert item["followup_id"] == first[0]["followup_id"]

"""Two real-account holdings from separate public disclosures to the evening's revised decision."""
import json
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import expect

from roll.v3.account import AccountLedger, PositionLot
from roll.v3.market import append_observations, utc_timestamp
from roll.v3.research_scenarios import OfflineExecutor
from roll.v3.storage import database
from roll.v3.strategy import StrategyRegistry, _append_event
from roll.v3.web import create_app
from test_pipeline_horizons import observation as macro
from test_v3_decision_flow import clock
from test_v3_research_pipeline import index_observation
from test_v3_workbench_stock_card import submit
from workbench_browser import workbench_browser


COPPER, BANK = "600362.SH", "600036.SH"
STOCKS = {COPPER: (10, 9, "801055.SI"), BANK: (20, 18, "801780.SI")}
CAPS = {COPPER: 400, BANK: 500}
INITIAL = "2026-11-27T15:30:00+08:00"


def notice(symbol, revision, stamp):
    return dict(title=f"{symbol} 第{revision}期经营公告", source=symbol, document_id=f"{symbol}-Q{revision}",
                locator="经营情况第2段", received_at=stamp,
                excerpt="回款改善、订单增加" if revision == 1 else "回款放缓、原订单已撤销")


@pytest.fixture
def journey(tmp_path, clock):
    notices = {s: [notice(s, 1, INITIAL)] for s in STOCKS}
    requests = []
    disabled = []
    engine = OfflineExecutor()

    def provide(request):
        assert not disabled, "离线重放调用了公开资料源"
        symbol = request["target_id"]
        if symbol in STOCKS:
            return dict(materials=notices[symbol])
        if request["scenario_id"] == "market_long":
            return dict(observations=[macro("valuation:000300.SH:pe_ttm", "2026-11-26", 20, "倍"),
                                      macro("macro:cn10y", "2026-11-26", 2)])
        return dict(observations=[index_observation()])

    def execute(request):
        assert not disabled, "离线重放调用了研究执行器"
        reply = engine(request)
        requests.append(request)
        public = request["public_input"]
        symbol = public["target_id"]
        if symbol not in STOCKS:
            return reply
        latest = max(public["materials"], key=lambda m: m["document_id"])
        statuses = {"回款": "supported", "订单": "supported"}
        if latest["document_id"].endswith("-Q2"):
            statuses = {"回款": "weakened", "订单": "falsified", "次季订单": "pending_evidence"}
        reply["hypotheses"] = []
        reply["findings"] = []
        for name, status in statuses.items():
            key = symbol + "-" + name
            reply["hypotheses"].append(dict(id=key, proposition=name, status=status, expected_signal=name + "增长",
                counter_evidence_condition=name + "减少", depends_on=[], next_check_event="下期经营公告"))
            if status != "pending_evidence":
                reply["findings"].append(dict(dimension=name, statement=f"{name} · {latest['content']}",
                    kind="interpretation", evidence_refs=[latest["id"]], hypothesis_ids=[key]))
        return reply

    ledger = AccountLedger(tmp_path)
    ledger.initialize("real", cash=50000, available_cash=50000, effective_at=INITIAL, known_at=INITIAL,
        lots=[PositionLot("private-lot-" + s, s, 100, known_sellable=100) for s in STOCKS])
    ledger.set_risk_budget("real", budget_id="private-budget-cap", cash_reserve=10000,
        max_drawdown_amount=1100, max_total_exposure=1, max_symbol_exposure=1, max_industry_exposure=1,
        effective_at=INITIAL, known_at=INITIAL)
    versions = {}
    for symbol, (price, _, industry) in STOCKS.items():
        versions[symbol] = StrategyRegistry(tmp_path).freeze_default(symbol=symbol, frozen_at=INITIAL)["strategy"]["version"]
        append_observations(tmp_path, [
            dict(series="daily_bar", symbol=symbol, trade_date=INITIAL[:10], source="exchange",
                 received_at=INITIAL, payload=dict(close=price, trading_status="trading")),
            dict(series="industry_membership", symbol=symbol, trade_date=INITIAL[:10], source="exchange",
                 received_at=INITIAL, payload=dict(index_symbol=industry, effective_start=INITIAL[:10]))])
    with database(tmp_path, write=True) as db:
        _append_event(db, versions[COPPER], "admitted", utc_timestamp(INITIAL), {"forward_signoff_id": "fixture"})

    def application():
        return create_app(tmp_path, research_provider=provide, scenario_executor=execute, clock=lambda: clock[0])

    with TestClient(application()) as api:
        api.post("/api/watchlist", json={"symbol": BANK}).raise_for_status()
        for symbol, (_, stop, _) in STOCKS.items():
            path = "/api/research/" + symbol
            # The opening lots already have reviewed stops, including when previewing just one stock.
            markdown = f"""---
valid_until: "2026-12-31T15:00:00+08:00"
fundamental_gate: pass
thesis_status: intact
stop_price: {stop}
evidence:
  - {{id: initial-report, title: 初始财报, source: {symbol}, document_id: {symbol}-FY, locator: 第三页}}
constraint_basis:
  fundamental_gate: {{evidence_refs: [initial-report]}}
  thesis_status: {{evidence_refs: [initial-report]}}
---
年报复核
"""
            api.post(path + "/drafts", json=dict(version="baseline", markdown=markdown)).raise_for_status()
            published = api.post(path + "/dossiers", json=dict(version="baseline", reviewer="年报复核人"))
            assert published.is_success, published.text
        briefs = {h: submit(api, target_type="market", target_id="CN", scenario_id="market_" + h)
                  for h in ("long", "short")}
    return application(), notices, requests, versions, briefs, disabled


def proposal_url(symbol, result):
    return f"/api/research/{symbol}/proposals/{result}"


def assert_public(requests):
    assert {r["public_input"]["target_id"] for r in requests} == {"CN", COPPER, BANK}
    for request in requests:
        serialized = json.dumps(request, ensure_ascii=False)
        for private in ("private-lot-", "private-budget-cap", "cash_reserve", "available_cash", "holding_shares",
                        "account_snapshot_id", "risk_budget", "broker_available", "trade_log", "max_drawdown_amount"):
            assert private not in serialized
        public = request["public_input"]
        if public["target_id"] in STOCKS:
            assert {m["source"] for m in public["materials"]} == {public["target_id"]}


def test_research_deliveries_bind_field_evidence_and_drafts_to_the_selected_holding(journey, clock):
    app, notices, requests, versions, briefs, _ = journey
    assert versions[COPPER] != versions[BANK]
    with TestClient(app) as api:
        urls = {}
        for symbol in STOCKS:
            result = submit(api, target_id=symbol)
            path = urls[symbol] = proposal_url(symbol, result)
            proposal = api.get(path).json()
            assert "inputs" in proposal, proposal
            market = proposal["inputs"]["market"]
            assert market["market_mid"] is None
            assert [market["market_" + h]["result_id"] for h in briefs] == list(briefs.values())
            thesis = next(f for f in proposal["fields"]["dossier"] if f["name"] == "thesis_status")
            assert thesis["suggested"] == "intact" and thesis["evidence_refs"]
            documents = {e["id"]: e["document_id"] for e in proposal["dossier"]["evidence"]}
            assert [documents[r] for r in thesis["evidence_refs"]] == [symbol + "-Q1"]
            api.post(path + "/save", json=dict(group="subjective", baseline=proposal["baseline"],
                                               value={"max_shares": CAPS[symbol]})).raise_for_status()
        api.delete(urls[BANK]).raise_for_status()
        assert api.get(urls[COPPER]).json()["subjective"]["max_shares"] == CAPS[COPPER]
        assert api.get(urls[BANK]).json()["reviews"]["subjective"] is None
        clock[0] = "2026-11-27T17:00:00+08:00"
        notices[COPPER].append(notice(COPPER, 2, clock[0]))
        second = submit(api, target_id=COPPER)
        updated = api.get(proposal_url(COPPER, second)).json()
        assert updated["inputs"]["parent_result_id"] == urls[COPPER].split("/")[-1]
        assert {h["proposition"]: h["effective_status"] for h in updated["inputs"]["hypotheses"]} == {
            "回款": "weakened", "订单": "falsified", "次季订单": "pending_evidence"}
        assert updated["reviews"]["subjective"] is None
        assert_public(requests)


def open_research(page, symbol):
    page.goto("http://roll.test/#market/watchlist/" + symbol)
    page.get_by_text("研究档案、历史与交易预案", exact=True).click()
    card = page.get_by_role("region", name="个股研究结果")
    expect(card).to_have_attribute("data-symbol", symbol)
    return card


def button(area, name):
    return area.get_by_role("button", name=name, exact=True)


def click_receipt(page, control, endpoint):
    with page.expect_response(lambda response: response.url.split("?")[0].endswith(endpoint)) as result:
        control.click()
    response = result.value
    assert response.ok, response.text()
    return response.json()


def save_and_confirm(page, card):
    click_receipt(page, button(card, "保存草稿"), "/save")
    card.get_by_label("确认人", exact=True).fill("档案审阅人")
    published = click_receipt(page, button(card, "确认发布"), "/confirm")
    assert published["receipts"]["subjective"] is None
    card.get_by_label("预案确认人", exact=True).fill("条款审阅人")
    signed = click_receipt(page, button(card, "确认预案生效"), "/confirm")
    expect(card).to_contain_text("预案已确认")
    return signed["receipts"]


def trial_quantity(card):
    trial = card.get_by_role("region", name="持仓影响试算")
    return trial.get_by_role("row").filter(has=card.page.get_by_role("rowheader", name="股数", exact=True)).get_by_role("cell").last


def initial_proposal(page, api, symbol, briefs):
    card = open_research(page, symbol)
    button(card, "了解这只股票").click()
    open_draft = button(card, "据此起草/更新交易档案约束")
    open_draft.click()
    result = card.get_attribute("data-result-id")
    context = card.get_by_role("region", name="市场环境简报")
    for brief in briefs.values():
        expect(context.locator(f'[data-result-id="{brief}"]')).to_be_visible()
    expect(context).to_contain_text("中期 · 缺少")
    expect(context).to_contain_text("supported")
    fields = card.get_by_role("region", name="逐字段建议")
    expect(fields).to_contain_text("投资逻辑状态")
    expect(fields).to_contain_text("总股数上限")
    proposal = api.get(proposal_url(symbol, result)).json()
    citation = next(h for h in proposal["inputs"]["hypotheses"] if h["proposition"] == "回款")["evidence_refs"][0]
    expect(fields).to_contain_text(citation)

    cap = card.get_by_label("总股数上限")
    if symbol == COPPER:
        cap.fill("900")
        button(card, "保存草稿").click()
        expect(card).to_contain_text("草稿已保存")
        page.reload()
        page.get_by_text("研究档案、历史与交易预案", exact=True).click()
        open_draft.click()
        expect(cap).to_have_value("900")
        button(card, "放弃本次提案").click()
        expect(card).to_contain_text("已放弃本次提案")
        open_draft.click()
        expect(cap).to_have_value("")
        assert api.get(f"/api/research/{symbol}/dossiers").json()["version"] == "baseline"
        assert api.get(f"/api/account/real/subjective-plans/{symbol}").json()["current"] is None
        assert api.get("/api/plans").json() == []
        overview = api.get("/api/overview", params={"include_watchlist": False}).json()
        assert Decimal(overview["account_summary"]["cash_available_to_allocate"]) == 40000

    price, stop, _ = STOCKS[symbol]
    for label, value in (("草稿名称", symbol + "-1"), ("入场价下限", str(price - 1)), ("入场价上限", str(price)),
                         ("硬止损价", str(stop)), ("止盈价", str(price + 3)), ("失效条件字段", "thesis_status"),
                         ("失效条件阈值", "broken"), ("预案有效期截止", "2026-12-17T16:00")):
        card.get_by_label(label, exact=True).fill(value)
    card.get_by_label("比较方式").select_option("==")
    card.get_by_label("失效处置").select_option("exit")
    cap.fill("200")
    expect(trial_quantity(card)).to_have_text("100")
    risk_row = card.get_by_role("region", name="持仓影响试算").get_by_role("row", name="剩余回撤额度（元）")
    first_remaining = Decimal(risk_row.get_by_role("cell").last.text_content())
    cap.fill(str(CAPS[symbol]))
    expected_quantity = 300  # 100 held, plus the lesser of the cap and the shared drawdown allowance.
    expect(trial_quantity(card)).to_have_text(str(expected_quantity))
    assert Decimal(risk_row.get_by_role("cell").last.text_content()) < first_remaining
    receipts = save_and_confirm(page, card)
    assert {r["source_result_id"] for r in receipts.values()} == {result}
    assert api.get(f"/api/account/real/subjective-plans/{symbol}").json()["associated"] is False
    page.goto("http://roll.test/#decision/" + symbol)
    eligibility = page.get_by_role("region", name="本票规则策略资格")
    expect(eligibility).to_contain_text("本票已准入" if symbol == COPPER else "本票未准入")
    panel = page.get_by_role("region", name="主观交易预案")
    button(panel, "关联此预案并跟踪").click()
    expect(panel).to_contain_text("已关联")
    return result, receipts


def test_chromium_rechecks_only_after_review_and_replays_both_cash_and_risk_decisions(journey, clock, offline_host):
    app, notices, requests, versions, briefs, disabled = journey
    with workbench_browser(app) as (page, api):
        page.set_default_timeout(7000)
        signed = {}
        for symbol in STOCKS:
            signed[symbol] = initial_proposal(page, api, symbol, briefs)
        page.get_by_label("比较标的").fill(COPPER + " " + BANK)
        offered = click_receipt(page, button(page, "独立试算"), "/plans/compare")
        assert {p["symbol"]: p["quantity"] for p in offered["plans"]} == {COPPER: 300, BANK: 300}
        for p in offered["plans"]:
            assert p["subjective_plan"]["version"] == signed[p["symbol"]][1]["subjective"]["version"]
            assert p["dossier_version"] == signed[p["symbol"]][1]["dossier"]["version"]
            assert Decimal(p["comparison"]["drawdown"]["remaining"]) == 800
        bank_rules = page.get_by_role("region", name=BANK + " 规则候选")
        expect(bank_rules).to_contain_text("策略未获主动决策准入")
        expect(bank_rules.locator("[data-strategy]").first).to_have_attribute("data-strategy", versions[BANK])
        expect(bank_rules.locator(f'[data-strategy="{versions[COPPER]}"]')).to_have_count(0)
        for symbol in STOCKS:
            page.get_by_label("组合选择 " + symbol).check()
        button(page, "确认所选组合").click()
        expect(page.locator("#toast")).to_contain_text("组合超出共享")
        assert api.get("/api/plans").json() == []
        page.get_by_label("组合选择 " + BANK).uncheck()
        first = click_receipt(page, button(page, "确认所选组合"), "/plans/confirm")
        old, = first["confirmed"]
        bank_after, = first["plans"]
        assert (old["symbol"], old["action"], old["quantity"]) == (COPPER, "BUY", 300)
        assert (bank_after["symbol"], bank_after["quantity"]) == (BANK, 200)
        assert Decimal(bank_after["comparison"]["account"]["initial_cash"]) == 40000 - Decimal(old["cash_reserved"])
        assert Decimal(bank_after["comparison"]["drawdown"]["remaining"]) == Decimal("494.97")
        assert Decimal(bank_after["comparison"]["drawdown"]["pending_loss"]) == Decimal(old["cash_reserved"]) - 2700

        clock[0] = "2026-11-27T17:00:00+08:00"
        notices[COPPER].append(notice(COPPER, 2, clock[0]))
        page.goto(f"http://roll.test/#lab/{COPPER}/research")
        card = page.get_by_role("region", name="个股研究结果")
        first_result, receipts = signed[COPPER]
        expect(card).to_have_attribute("data-result-id", first_result)
        button(card, "基于新材料重核").click()
        expect(card).not_to_have_attribute("data-result-id", first_result)
        button(card, "据此起草/更新交易档案约束").click()
        updated = card.get_attribute("data-result-id")
        context = card.get_by_role("region", name="市场环境简报")
        for state in ("weakened", "falsified", "pending_evidence"):
            expect(context).to_contain_text(state)
        expect(card.get_by_label("投资逻辑状态", exact=True)).to_have_value("broken")
        card.get_by_label("草稿名称", exact=True).fill(COPPER + "-2")
        card.get_by_label("总股数上限").fill("200")
        button(card, "保存草稿").click()
        expect(card).to_contain_text("草稿已保存")
        page.reload()
        button(card, "据此起草/更新交易档案约束").click()
        expect(card.get_by_label("总股数上限")).to_have_value("200")
        current = next(p for p in api.get("/api/plans").json() if p["symbol"] == COPPER)
        assert current["plan_id"] == old["plan_id"]
        assert current["dossier_version"] == receipts["dossier"]["version"]
        assert current["subjective_plan"]["version"] == receipts["subjective"]["version"]
        reviewed = save_and_confirm(page, card)
        for group in receipts:
            assert reviewed[group]["previous_version"] == receipts[group]["version"]
            assert reviewed[group]["source_result_id"] == updated
        card.get_by_role("link", name="前往交易页重核").click()
        page.get_by_label("比较标的").fill(COPPER + " " + BANK)
        recheck = click_receipt(page, button(page, "研究发布后重核"), "/plans/recheck")
        by_symbol = {p["symbol"]: p for p in recheck["plans"]}
        revised, bank = by_symbol[COPPER], by_symbol[BANK]
        assert revised["replaces_plan_id"] == old["plan_id"] and revised["session"] == old["session"]
        assert (revised["action"], revised["quantity"]) == ("SELL", 100)
        assert revised["subjective_plan"]["version"] == reviewed["subjective"]["version"]
        assert revised["dossier_version"] == reviewed["dossier"]["version"]
        assert bank["quantity"] == 300 and Decimal(bank["comparison"]["drawdown"]["remaining"]) == 800
        assert Decimal(bank["comparison"]["account"]["initial_cash"]) == 40000
        receipt = page.locator(f'[aria-label="已落账修订"][data-plan-id="{revised["plan_id"]}"]')
        for label, values in (("股数", ["300", "100"]), ("新增止损损失（元）", ["300", "0"])):
            cells = receipt.get_by_role("row").filter(has=page.get_by_role("rowheader", name=label, exact=True))
            assert [Decimal(x) for x in cells.get_by_role("cell").all_text_contents()] == list(map(Decimal, values))
        expect(receipt).to_have_attribute("data-previous-plan", old["plan_id"])
        expect(receipt).to_contain_text("研究发布后重核")
        assert revised["revision_comparison"]["current"]["source_result_id"] == updated
        assert old["revision_comparison"]["current"]["source_result_id"] == first_result
        disabled.append(True)
        for plan, label in ((old, "复算前版"), (revised, "复算本版")):
            result = click_receipt(page, button(receipt, label), "/replay")
            assert result["matches"] and not result["differences"]
            for key in ("action", "quantity", "cash_reserved", "snapshot_id", "account_snapshot_id", "reasons"):
                assert result["recomputed"][key] == plan[key]
            expect(receipt).to_contain_text(f"复算一致 · {plan['action']} · {plan['quantity']} 股")
        assert_public(requests)
        assert offline_host == []

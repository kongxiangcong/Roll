"""Twenty evenings with isolated account facts, exchange prices and a real decision ledger."""
from datetime import date, datetime
from decimal import Decimal
import json
from time import monotonic, sleep

import httpx
import pytest
from fastapi.testclient import TestClient

from roll.market.rules import next_trading_day
from roll.v3.cli import run
from roll.v3.public_research import PublicResearchProvider
from roll.v3.research_scenarios import OfflineExecutor
from roll.v3.storage import sessions
from roll.v3.strategy import StrategyRegistry
from roll.v3.web import create_app
from test_stage_c_decision_journey import BANK, COPPER, STOCKS
from test_v3_decision_flow import clock
from test_v3_forward_window import TWENTY_SESSIONS
from test_v3_review import cli
from test_v3_subjective_plans import TERMS


BASE = "2026-10-07T16:00:00+08:00"
MATURITY = "2026-11-05"
DAYS = ("2026-09-28", "2026-09-29", "2026-09-30", *TWENTY_SESSIONS, MATURITY)


def import_market(path, rows):
    file = path / "market-evidence.json"
    file.write_text(json.dumps(rows))
    run(("market", "import", str(file)), data_dir=path)


@pytest.fixture
def evenings(tmp_path, clock, monkeypatch):
    clock[0] = BASE
    monkeypatch.setenv("FUYAO_API_KEY", "fixture")
    monkeypatch.delenv("TUSHARE_TOKEN", raising=False)
    missing = set()

    def source(req):
        if req.url.path.endswith("/queryMargin.do"):
            raise httpx.ReadTimeout("offline margin timeout", request=req)
        if req.url.path.endswith("/adjustment-factors"):
            return httpx.Response(200, json={"code": 0, "data": {"item": []}})
        if req.url.path.endswith("/prices/historical"):
            symbol = req.url.params["thscode"]
            items = []
            if symbol in STOCKS:
                for day in DAYS:
                    ms = int(datetime.fromisoformat(day + "T00:00:00+08:00").timestamp() * 1000)
                    if (day > clock[0][:10] or (symbol, day) in missing or
                            not int(req.url.params["start"]) <= ms <= int(req.url.params["end"])):
                        continue
                    price = STOCKS[symbol][0] - (day < TWENTY_SESSIONS[0])
                    items.append(dict(date_ms=ms, open_price=price, close_price=price, high_price=price,
                                      low_price=price, volume=10000, turnover=price * 10000))
            return httpx.Response(200, json={"code": 0, "data": {"item": items}})
        return httpx.Response(503)

    transport = httpx.MockTransport(source)
    provider = PublicResearchProvider(tmp_path, lambda: clock[0], transport)
    app = create_app(tmp_path, research_provider=provider, transport=transport,
                     scenario_executor=OfflineExecutor(), clock=lambda: clock[0])
    cli(tmp_path, "account", "init", payload=dict(cash=50000, available_cash=50000, effective_at=BASE,
        known_at=BASE, lots=[dict(symbol=s, lot_id="baseline-" + s, quantity=100, known_sellable=100)
                             for s in STOCKS]))
    cli(tmp_path, "account", "budget", payload=dict(budget_id="household", cash_reserve=10000,
        max_total_exposure=1, max_symbol_exposure=1, max_industry_exposure=1,
        scheduled_outflows=[dict(outflow_id="rent", purpose="房租", amount=36500, due_date=MATURITY)],
        effective_at=BASE, known_at=BASE))
    versions, subjective = {}, {}
    with TestClient(app) as api:
        api.post("/api/watchlist", json={"symbol": BANK}).raise_for_status()
        for symbol, (price, stop, industry) in STOCKS.items():
            version = cli(tmp_path, "strategy", "freeze", "--symbol", symbol, "--fast", "1", "--slow",
                          "2" if symbol == COPPER else "3", "--at", BASE, "--acceptance-end",
                          "2026-09-30")["strategy"]["version"]
            versions[symbol] = version
            # The independent historical verdict is a fixture. Its prices precede the live window.
            import_market(tmp_path, [dict(series="daily_bar", symbol=symbol, trade_date=day,
                source="exchange-history", received_at=day + "T15:05:00+08:00",
                payload=dict(close=price - 1, trading_status="trading")) for day in ("2026-09-22", "2026-09-23", "2026-09-24")])
            snapshot = cli(tmp_path, "market", "freeze", symbol, "--start", "2020-01-02", "--end", "2026-09-30",
                           "--series", "daily_bar", "--series", "adjustment_factor", "--as-of", BASE)
            cli(tmp_path, "strategy", "open-acceptance", version, snapshot["snapshot_id"], "history-" + symbol,
                "--at", BASE)
            StrategyRegistry(tmp_path).record_historical_result(version, run_id="history-" + symbol,
                verdict="pass", evidence_ref="historical-report-" + symbol, recorded_at=BASE)
            import_market(tmp_path, [dict(series="industry_membership", symbol=symbol, trade_date=BASE[:10],
                source="exchange", received_at=BASE, payload=dict(index_symbol=industry, effective_start=BASE[:10]))])
            path = "/api/research/" + symbol
            markdown = f'''---
valid_until: "2026-12-31T15:00:00+08:00"
fundamental_gate: pass
thesis_status: intact
stop_price: {stop}
strategy_whitelist: [{version}]
evidence:
  - {{id: report, title: 季报, source: {symbol}, document_id: {symbol}-Q3, locator: 第三页}}
constraint_basis:
  fundamental_gate: {{evidence_refs: [report]}}
  thesis_status: {{evidence_refs: [report]}}
  strategy_whitelist: {{evidence_refs: [report]}}
---
季报复核
'''
            api.post(path + "/drafts", json=dict(version=symbol + "-Q3", markdown=markdown)).raise_for_status()
            api.post(path + "/dossiers", json=dict(version=symbol + "-Q3", reviewer="研究员")).raise_for_status()
            path = f"/api/account/real/subjective-plans/{symbol}"
            terms = {**TERMS, "entry_low": price - 1, "entry_high": price, "stop_loss": stop,
                     "take_profit": price + 4, "max_shares": 1000}
            draft = dict(terms=terms, previous_version=None)
            api.put(path + "/draft", json=draft).raise_for_status()
            signed = api.post(path + "/confirm", json={**draft, "confirmed_by": "账户持有人"})
            signed.raise_for_status()
            subjective[symbol] = signed.json()["version"]
            api.put(path + "/association", json={"associated": True}).raise_for_status()
        yield api, versions, subjective, missing


def sync_evening(path, api, clock, day):
    # A historical OHLC response cannot establish when its opening print was received.
    clock[0] = day + "T09:30:00+08:00"
    import_market(path, [dict(series="daily_open", symbol=s, trade_date=day, source="exchange-open",
        available_at=clock[0], received_at=clock[0], available_evidence="交易所开盘即时报文",
        payload=dict(open=p, prior_close=p, pre_close=p, trading_status="trading"))
        for s, (p, _, _) in STOCKS.items()])
    clock[0] = day + "T16:00:00+08:00"
    return sync(api)


def sync(api):
    receipt = api.post("/api/research/sync", json={})
    receipt.raise_for_status()
    receipt = receipt.json()
    deadline = monotonic() + 30
    while receipt["acquisition"]["status"] == "running" and monotonic() < deadline:
        sleep(.05)
        receipt = api.get("/api/research/results", params={"request_id": receipt["request_id"]}).json()
    assert receipt["acquisition"] == {"status": "done"}
    margin, = (r for r in receipt["source_receipts"] if r["series"] == "market:margin_buy")
    assert margin["failures"][0]["reason"] == "timeout"
    return receipt


def test_missing_required_close_blocks_a_held_stock_after_optional_source_timeout(tmp_path, clock, evenings):
    api, versions, _, missing = evenings
    first, target = TWENTY_SESSIONS[:2]
    sync_evening(tmp_path, api, clock, first)
    rec = cli(tmp_path, "review", "register", "--strategy-version", versions[COPPER], "--price-only")
    missing.add((BANK, target))
    sync_evening(tmp_path, api, clock, target)
    cli(tmp_path, "review", "settle", rec["registration_id"])
    audit = run(("forward-window", "audit", "--end", first), data_dir=tmp_path)
    assert {"decision_date": first, "reason": "SHADOW_CLOSE_MARK_MISSING", "symbol": BANK} in audit["blocking_issues"]


def test_twenty_evenings_replay_two_holdings_through_forward_review(tmp_path, clock, evenings):
    api, versions, subjective, _ = evenings
    assert tuple(sessions(TWENTY_SESSIONS[0], TWENTY_SESSIONS[-1])) == TWENTY_SESSIONS
    assert len(set(versions.values())) == 2
    registrations = []
    holdings = {s: 100 for s in STOCKS}
    register = ["review", "register", "--price-only"]
    for version in versions.values():
        register += ["--strategy-version", version]
    for index, day in enumerate((*TWENTY_SESSIONS, MATURITY)):
        sync_evening(tmp_path, api, clock, day)
        # Unified research may refresh public evidence, but only registration may publish a plan.
        next_session = next_trading_day(date.fromisoformat(day)).isoformat()
        assert cli(tmp_path, "plan", "--session", next_session) == []
        if registrations:
            key = registrations[-1]
            for symbol in STOCKS:
                if index == 1 and symbol == BANK:
                    cli(tmp_path, "review", "outcome", key, BANK, "filled", payload=dict(
                        event_id="broker-fill-1", effective_at=day + "T09:31:00+08:00",
                        side="BUY", quantity=100, price="19.90", fee="5"))
                else:
                    cli(tmp_path, "review", "outcome", key, symbol, "not_executed", "--reason", "已核对，无券商成交")
            settled = cli(tmp_path, "review", "settle", key)
            close = settled["shadow_closing"]
            assert close["missing_marks"] == [] and close["valuation"] is not None
            for entry in settled["plans"]:
                symbol = entry["symbol"]
                actual = entry["actual"]
                if index == 1 and symbol == BANK:
                    assert actual["status"] == "FILLED"
                    assert [f["event_id"] for f in actual["fills"]] == ["broker-fill-1"]
                else:
                    assert actual["status"] == "NOT_EXECUTED" and not actual["fills"]
                shadow = entry["shadow"]
                assert shadow["opening_evidence_status"] == "AVAILABLE"
                # The flat close crosses each moving-average exit on a different day.
                sold = (symbol == COPPER and index == 2) or (symbol == BANK and index == 3)
                if sold:
                    fill = shadow["fill"]
                    assert (fill["side"], fill["quantity"]) == ("SELL", 100)
                    holdings[symbol] = 0
                else:
                    assert shadow["fill"] is None
            account = close["account"]
            # Each opening sale pays its own execution fees before cash is carried forward.
            cash = Decimal({1: "50000", 2: "50994.49"}.get(index, "52987.47"))
            assert Decimal(account["cash"]) == cash
            assert {(lot["lot_id"], lot["symbol"], lot["quantity"]) for lot in account["lots"]} == {
                ("baseline-" + s, s, q) for s, q in holdings.items() if q}
            assert Decimal(close["valuation"]["nav"]) == cash + sum(q * STOCKS[s][0] for s, q in holdings.items())
            assert settled == cli(tmp_path, "review", "settle", key)
        if day == MATURITY:
            break
        rec = cli(tmp_path, *register)
        registrations.append(rec["registration_id"])
        assert rec["decision_date"] == day and rec["mode"] == "live"
        if index == 1:
            sync(api)
        assert rec == cli(tmp_path, *register)
        if index == 0:
            baseline, book = rec["baseline_account_snapshot_id"], rec["shadow_book_id"]
        assert rec["baseline_account_snapshot_id"] == baseline and rec["shadow_book_id"] == book
        assert rec["actual_book_id"] != book
        for entry in rec["plans"]:
            symbol, real, shadow = entry["symbol"], entry["real_plan"], entry["shadow_plan"]
            if index == 0:
                assert real["quantity"] == 100 and real["action"] == "BUY"
                assert Decimal(real["comparison"]["account"]["initial_cash"]) == 3500
                assert real["reasons"]["P4"] == ["BUY_WITHIN_SHARED_LIMITS"]
            assert real["comparison"]["evidence"]["data_date"] == day
            assert shadow["current_quantity"] == holdings[symbol]
            assert real["current_quantity"] == (200 if index and symbol == BANK else 100)
            assert real["subjective_plan"]["version"] == subjective[symbol]
            assert real["dossier_version"] == symbol + "-Q3" and real["budget_id"] == "household"
            assert shadow["strategy_version"] == versions[symbol]
            response = api.get(f"/api/plans/{real['plan_id']}/replay")
            response.raise_for_status()
            replay = response.json()
            if index == 0:
                budget = replay["inputs"]["account"]["risk_budget"]
                rent, = budget["scheduled_outflows"]
                assert rent["outflow_id"] == "rent" and Decimal(rent["amount"]) == 36500
                assert Decimal(budget["cash_reserve"]) == 10000
            assert replay["matches"]
            assert replay["recomputed"]["quantity"] == real["quantity"]
            assert replay["recomputed"]["reasons"] == real["reasons"]
        audit = run(("forward-window", "audit"), data_dir=tmp_path)
        assert audit["consecutive_live_sessions"] == index + 1 and not audit["missing_live_dates"]
        assert [s["registration_id"] for s in audit["sessions"]] == registrations
        if index == 18:
            assert audit["required_sessions"] - audit["consecutive_live_sessions"] == 1
            assert audit["status"] == "pending"
        if index == 19:
            assert audit["status"] == "ready" and audit["window"]["pending_target_session"] == MATURITY
            signed = run(("forward-window", "signoff"), data_dir=tmp_path)
            assert signed["window"]["registration_ids"] == registrations
            for version in versions.values():
                waiting = run(("forward-window", "audit", "--strategy-version", version), data_dir=tmp_path)
                assert waiting["strategy_review"]["status"] == "pending"
    real_account = cli(tmp_path, "account", "show", "--as-of", clock[0])
    assert Decimal(real_account["cash"]) == 48005
    assert {lot["lot_id"] for lot in real_account["lots"]} == {"baseline-" + s for s in STOCKS} | {"broker-fill-1"}
    for symbol, version in versions.items():
        report = run(("forward-window", "audit", "--strategy-version", version, "--end", TWENTY_SESSIONS[-1]),
                     data_dir=tmp_path)
        assert report["strategy_review"]["status"] == "ready", (symbol, report["strategy_review"])
        result = cli(tmp_path, "strategy", "forward-result", version, signed["signoff_id"], "pass", "--at", clock[0])
        assert result["forward_review"]["registration_ids"] == registrations and not result["production_eligible"]

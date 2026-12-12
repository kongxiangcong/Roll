"""Local HTTP and browser adapters for the Roll v3 application."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from functools import partial
import os
from pathlib import Path
from typing import Literal

import httpx

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from roll.v3 import forward_window
from roll.v3.account import DEFAULT_BOOK_ROLES, AccountLedger, PositionLot
from roll.v3.announcement_web import announcement_router
from roll.v3.development_archive import archive_development
from roll.v3.development_experiment import PRESET_ID, development_preset
from roll.v3.development_interpretation import is_development
from roll.v3.development_replay import prepare_development, read_development_receipt
from roll.v3.etf_basket import build_etf_daily_report
from roll.v3.etf_basket_versions import list_comparison_baskets
from roll.v3.etf_history import build_etf_history_report
from roll.v3.etf_replay import freeze_etf_report, replay_etf_report, saved_etf_reports
from roll.v3.etf_sync import EtfSyncRunner
from roll.v3.experiment import list_experiments, read_experiment
from roll.v3.harness_settings import settings as harness_settings
from roll.v3.industry import build_industry_report
from roll.v3.market import LIVE_RUN, append_observations, list_snapshots, utc_timestamp
from roll.v3.market_research import DEFAULT_BENCHMARK, DEFAULT_START, export_market_research
from roll.v3.market_sources import sync_daily_market
from roll.v3.overview import MarketSyncRunner, build_market_watchlist, build_overview, market_trade_dates
from roll.v3.plan import PlanLedger, generate_plans
from roll.v3.decision_controls import cancel_exit, conditions, request_exit, resolve_condition
from roll.v3.watchlist import set_tracking, add_watchlist, list_watchlist, remove_watchlist, reorder_watchlist, tracking_states
from roll.v3.research import ResearchDossiers
from roll.v3.public_research import PublicResearchProvider, research_service
from roll.v3.research_proposals import read_dossier_draft
from roll.v3.research_web import EtfSyncInput, research_router
from roll.v3.research_runner import ResearchRunner
from roll.v3.research_tasks import (
    _DEFAULT_HARNESS,
    _default_snapshot_for_symbol,
    build_followup_manifest,
    cancel_attempt,
    collect_materials,
    enqueue_retry,
    enqueue_task,
    freeze_manifest,
    get_attempt,
    get_task,
    list_tasks,
)
from roll.v3.review import DecisionLedger
from roll.v3.storage import database, instant, session_time
from roll.v3.strategy import StrategyRegistry
from roll.v3.subjective_web import subjective_router


ASSETS = Path(__file__).with_name("workbench")


class HarnessSelection(BaseModel):
    name: str | None


class DraftInput(BaseModel):
    markdown: str
    version: str | None = None


class PublicationInput(BaseModel):
    version: str
    reviewer: str
    reviewed_markdown: str | None = None
    effective_at: str | None = None


class PlanInput(BaseModel):
    book_id: str = "real"
    as_of: str | None = None
    symbols: list[str] = Field(default_factory=list)
    snapshot_id: str | None = None


class DecisionInput(PlanInput):
    market_as_of: str | None = None
    account_known_at: str | None = None
    effective_at: str | None = None
    confirm_symbols: list[str] = Field(default_factory=list)
    simulated: bool = False
    strategy_versions: list[str] = Field(default_factory=list)


class OutflowInput(BaseModel):
    outflow_id: str
    purpose: str
    due_date: str
    amount: Decimal = Field(gt=0)


class CashReserveInput(BaseModel):
    symbol: str | None = None
    budget_id: str
    cash_reserve: Decimal = Field(ge=0)
    scheduled_outflows: list[OutflowInput] = Field(default_factory=list)
    max_drawdown_amount: Decimal | None = Field(default=None, ge=0)
    max_drawdown_fraction: Decimal | None = Field(default=None, ge=0, le=1)
    monthly_contribution: Decimal | None = Field(default=None, ge=0)


class AccountEventInput(BaseModel):
    event_id: str = Field(min_length=1)
    effective_at: str
    known_at: str | None = None


class OpeningLot(BaseModel):
    symbol: str = Field(min_length=1)
    quantity: int = Field(gt=0)
    known_sellable: int = Field(ge=0)
    cost: Decimal | None = Field(default=None, ge=0)


class OpeningBalance(BaseModel):
    effective_at: str
    cash: Decimal = Field(ge=0)
    available_cash: Decimal = Field(ge=0)
    lots: list[OpeningLot]
    cash_reserve: Decimal = Field(ge=0)
    max_total_exposure: Decimal = Field(ge=0, le=1)
    max_symbol_exposure: Decimal = Field(ge=0, le=1)
    max_industry_exposure: Decimal = Field(ge=0, le=1)


class CashInput(AccountEventInput):
    delta: Decimal
    outflow_id: str | None = None
    broker_available_after: Decimal | None = Field(default=None, ge=0)


class CorrectionInput(BaseModel):
    event_id: str = Field(min_length=1)
    target_event_id: str
    replacement: dict | None
    known_at: str | None = None
    reason: str | None = None


class FillInput(AccountEventInput):
    symbol: str
    side: str
    quantity: int
    price: Decimal
    fee: Decimal = Decimal("0")
    plan_id: str | None = None
    broker_order_id: str | None = None
    broker_available_after: Decimal | None = None
    sellable_on: str | None = None


class ReleaseInput(AccountEventInput):
    plan_id: str


class OrderInput(ReleaseInput):
    order_id: str
    status: str
    order_quantity: int | None = None
    max_amount: Decimal | None = None
    broker_frozen: Decimal | None = None
    broker_available_cash: Decimal | None = None


class TrackingInput(BaseModel):
    mode: str
    strategy_version: str | None = None


class RegistrationInput(PlanInput):
    strategy_versions: list[str] | None = None
    price_only: bool | None = None
    confirmed_only: bool = False
    mode: str = "live"
    now: str | None = None


class OpeningEvidenceInput(BaseModel):
    symbol: str
    open: Decimal | None = Field(default=None, gt=0)
    pre_close: Decimal | None = Field(default=None, gt=0)
    prior_close: Decimal | None = Field(default=None, gt=0)
    trading_status: Literal["trading", "suspended"]
    source: str = Field(min_length=1)
    source_ref: str = Field(min_length=1)
    received_at: str
    available_at: str
    available_evidence: str = Field(min_length=1)
    risk_warning: bool = False
    price_limit_rate: Decimal | None = Field(default=None, gt=0)


class ReviewClock(BaseModel):
    now: str | None = None


class OutcomeInput(ReviewClock):
    symbol: str
    status: str
    reason: str | None = None
    reported_at: str | None = None
    plan_id: str | None = None
    fill: dict | None = None


class FindingInput(ReviewClock):
    symbol: str
    category: str
    reason: str
    evidence_refs: list[str] = Field(default_factory=list)
    trigger_id: str | None = None


class ResearchTaskInput(BaseModel):
    symbol: str
    question: str = ""
    book_id: str = "real"
    registration_id: str | None = None
    followup_kind: str | None = None
    user_pause: bool = False
    as_of: str | None = None
    snapshot_id: str | None = None
    basis: str | None = None
    required_titles: list[str] = Field(default_factory=list)
    materials: list[dict] = Field(default_factory=list)
    executor: str | None = None
    timeout: float = 180


class FollowupTaskInput(BaseModel):
    followup_id: str
    as_of: str | None = None
    snapshot_id: str | None = None
    basis: str | None = None
    materials: list[dict] = Field(default_factory=list)
    executor: str | None = None
    timeout: float = 180


class RetryTaskInput(BaseModel):
    executor: str | None = None
    timeout: float = 180


class SupplementTaskInput(BaseModel):
    materials: list[dict] = Field(default_factory=list)
    snapshot_id: str | None = None
    as_of: str | None = None
    executor: str | None = None
    timeout: float = 180


class DevelopmentTaskInput(BaseModel):
    symbol: str = "600362.SH"
    preset_id: str = PRESET_ID
    snapshot_id: str | None = None
    executor: str | None = None
    timeout: float = 180


class DevelopmentArchiveInput(BaseModel):
    attempt_id: str
    report_version: str
    conclusion: str
    reviewer: str
    decision: str
    reason: str
    segment_refs: list[str] = Field(default_factory=list)
    sizing_rule: str | None = None
    measurement: str | None = None


class WatchlistAddInput(BaseModel):
    symbol: str
    name: str | None = None


class WatchlistOrderInput(BaseModel):
    symbols: list[str] = Field(default_factory=list)


class MarketSyncInput(BaseModel):
    symbols: list[str] = Field(default_factory=list)
    start: str = "2020-01-02"
    refresh: bool = False


class EtfReportInput(BaseModel):
    trade_date: date | None = None
    basket_version: str | None = None
    as_of: str | None = None
    use_mode: str = LIVE_RUN
    max_seq: int | None = Field(default=None, ge=0)
    captured_at: str | None = None
    disclosure_cutoff: str | None = None


def create_app(data_dir, *, research_executor=_DEFAULT_HARNESS, market_sync_fn=sync_daily_market,
               research_provider=None, scenario_executor=None, clock=instant, transport=None):
    runner = ResearchRunner(data_dir, default_executor=research_executor)
    local = os.environ.get("ROLL_ENV") == "test"
    native_transport = transport
    if local and native_transport is None:
        native_transport = httpx.MockTransport(lambda _: httpx.Response(503, text="仅消费本地数据"))
    native_quotes = market_sync_fn
    if market_sync_fn is sync_daily_market and native_transport is not None:
        native_quotes = partial(market_sync_fn, transport=native_transport)
    sync_runner = MarketSyncRunner(data_dir, sync_fn=native_quotes)
    etf_sync_runner = EtfSyncRunner(data_dir, transport=native_transport)
    acquisition_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="roll-public-sync")

    def start_acquisition(*, symbols, etf, on_complete):
        if local and market_sync_fn is sync_daily_market and research_provider is None:
            return {}
        status = {"etf_sync": etf_sync_runner.start(**etf, on_complete=on_complete)} if etf else {}
        if research_provider is None:
            status["market_sync"] = sync_runner.start(symbols, on_complete=on_complete)
        return status

    service = research_service(data_dir, research_provider=research_provider, transport=transport,
                               executor=scenario_executor, clock=clock, runner=runner,
                               start_acquisition=start_acquisition)

    if isinstance(service.provider, PublicResearchProvider):
        service.submit_sync = acquisition_pool.submit
        service.start_acquisition = None

    @asynccontextmanager
    async def lifespan(_app):
        runner.recover_orphans()
        try:
            yield
        finally:
            acquisition_pool.shutdown(wait=True)
            sync_runner.wait()
            etf_sync_runner.wait()
            runner.shutdown(wait=True)

    app = FastAPI(title="Roll 盘后工作台", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.research_service = service
    app.include_router(research_router(service))
    app.include_router(subjective_router(data_dir, clock))
    app.state.research_runner = runner
    app.state.market_sync_runner = sync_runner
    dossiers = ResearchDossiers(data_dir)
    decisions = DecisionLedger(data_dir)
    app.include_router(announcement_router(decisions, service, acquisition_pool))
    plans = PlanLedger(data_dir)
    accounts = AccountLedger(data_dir)
    registry = StrategyRegistry(data_dir)

    def _submit(receipt, executor_name=None, timeout=180):
        if receipt["status"] == "pending":
            runner.submit(receipt["attempt_id"], executor_name=executor_name, timeout=timeout)
        return receipt

    @app.get("/")
    def index():
        return FileResponse(ASSETS / "index.html")

    @app.get("/api/books")
    def books():
        choices = {book_id: {"book_id": book_id, "simulated": simulated, "initialized": False}
                   for book_id, simulated in DEFAULT_BOOK_ROLES.items()}
        choices.update((book["book_id"], book) for book in accounts.list_books())
        return list(choices.values())

    @app.get("/api/overview")
    def overview(book_id: str = "real", as_of: str | None = None, include_watchlist: bool = True):
        return build_overview(data_dir, book_id=book_id, as_of=as_of or clock(), include_watchlist=include_watchlist)

    @app.put("/api/watchlist/{symbol}/tracking")
    def update_tracking(symbol: str, inputs: TrackingInput):
        return set_tracking(data_dir, symbol, **inputs.model_dump())

    @app.get("/api/conditions/{symbol}")
    def get_conditions(symbol: str, book_id: str = "real"):
        return conditions(data_dir, book_id, symbol)

    @app.post("/api/conditions/{symbol}/{key}/resolve")
    def resolve_followup(symbol: str, key: str, book_id: str = "real", evidence_version: str | None = None):
        resolve_condition(data_dir, book_id, symbol, key, evidence_version=evidence_version)
        return conditions(data_dir, book_id, symbol)

    @app.post("/api/account/{book_id}/risk-exits/{plan_id}")
    def route_invalidated_holding(book_id: str, plan_id: str):
        return request_exit(data_dir, book_id, plan_id)

    @app.post("/api/account/{book_id}/risk-exits/{plan_id}/cancel")
    def withdraw_exit(book_id: str, plan_id: str):
        cancel_exit(data_dir, book_id, plan_id)
        return {"status": "cancelled"}

    @app.post("/api/account/{book_id}/cash-reserve")
    def adjust_cash_reserve(book_id: str, payload: CashReserveInput):
        return plans.adjust_cash_reserve(book_id, payload.symbol, now=clock(),
                                         **payload.model_dump(exclude={"symbol"}, exclude_unset=True))

    @app.post("/api/account/{book_id}/baseline")
    def record_opening_balance(book_id: str, payload: OpeningBalance):
        if book_id not in DEFAULT_BOOK_ROLES:
            raise ValueError("请选择已有账本")
        lots = [PositionLot(lot_id=f"opening-{i}", **lot.model_dump()) for i, lot in enumerate(payload.lots)]
        plans.initialize_account(book_id, simulated=DEFAULT_BOOK_ROLES[book_id], lots=lots, now=clock(),
                                 **payload.model_dump(exclude={"lots"}))
        return {"initialized": True}

    @app.post("/api/account/{book_id}/cash")
    def record_cash(book_id: str, payload: CashInput):
        values = payload.model_dump()
        values["known_at"] = values["known_at"] or clock()
        return accounts.record_cash(book_id, **values)

    @app.post("/api/account/{book_id}/corrections")
    def correct_event(book_id: str, payload: CorrectionInput):
        values = payload.model_dump()
        values["known_at"] = values["known_at"] or clock()
        return accounts.correct(book_id, **values)

    @app.post("/api/account/{book_id}/fills")
    def record_fill(book_id: str, payload: FillInput):
        if plan_id := payload.plan_id:
            plan = plans.read(plan_id)
            if not plan or plan["book_id"] != book_id or plan["symbol"] != payload.symbol.upper():
                raise ValueError("成交依据须属于本账本与标的")
        values = payload.model_dump()
        values["known_at"] = values["known_at"] or clock()
        return accounts.record_fill(book_id, **values)

    @app.post("/api/account/{book_id}/orders")
    def record_order(book_id: str, payload: OrderInput):
        return plans.record_order(book_id, **payload.model_dump())

    @app.post("/api/account/{book_id}/release")
    def release(book_id: str, payload: ReleaseInput):
        return plans.release_plan(book_id, **payload.model_dump())

    @app.get("/api/market/dates")
    def get_market_dates():
        return market_trade_dates(data_dir)

    @app.get("/api/market/watchlist")
    def get_market_watchlist(book_id: str = "real", trade_date: date | None = None, as_of: str | None = None):
        return build_market_watchlist(
            data_dir, book_id=book_id, trade_date=trade_date.isoformat() if trade_date else None, as_of=as_of,
        )

    @app.get("/api/market/industry")
    def get_market_industry(trade_date: date | None = None, as_of: str | None = None):
        return build_industry_report(data_dir, trade_date=trade_date.isoformat() if trade_date else None, as_of=as_of)

    @app.get("/api/stock-lookup")
    def get_stock_lookup(q: str = ""):
        from roll.v3.stock_lookup import lookup_stocks
        return lookup_stocks(data_dir, q, transport=native_transport)

    @app.get("/api/watchlist")
    def get_watchlist():
        return list_watchlist(data_dir)

    @app.post("/api/watchlist")
    def create_watchlist_item(payload: WatchlistAddInput):
        return add_watchlist(data_dir, payload.symbol, name=payload.name)

    @app.delete("/api/watchlist/{symbol}")
    def delete_watchlist_item(symbol: str):
        return remove_watchlist(data_dir, symbol)

    @app.put("/api/watchlist/order")
    def update_watchlist_order(payload: WatchlistOrderInput):
        return reorder_watchlist(data_dir, payload.symbols)

    @app.get("/api/market/sync/status")
    def market_sync_status():
        return sync_runner.status()

    @app.post("/api/market/sync")
    def trigger_market_sync(payload: MarketSyncInput):
        return sync_runner.start(payload.symbols or None, start=payload.start, refresh=payload.refresh)

    @app.get("/api/market/etf")
    def get_etf_daily_report(trade_date: date | None = None, basket_version: str | None = None,
                             as_of: str | None = None, use_mode: str = LIVE_RUN):
        return build_etf_daily_report(data_dir, trade_date=trade_date.isoformat() if trade_date else None,
                                      basket_version=basket_version, as_of=as_of, use_mode=use_mode)

    @app.get("/api/market/etf/baskets")
    def get_etf_baskets(as_of: str | None = None):
        return list_comparison_baskets(data_dir, as_of=as_of)

    @app.get("/api/market/etf/reports")
    def saved_reports():
        return saved_etf_reports(data_dir)

    @app.post("/api/market/etf/reports")
    def freeze_etf_daily_report(payload: EtfReportInput):
        return freeze_etf_report(data_dir, **payload.model_dump(mode='json'))

    @app.get("/api/market/etf/reports/{report_id}")
    def replay_etf_daily_report(report_id: str, trade_date: date | None = None):
        return replay_etf_report(data_dir, report_id, trade_date=trade_date.isoformat() if trade_date else None)

    @app.get("/api/market/etf/history")
    def get_etf_history(trade_date: date | None = None, basket_version: str | None = None,
                        index_code: str | None = None, symbol: str | None = None,
                        as_of: str | None = None, max_seq: int | None = None, membership: str = "fixed",
                        use_mode: str = LIVE_RUN, captured_at: str | None = None,
                        disclosure_cutoff: str | None = None, report_id: str | None = None):
        return build_etf_history_report(
            data_dir, trade_date=trade_date.isoformat() if trade_date else None, basket_version=basket_version,
            index_code=index_code, symbol=symbol, as_of=as_of, max_seq=max_seq, membership=membership,
            use_mode=use_mode, captured_at=captured_at, disclosure_cutoff=disclosure_cutoff, report_id=report_id,
        )

    @app.get("/api/market/etf/sync/status")
    def etf_sync_status():
        return etf_sync_runner.status()

    @app.post("/api/market/etf/sync")
    def trigger_etf_sync(payload: EtfSyncInput):
        return etf_sync_runner.start(trade_date=payload.trade_date.isoformat(),
                                     basket_version=payload.basket_version, refresh=payload.refresh)

    @app.get("/api/settings/research-harness")
    def get_harness():
        return harness_settings(data_dir)

    @app.post("/api/settings/research-harness")
    def set_harness(selection: HarnessSelection):
        return harness_settings(data_dir, save=True, selection=selection.name)

    @app.get("/api/market/snapshots")
    def snapshots(symbol: str):
        return list_snapshots(data_dir, symbol)

    @app.get("/api/research/tasks")
    def research_tasks(symbol: str | None = None, kind: str | None = None):
        return list_tasks(data_dir, symbol=symbol, kind=kind)

    @app.post("/api/research/tasks")
    def create_research_task(payload: ResearchTaskInput):
        cutoff = utc_timestamp(payload.as_of)
        symbol = payload.symbol.strip().upper()
        snapshot_id = payload.snapshot_id or _default_snapshot_for_symbol(data_dir, symbol, cutoff)
        manifest = freeze_manifest(
            data_dir, symbol, question=payload.question.strip() or "初步了解公司和行业、近期趋势与证据缺口", snapshot_id=snapshot_id, as_of=cutoff,
            materials=payload.materials, required_titles=payload.required_titles, basis=payload.basis or ("stock-close" if not payload.question.strip() else None),
        )
        receipt = enqueue_task(data_dir, manifest, control_book=payload.book_id,
                               followup_kind=payload.followup_kind, user_pause=payload.user_pause, registration_id=payload.registration_id)
        return _submit(receipt, executor_name=payload.executor, timeout=payload.timeout)

    @app.post("/api/research/tasks/from-followup")
    def create_followup_research_task(payload: FollowupTaskInput):
        manifest, link = build_followup_manifest(
            data_dir, payload.followup_id, snapshot_id=payload.snapshot_id,
            as_of=payload.as_of, materials=payload.materials, basis=payload.basis,
        )
        receipt = enqueue_task(data_dir, manifest, followup_link=link)
        return _submit(receipt, executor_name=payload.executor, timeout=payload.timeout)

    @app.get("/api/research/tasks/{task_id}")
    def read_research_task(task_id: str):
        task = get_task(data_dir, task_id)
        if is_development(task["manifest"]):
            task["development_receipt"] = read_development_receipt(data_dir, task_id)
        return task

    @app.post("/api/research/tasks/{task_id}/retry")
    def retry_research_task(task_id: str, payload: RetryTaskInput):
        receipt = enqueue_retry(data_dir, task_id)
        return _submit(receipt, executor_name=payload.executor, timeout=payload.timeout)

    @app.post("/api/research/tasks/{task_id}/supplement")
    def supplement_research_task(task_id: str, payload: SupplementTaskInput):
        manifest = get_task(data_dir, task_id)["manifest"]
        if is_development(manifest):
            raise ValueError("开发任务使用冻结预设与快照；更换快照请发起新的开发实验")
        cutoff = utc_timestamp(payload.as_of) if payload.as_of is not None else manifest["as_of"]
        combined = collect_materials(payload.materials, cutoff, manifest["materials"])
        snapshot = payload.snapshot_id if payload.snapshot_id is not None else manifest["snapshot_id"]
        new_basis = snapshot != manifest["snapshot_id"] or cutoff != manifest["as_of"]
        if new_basis:
            market = export_market_research(data_dir, manifest["symbol"], snapshot_id=snapshot, as_of=cutoff)
            manifest.update(snapshot_id=snapshot, market=market, purpose=market["snapshot"]["use_mode"])
        if cutoff != manifest["as_of"]:
            manifest["as_of"] = cutoff
            manifest["dossier"] = dossiers.public_version(manifest["symbol"], cutoff)
        if not new_basis and combined == manifest["materials"]:
            raise ValueError("补证须提供新材料、行情快照或截止时点；相同清单请重试原任务")
        manifest["materials"] = combined
        receipt = enqueue_task(data_dir, manifest, parent_task_id=task_id)
        return _submit(receipt, executor_name=payload.executor, timeout=payload.timeout)

    @app.get("/api/research/attempts/{attempt_id}")
    def read_research_attempt(attempt_id: str):
        return get_attempt(data_dir, attempt_id)

    @app.post("/api/research/attempts/{attempt_id}/cancel")
    def cancel_research_attempt(attempt_id: str):
        return cancel_attempt(data_dir, attempt_id)

    @app.get("/api/development/presets")
    def development_presets(symbol: str = "600362.SH"):
        return [development_preset(PRESET_ID, symbol=symbol)]

    @app.post("/api/development/tasks")
    def create_development_task(payload: DevelopmentTaskInput):
        preset = development_preset(payload.preset_id, symbol=payload.symbol)
        snapshot_id = payload.snapshot_id
        if not snapshot_id:
            candidates = [
                item for item in list_snapshots(data_dir, preset["symbol"])
                if item["use_mode"] in ("RECONSTRUCTED_RESEARCH", "STRICT_HISTORICAL_AS_OF")
            ]
            if not candidates:
                raise ValueError("缺少可用于开发实验的历史数据快照")
            snapshot_id = candidates[-1]["snapshot_id"]
        manifest, dev_receipt = prepare_development(data_dir, snapshot_id, preset_id=payload.preset_id, symbol=payload.symbol)
        receipt = enqueue_task(data_dir, manifest, development_receipt=dev_receipt)
        return _submit(receipt, executor_name=payload.executor, timeout=payload.timeout)

    @app.get("/api/development/tasks/{task_id}")
    def read_development_task(task_id: str):
        task = get_task(data_dir, task_id)
        if not is_development(task["manifest"]):
            raise ValueError(f"任务 {task_id} 不是开发对照实验")
        task["development_receipt"] = read_development_receipt(data_dir, task_id)
        return task

    @app.post("/api/development/tasks/{task_id}/archive")
    def archive_development_task(task_id: str, payload: DevelopmentArchiveInput):
        return archive_development(
            data_dir, task_id, payload.attempt_id, payload.report_version,
            conclusion=payload.conclusion, reviewer=payload.reviewer,
            decision=payload.decision, reason=payload.reason,
            segment_refs=payload.segment_refs, sizing_rule=payload.sizing_rule,
            measurement=payload.measurement,
        )

    @app.get("/api/research/{symbol}/inputs")
    def research_inputs(symbol: str, as_of: str | None = None):
        return dossiers.inputs(symbol, as_of)

    @app.get("/api/research/{symbol}/export")
    def research_export(symbol: str, snapshot_id: str, start: str = DEFAULT_START,
                        end: str | None = None, as_of: str | None = None,
                        benchmark: str = DEFAULT_BENCHMARK, download: bool = False):
        report = export_market_research(
            data_dir, symbol, snapshot_id=snapshot_id, start=start, end=end, as_of=as_of, benchmark=benchmark,
        )
        if download:
            return JSONResponse(report, headers={"Content-Disposition": 'attachment; filename="research-export.json"'})
        return report

    @app.get("/api/research/{symbol}/dossiers")
    def read_dossier(symbol: str, version: str | None = None, as_of: str | None = None):
        return dossiers.version(symbol, version) if version else dossiers.active(symbol, as_of)

    @app.get("/api/research/{symbol}/drafts")
    def read_draft(symbol: str, version: str | None = None, source_result_id: str | None = None):
        return read_dossier_draft(data_dir, symbol, version, source_result_id)

    @app.post("/api/research/{symbol}/drafts")
    def import_draft(symbol: str, draft: DraftInput):
        return dossiers.import_draft(symbol, draft.markdown, version=draft.version)

    @app.post("/api/research/{symbol}/dossiers")
    def publish_dossier(symbol: str, publication: PublicationInput):
        return dossiers.publish(symbol, **publication.model_dump())

    @app.get("/api/research/{symbol}/followups")
    def followups(symbol: str, mode: str = "live", as_of: str | None = None):
        return decisions.research_followups(symbol, mode=mode, as_of=as_of or clock())

    @app.get("/api/experiments")
    def experiments(symbol: str):
        return list_experiments(data_dir, symbol)

    @app.get("/api/experiments/{reference}")
    def experiment(reference: str, trace: bool = False, download: bool = False):
        report = read_experiment(data_dir, reference, trace=trace)
        if download:
            return JSONResponse(report, headers={"Content-Disposition": 'attachment; filename="experiment.json"'})
        return report

    @app.get("/api/strategies/{symbol}")
    def strategies(symbol: str, as_of: str | None = None):
        return registry.for_symbol(symbol, as_of, include_ineligible=True)

    @app.get("/api/account")
    def account(book_id: str = "real", as_of: str | None = None, known_at: str | None = None,
                snapshot_id: str | None = None):
        if snapshot_id is not None:
            return accounts.read_snapshot(snapshot_id).as_dict()
        return accounts.snapshot(book_id, as_of=instant(as_of), known_at=known_at).as_dict()

    @app.get("/api/plans")
    def active_plans(book_id: str = "real", session: str | None = None, display: bool = False):
        rows = plans.active(book_id, session)
        if display:
            from roll.v3.plan_display import display_plans
            return display_plans(data_dir, rows, book_id=book_id, as_of=clock())
        return rows

    @app.post("/api/plans/preview")
    def preview_plan(inputs: DecisionInput, display: bool = False):
        kwargs = inputs.model_dump(exclude={"confirm_symbols"})
        if not display:
            return generate_plans(data_dir, **kwargs, publish=False)
        from roll.v3.plan_display import display_plans
        # A screen preview needs the full computation, without retaining its temporary snapshots.
        with database(data_dir, write=True) as db:
            result = generate_plans(data_dir, **kwargs, publish=False, db=db)
            db.rollback()
        result["plans"] = display_plans(data_dir, result["plans"], book_id=inputs.book_id,
                                        as_of=inputs.as_of or clock(), preview=True)
        result["temporary_inputs"] = True
        return result

    @app.post("/api/plans/compare")
    def compare_plans(inputs: DecisionInput):
        return generate_plans(data_dir, **inputs.model_dump(exclude={"confirm_symbols"}), compare=True, publish=False)

    @app.post("/api/plans/confirm")
    def confirm_plans(inputs: DecisionInput):
        if not inputs.confirm_symbols:
            raise ValueError("请选择待确认标的")
        return generate_plans(data_dir, **inputs.model_dump(), publish=False)

    @app.post("/api/plans/recheck")
    def recheck_plans(inputs: DecisionInput):
        return generate_plans(data_dir, **inputs.model_dump(exclude={"confirm_symbols"}), publish=False,
                              trigger_reason="研究发布后重核", recheck=True)

    @app.get("/api/plans/{plan_id}/replay")
    def replay_plan(plan_id: str):
        result = plans.replay(plan_id)
        if result is None:
            raise HTTPException(404, f"计划版本 {plan_id} 不存在")
        return result

    @app.get("/api/plans/{plan_id}")
    def read_plan(plan_id: str):
        plan = plans.read(plan_id)
        if plan is None:
            raise HTTPException(404, f"计划版本 {plan_id} 不存在")
        return plan

    @app.get("/api/forward-window")
    def forward_readiness(book_id: str = "real", strategy_version: str | None = None):
        cutoff = instant(clock())
        report = forward_window.audit(data_dir, book_id=book_id, strategy_version=strategy_version, as_of=cutoff)
        with database(data_dir) as db:
            db.execute("BEGIN")
            try:
                account = AccountLedger(data_dir, db=db)
                account.require_role(book_id, simulated=False)
                report["account"] = account.snapshot(book_id, as_of=cutoff).as_dict()
            except ValueError as error:
                report["account"] = None
                report["account_issue"] = str(error)
            report["tracking"] = {symbol: state for symbol, state in tracking_states(db).items()
                                  if state["mode"] == "plan"}
            db.rollback()
        return report

    @app.get("/api/reviews")
    def reviews(book_id: str = "real", start: str | None = None, end: str | None = None,
                as_of: str | None = None, mode: str | None = None):
        return decisions.registrations(book_id=book_id, start=start, end=end, as_of=as_of, mode=mode)

    @app.post("/api/reviews/preview")
    def preview_review(inputs: RegistrationInput):
        return generate_plans(data_dir, book_id=inputs.book_id, symbols=inputs.symbols,
                              as_of=instant(clock()), publish=False,
                              register_forward=inputs.mode == "live", confirmed_only=inputs.confirmed_only)

    @app.post("/api/reviews")
    def register_review(inputs: RegistrationInput):
        return decisions.register(**inputs.model_dump())

    @app.get("/api/reviews/{registration_id}")
    def read_review(registration_id: str, as_of: str | None = None):
        return decisions.read(registration_id, as_of=as_of)

    @app.post("/api/reviews/{registration_id}/opening-evidence")
    def import_opening_evidence(registration_id: str, inputs: OpeningEvidenceInput):
        cutoff = instant(clock())
        review = decisions.read(registration_id, as_of=cutoff)
        entry = next((entry for entry in review["plans"] if entry["symbol"] == inputs.symbol.upper()), None)
        if review["mode"] != "live" or entry is None:
            raise ValueError("请选择真实登记中的标的")
        day = date.fromisoformat(review["session"])
        opening = session_time(day, 9, 30)
        received, available = instant(inputs.received_at), instant(inputs.available_at)
        if received.date() != day or available.date() != day or max(received, available) > min(opening, cutoff):
            raise ValueError("开盘证据须在目标交易日开盘截止前实际取得并可用")
        if inputs.trading_status == "trading" and (inputs.open is None or inputs.pre_close is None):
            raise ValueError("正常交易须提供原始开盘价与参考昨收")
        if any(not value.strip() for value in (inputs.source, inputs.source_ref, inputs.available_evidence)):
            raise ValueError("请提供来源、定位与时间证据")
        fields = inputs.model_dump(mode="json")
        payload = {key: fields[key] for key in
                   ("open", "pre_close", "prior_close", "trading_status", "risk_warning", "price_limit_rate")}
        row = {key: fields[key] for key in ("source", "source_ref", "available_evidence")}
        row.update(series="daily_open", symbol=entry["symbol"], trade_date=review["session"],
                   received_at=received.isoformat(), available_at=available.isoformat(), payload=payload,
                   unit={"price": "CNY/share"})
        return {"observation": row, "opening_already_settled": entry["shadow"] is not None,
                **append_observations(data_dir, [row])}

    @app.post("/api/reviews/{registration_id}/settle")
    def settle_review(registration_id: str, clock: ReviewClock):
        return decisions.settle(registration_id, now=clock.now)

    @app.post("/api/reviews/{registration_id}/outcomes")
    def record_outcome(registration_id: str, outcome: OutcomeInput):
        return decisions.record_outcome(registration_id, **outcome.model_dump())

    @app.post("/api/reviews/{registration_id}/findings")
    def record_finding(registration_id: str, finding: FindingInput):
        return decisions.record_finding(registration_id, **finding.model_dump())

    @app.exception_handler(ValueError)
    @app.exception_handler(KeyError)
    @app.exception_handler(FileNotFoundError)
    async def application_error(request: Request, error: Exception):
        return JSONResponse(status_code=400, content={"detail": str(error)})

    app.mount("/assets", StaticFiles(directory=ASSETS), name="workbench")
    return app

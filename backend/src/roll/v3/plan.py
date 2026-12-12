"""Local after-close input freezing and immutable TradingPlan publication."""
from collections import defaultdict
from dataclasses import asdict, replace
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import re
from sqlite3 import Connection
from uuid import uuid4

from roll.market.calendar import extended_sessions, is_session, lookback_sessions
from roll.market.rules import next_trading_day
from roll.v3.account import AccountLedger
from roll.v3.commitments import SCHEMA as COMMITMENT_SCHEMA, money, project_reservation
from roll.v3.decision_controls import carry_exit, conditions, exit_targets
from roll.v3.decision import DecisionData, DecisionRules, SecurityInput, decide, uncommitted_cash, valuation
from roll.v3.industry_sources import STOCK
from roll.v3.market import LIVE_RUN, get_snapshot, read_research_features, read_snapshot, utc_timestamp
from roll.v3.market_research import DEFAULT_BENCHMARK, freeze_symbol_market, industry_at
from roll.v3.portfolio_valuation import freeze_drawdown
from roll.v3.plan_replay import DecisionBatch, LEGACY_DECISION_RULES_VERSION, replay, replay_legacy
from roll.v3.plan_revision import revision_comparison
from roll.v3.research import ResearchDossiers
from roll.v3.storage import database, ensure_schema, instant, json_text, session_time, sessions
from roll.v3.watchlist import tracking_states
from roll.v3.subjective_plans import associated_plan
from roll.v3.strategy import StrategyRegistry, signal_at


_SCHEMA = """
CREATE TABLE IF NOT EXISTS plan_decision_input (reference TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS comparison_session (
    book_id TEXT NOT NULL, session TEXT NOT NULL, context TEXT NOT NULL,
    PRIMARY KEY(book_id,session)
);
CREATE TABLE IF NOT EXISTS plan_revision (
    plan_id TEXT PRIMARY KEY,
    book_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    session TEXT NOT NULL,
    revision INTEGER NOT NULL,
    as_of TEXT NOT NULL,
    published_at TEXT NOT NULL,
    valid_until TEXT NOT NULL,
    replaces_plan_id TEXT REFERENCES plan_revision(plan_id),
    input_hash TEXT NOT NULL,
    payload TEXT NOT NULL,
    UNIQUE (book_id, symbol, session, revision)
);
CREATE TABLE IF NOT EXISTS active_plan (
    book_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    session TEXT NOT NULL,
    plan_id TEXT NOT NULL REFERENCES plan_revision(plan_id),
    PRIMARY KEY (book_id, symbol, session)
);
CREATE TABLE IF NOT EXISTS plan_followup_research (
    plan_id TEXT NOT NULL REFERENCES plan_revision(plan_id),
    basis TEXT NOT NULL, recorded_at TEXT NOT NULL, PRIMARY KEY(plan_id, basis)
);
CREATE TABLE IF NOT EXISTS plan_reservation (
    plan_id TEXT PRIMARY KEY REFERENCES plan_revision(plan_id),
    max_amount TEXT NOT NULL,
    order_quantity INTEGER NOT NULL,
    expires_at TEXT NOT NULL
);
""" + COMMITMENT_SCHEMA


class PlanLedger:
    """Publish together with the caller's same-account/session records when a DB is supplied."""

    def __init__(self, data_dir, *, db: Connection | None = None):
        self.data_dir = data_dir
        self.db = db

    def initialize_account(self, book_id, *, cash, available_cash, lots, simulated, now, effective_at, **budget):
        if instant(effective_at) > instant(now) or available_cash > cash:
            raise ValueError("请核对生效时间和可用现金")
        with database(self.data_dir, db=self.db, write=True) as db:
            accounts = AccountLedger(self.data_dir, db=db)
            accounts.initialize(book_id, cash=cash, available_cash=available_cash, lots=lots, simulated=simulated,
                                effective_at=effective_at, known_at=now)
            accounts.set_risk_budget(book_id, budget_id="opening", effective_at=effective_at, known_at=now, **budget)

    def adjust_cash_reserve(self, book_id, symbol, budget_id, cash_reserve, now, **terms):
        """Append a budget and recheck this book's candidates against their frozen quotes."""
        cutoff = instant(now)
        with database(self.data_dir, db=self.db, write=True) as db:
            session = _decision_session(cutoff, db)
            accounts = AccountLedger(self.data_dir, db=db)
            budget = accounts.snapshot(book_id, as_of=cutoff).risk_budget
            if not budget or budget.budget_id != budget_id:
                raise ValueError("生效预算已变化，请刷新后核对")
            changed = replace(budget, cash_reserve=cash_reserve, **terms)
            if changed == budget:
                raise ValueError("现金预留与当前预算相同")
            updated = replace(changed, budget_id=uuid4().hex, effective_at=cutoff, known_at=cutoff)
            accounts.set_risk_budget(book_id, **asdict(updated))

            active = PlanLedger(self.data_dir, db=db).active(book_id, session, release_cutoff=cutoff)
            snapshots = {plan["symbol"]: plan["snapshot_id"] for plan in active}
            context = db.execute("SELECT context FROM comparison_session WHERE book_id=? AND session=?",
                                 (book_id, session)).fetchone()
            options = json.loads(context[0]) if context else {}
            if "simulated" not in options:
                options["simulated"] = accounts.baseline_role(book_id)
            candidates = set(options.pop("symbols", ())) | snapshots.keys()
            if symbol:
                candidates.add(symbol.strip().upper())
            if not candidates:
                return {"budget_id": updated.budget_id, "decision": {"plans": [], "tradeoff": None,
                        "snapshot_id": None, "current_executable_versions": {}}}
            groups = defaultdict(list)
            for candidate in sorted(candidates):
                groups[snapshots.get(candidate)].append(candidate)
            allocation_changed = any(getattr(changed, key) != getattr(budget, key)
                                     for key in ("scheduled_outflows", "max_drawdown_amount", "max_drawdown_fraction"))
            revisions = []
            for snapshot_id, symbols in groups.items():
                result = generate_plans(self.data_dir, db=db, book_id=book_id, symbols=symbols,
                                        snapshot_id=snapshot_id, account_known_at=cutoff,
                                        publish=False, recheck=True, recheck_symbols=symbols,
                                        preserve_confirmations=not allocation_changed,
                                        trigger_reason="风险预算调整" if allocation_changed else "现金预留调整",
                                        trigger_effective_at=updated.effective_at, **options)
                revisions.extend(result["plans"])
            # The final group sees all revisions and the book's final executable versions.
            decision = {**result, "plans": revisions, "tradeoff": _tradeoff(revisions),
                        "snapshot_id": result["snapshot_id"] if len(groups) == 1 else None}
            return {"budget_id": updated.budget_id, "decision": decision}

    def read(self, plan_id):
        """Read a revision by ID, including replaced or expired plans."""
        with database(self.data_dir, db=self.db) as db:
            ensure_schema(db, _SCHEMA)
            row = db.execute("SELECT payload FROM plan_revision WHERE plan_id = ?", (plan_id,)).fetchone()
            return self._with_comparison(db, json.loads(row["payload"])) if row else None

    def replay(self, plan_id):
        """Recompute a published revision from its original account-wide decision inputs."""
        with database(self.data_dir, db=self.db) as db:
            ensure_schema(db, _SCHEMA)
            row = db.execute("""SELECT p.payload, i.payload AS inputs FROM plan_revision p
                                LEFT JOIN plan_decision_input i ON i.reference=json_extract(p.payload,'$.decision_input_id')
                                WHERE p.plan_id=?""", (plan_id,)).fetchone()
            if row is None:
                return None
            plan = json.loads(row["payload"])
            if row["inputs"] is None:
                if plan.get("decision_rules_version") == LEGACY_DECISION_RULES_VERSION:
                    return replay_legacy(self.data_dir, db, PlanLedger(self.data_dir, db=db), plan)
                raise ValueError("此计划缺少冻结裁决输入，仍可按版本读取原计划")
            return replay(plan, row["inputs"])

    def _with_comparison(self, db, plan, *, known_at=None):
        if "revision_comparison" not in plan:
            previous = db.execute("SELECT payload FROM plan_revision WHERE plan_id=?",
                                  (plan.get("replaces_plan_id"),)).fetchone()
            plan["revision_comparison"] = revision_comparison(
                self.data_dir, db, json.loads(previous["payload"]) if previous else None, plan)
        links = db.execute("SELECT basis, recorded_at FROM plan_followup_research WHERE plan_id=? "
                           "AND (? IS NULL OR recorded_at<=?) ORDER BY recorded_at, rowid",
                           (plan["plan_id"], known_at, known_at)).fetchall()
        if links:
            plan["followup_research"] = [dict(json.loads(row["basis"]), recorded_at=row["recorded_at"]) for row in links]
        return plan

    def active(self, book_id, session=None, *, release_cutoff=None):
        """Read the current revisions, scoped to a trading session when specified."""
        now = utc_timestamp(release_cutoff)
        with database(self.data_dir, db=self.db) as db:
            ensure_schema(db, _SCHEMA)
            rows = db.execute(
                """SELECT r.payload FROM active_plan a JOIN plan_revision r ON a.plan_id = r.plan_id
                   WHERE a.book_id = ? AND (? IS NULL OR a.session = ?)
                   AND NOT EXISTS (SELECT 1 FROM commitment_event e WHERE e.plan_id = a.plan_id
                                   AND e.kind = 'release' AND e.effective_at <= ? AND e.known_at <= ?)
                   ORDER BY a.session, a.symbol""",
                (book_id, session, session, now, now),
            ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def revisions(self, book_id, session, *, as_of):
        """Read revisions from a session that had been published by the observation time."""
        cutoff = utc_timestamp(as_of)
        with database(self.data_dir, db=self.db) as db:
            ensure_schema(db, _SCHEMA)
            rows = db.execute(
                """SELECT payload FROM plan_revision
                   WHERE book_id = ? AND session = ? AND as_of <= ? AND published_at <= ?
                   ORDER BY symbol, revision""", (book_id, session, cutoff, cutoff),
            ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def reservations(self, book_id, *, as_of, known_at=None, replacing_session=None, replacing_symbols=None):
        """Read commitments visible to the next account-wide decision."""
        balances = self._reservation_balances(book_id, as_of, known_at, replacing_session, replacing_symbols)
        return tuple(reservation for _, reservation in balances if reservation.remaining or reservation.quantity)

    def _reservation_balances(self, book_id, as_of, known_at, replacing_session=None, replacing_symbols=None,
                              plan_id=None, before_rowid=None):
        as_of = utc_timestamp(as_of)
        known_at = utc_timestamp(known_at) if known_at is not None else as_of
        with database(self.data_dir, db=self.db) as db:
            ensure_schema(db, _SCHEMA)
            rows = db.execute(
                """WITH visible_plans AS (
                       SELECT *, ROW_NUMBER() OVER (
                           PARTITION BY symbol, session ORDER BY revision DESC
                       ) AS latest FROM plan_revision
                       WHERE book_id = ? AND as_of <= ? AND published_at <= ? AND (? IS NULL OR rowid < ?)
                   )
                   SELECT v.plan_id, v.symbol, v.session, v.latest, json_extract(v.payload, '$.action') AS side,
                          (json_extract(v.payload,'$.action')='SELL' OR
                           COALESCE(json_extract(v.payload,'$.confirmation_status'),'')='CONFIRMED') AS locally_authorized,
                          json_extract(v.payload,'$.comparison.risk.stop_price') AS stop_price,
                          COALESCE(r.max_amount, '0') AS max_amount,
                          COALESCE(r.order_quantity, json_extract(v.payload, '$.quantity')) AS order_quantity,
                          COALESCE(r.expires_at, v.valid_until) AS expires_at
                   FROM visible_plans v LEFT JOIN plan_reservation r ON v.plan_id = r.plan_id
                   WHERE side IN ('BUY', 'SELL') AND COALESCE(json_extract(v.payload,'$.confirmation_status'),'') <> 'PREVIEW' AND (v.plan_id = ? OR (
                       v.latest = 1 AND COALESCE(r.expires_at, v.valid_until) > ?
                   ) OR EXISTS (
                       SELECT 1 FROM commitment_event c
                       WHERE c.plan_id = v.plan_id AND c.effective_at <= ? AND c.known_at <= ?
                   )) ORDER BY v.session, v.symbol, v.revision""",
                (book_id, as_of, known_at, before_rowid, before_rowid, plan_id, as_of, as_of, known_at),
            ).fetchall()
            if not rows:
                return []
            events = defaultdict(list)
            for event in db.execute(
                """SELECT * FROM commitment_event WHERE book_id = ? AND effective_at <= ? AND known_at <= ?
                   ORDER BY effective_at, known_at, seq""", (book_id, as_of, known_at),
            ):
                events[event["plan_id"]].append(event)
            fills = defaultdict(list)
            for fill in AccountLedger(self.data_dir, db=db).effective_fills(book_id, as_of=as_of, known_at=known_at):
                fills[fill["plan_id"]].append(fill)
        return [project_reservation(row, events[row["plan_id"]], fills[row["plan_id"]], as_of=as_of,
                                    replacing_session=replacing_session, replacing_symbols=replacing_symbols)
                for row in rows]

    @staticmethod
    def _confirmed_buys(balances, session=None):
        return {details["symbol"]: details["plan_id"] for details, _ in balances
                if details["side"] == "BUY" and details["local_remaining_quantity"]
                and (session is None or details["session"] == session)}

    def commitment_summary(self, book_id, *, as_of=None, known_at=None, plan_id=None, include_confirmed_buys=False,
                           persist=True):
        """Read current commitments and their impact on the broker's available cash."""
        as_of = utc_timestamp(as_of)
        with database(self.data_dir, write=True, db=self.db) as db:
            account = AccountLedger(self.data_dir, db=db).snapshot(book_id, as_of=as_of, known_at=known_at,
                                                                  persist=persist)
            ledger = PlanLedger(self.data_dir, db=db)
            balances = ledger._reservation_balances(book_id, as_of, known_at, plan_id=plan_id)
            if include_confirmed_buys:
                confirmed_buys = ledger._confirmed_buys(balances)
        remaining = sum((reservation.remaining for _, reservation in balances), Decimal(0))
        broker_offset = sum((reservation.broker_offset for _, reservation in balances), Decimal(0))
        budget = account.risk_budget
        net = remaining - broker_offset
        return {"book_id": book_id, "as_of": as_of, "known_at": account.known_at,
                **({"confirmed_buys": confirmed_buys} if include_confirmed_buys else {}),
                "account_snapshot_id": account.snapshot_id, "cash": money(account.cash),
                "broker_available_cash": money(account.available_cash),
                "cash_reserve": money(budget.cash_reserve) if budget else None,
                "scheduled_outflows": [{**item, "amount": money(item["amount"]), "remaining": money(item["remaining"])}
                                      for item in account.scheduled_balances],
                "unpaid_outflows": money(account.unpaid_outflows),
                "reserve_total": money(budget.cash_reserve + account.unpaid_outflows) if budget else None,
                "cash_contributions": [flow for flow in account.cash_flows if Decimal(flow["delta"]) > 0],
                "remaining_commitment": money(remaining), "broker_frozen_offset": money(broker_offset),
                "net_commitment": money(net), "cash_available_to_allocate": money(uncommitted_cash(account, budget, net)),
                "plans": [details for details, reservation in balances if details["plan_id"] == plan_id
                          or (plan_id is None and (reservation.remaining or reservation.quantity))]}

    def record_condition(self, book_id, *, plan_id, event_id, status, effective_at, expires_at=None,
                         description=None, known_at=None):
        """Register or revoke the user's cross-day execution condition."""
        effective_at = utc_timestamp(effective_at)
        expires_at = utc_timestamp(expires_at) if expires_at is not None else None
        if status not in {"active", "revoked"} or (status == "active" and not (expires_at and expires_at > effective_at)):
            raise ValueError("跨日条件状态须为 active 或 revoked，生效条件须指定晚于生效时间的有效期")
        return self._record_commitment(
            book_id, plan_id, event_id, "condition", plan_id, status, effective_at, known_at,
            {"expires_at": expires_at, "description": description},
        )

    def release_plan(self, book_id, *, plan_id, event_id, effective_at, known_at=None):
        """End local execution authority while keeping broker commitments outstanding."""
        return self._record_commitment(book_id, plan_id, event_id, "release", plan_id, "released",
                                       utc_timestamp(effective_at), known_at, {})

    def record_order(self, book_id, *, plan_id, order_id, event_id, status, effective_at,
                     known_at=None, max_amount=None, order_quantity=None, broker_frozen=None,
                     broker_available_cash=None):
        """Register a user-confirmed external order or a subsequent broker result."""
        if not order_id or status not in {"pending", "cancelled", "expired", "filled"}:
            raise ValueError("委托须包含券商委托标识，状态须为 pending、cancelled、expired 或 filled")
        if order_quantity is not None and (type(order_quantity) is not int or order_quantity <= 0):
            raise ValueError("委托股数须为正整数")
        amounts = {key: _nonnegative(value) for key, value in {
            "max_amount": max_amount, "broker_frozen": broker_frozen,
            "broker_available_cash": broker_available_cash,
        }.items()}
        return self._record_commitment(
            book_id, plan_id, event_id, "order", order_id, status, utc_timestamp(effective_at), known_at,
            {"order_quantity": order_quantity, **amounts},
        )

    def _record_commitment(self, book_id, plan_id, event_id, kind, reference, status, effective_at, known_at, payload):
        known_at = utc_timestamp(known_at)
        encoded = json_text(payload)
        with database(self.data_dir, write=True, db=self.db) as db:
            ensure_schema(db, _SCHEMA)
            plan = db.execute("SELECT payload FROM plan_revision WHERE book_id = ? AND plan_id = ?",
                              (book_id, plan_id)).fetchone()
            if plan is None or json.loads(plan["payload"])["action"] not in {"BUY", "SELL"}:
                raise ValueError(f"找不到账本 {book_id} 可登记承诺的交易计划 {plan_id}")
            basis = json.loads(plan["payload"])
            if basis["action"] == "BUY" and basis.get("confirmation_status") == "PREVIEW":
                raise ValueError("请先确认买入候选，再登记该确认版本的委托")
            state = (plan_id, kind, reference, status, effective_at, encoded)
            previous = db.execute(
                """SELECT plan_id, kind, reference_id, status, effective_at, payload FROM commitment_event
                   WHERE book_id = ? AND event_id = ?""", (book_id, event_id),
            ).fetchone()
            if previous is not None:
                if tuple(previous) != state:
                    raise ValueError(f"承诺事件标识 {event_id} 已用于另一条事实，请使用新标识")
                return event_id
            if kind == "order" and db.execute(
                """SELECT 1 FROM commitment_event
                   WHERE book_id = ? AND kind = 'order' AND reference_id = ? AND plan_id <> ? LIMIT 1""",
                (book_id, reference, plan_id),
            ).fetchone() is not None:
                raise ValueError(f"券商委托 {reference} 已关联其他计划版本")
            db.execute(
                """INSERT INTO commitment_event (book_id, event_id, plan_id, kind, reference_id, status,
                                                 effective_at, payload, known_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (book_id, event_id, *state, known_at),
            )
            if payload.get("broker_available_cash") is not None:
                AccountLedger(self.data_dir, db=db).record_cash(
                    book_id, event_id=f"order:{event_id}", delta=0, effective_at=effective_at, known_at=known_at,
                    broker_available_after=payload["broker_available_cash"], plan_id=plan_id,
                    reason=f"券商委托 {reference} 回报的可用现金", source="broker",
                )
            if kind in {"release", "order"}:
                recalculate_candidates(self.data_dir, db, book_id, effective_at, known_at,
                                       f"{'撤销确认' if kind == 'release' else '委托回报'} {event_id}")
        return event_id

    def publish(self, plans, *, published_at=None, decision_batch=None):
        """Atomically save revisions, replace current pointers and register maximum cash commitments."""
        plans = tuple(plans)
        identity = {(plan.book_id, plan.session, plan.as_of, plan.simulated) for plan in plans}
        if len(identity) > 1 or len({plan.symbol for plan in plans}) != len(plans):
            raise ValueError("一次计划发布须使用同一账户、裁决时点与交易时段，每个标的仅一份")
        published_at = utc_timestamp(published_at)
        with database(self.data_dir, write=True, db=self.db) as db:
            ensure_schema(db, _SCHEMA)
            if plans:
                AccountLedger(self.data_dir, db=db).require_role(plans[0].book_id, simulated=plans[0].simulated)
            reference = decision_batch.store(db) if plans and decision_batch is not None else None
            return [self._publish(db, plan, published_at, reference) for plan in plans]

    def _publish(self, db, plan, published_at, decision_input_id=None):
        if plan.action == "BUY" and plan.confirmation_status == "PENDING":
            plan = replace(plan, confirmation_status="PREVIEW")
        payload = plan.as_dict()
        if decision_input_id is not None:
            payload["decision_input_id"] = decision_input_id
        input_hash = sha256(json_text(payload).encode()).hexdigest()
        key = (plan.book_id, plan.symbol, plan.session)
        current = db.execute(
            """SELECT r.* FROM active_plan a JOIN plan_revision r ON a.plan_id = r.plan_id
               WHERE a.book_id = ? AND a.symbol = ? AND a.session = ?""", key,
        ).fetchone()
        if current and current["input_hash"] == input_hash:
            released = db.execute("SELECT 1 FROM commitment_event WHERE plan_id=? AND kind='release'"
                                  " AND effective_at<=? AND known_at<=?",
                                  (current["plan_id"], published_at, published_at)).fetchone()
            if not released:
                return self._with_comparison(db, json.loads(current["payload"]))
        if current and (current["as_of"] > plan.as_of or current["published_at"] > published_at):
            raise ValueError(f"{plan.symbol} 已有更新的计划裁决，请使用预览读取历史输入")

        previous = json.loads(current["payload"]) if current else {}
        if previous.get("action") in {"BUY", "SELL"}:
            fills = AccountLedger(self.data_dir, db=db).effective_fills(
                plan.book_id, plan_id=current["plan_id"], as_of=plan.effective_at, known_at=plan.account_known_at)
            filled = sum(f["payload"]["quantity"] for f in fills if f["payload"]["side"] == previous["action"]
                         and f["payload"]["symbol"] == plan.symbol)
            if filled >= previous["quantity"]:
                self._link_followup(db, previous, plan, published_at)
                return self._with_comparison(db, previous)

        replaces = current["plan_id"] if current else None
        revision = current["revision"] + 1 if current else 1
        plan_id = sha256(json_text((input_hash, replaces)).encode()).hexdigest()
        stored = {
            **payload, "plan_id": plan_id, "revision": revision, "replaces_plan_id": replaces,
            "published_at": published_at,
        }
        stored["revision_comparison"] = revision_comparison(self.data_dir, db, previous, stored)
        stored["changes"] = {k: {"previous": previous.get(k), "current": stored.get(k)}
                             for k in ("action", "quantity", "cash_reserved", "dossier_version", "account_snapshot_id",
                                       "confirmation_status") if previous.get(k) != stored.get(k)}
        db.execute(
            """INSERT INTO plan_revision (plan_id, book_id, symbol, session, revision, as_of, published_at,
                                         valid_until, replaces_plan_id, input_hash, payload)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (plan_id, *key, revision, plan.as_of, published_at, plan.valid_until, replaces, input_hash,
             json_text(stored)),
        )
        db.execute(
            """INSERT INTO active_plan (book_id, symbol, session, plan_id) VALUES (?, ?, ?, ?)
               ON CONFLICT (book_id, symbol, session) DO UPDATE SET plan_id = excluded.plan_id""",
            (*key, plan_id),
        )
        if plan.action in {"BUY", "SELL"} and plan.confirmation_status != "PREVIEW":
            db.execute(
                """INSERT INTO plan_reservation (plan_id, max_amount, order_quantity, expires_at)
                   VALUES (?, ?, ?, ?)""",
                (plan_id, str(plan.cash_reserved), plan.quantity, plan.valid_until),
            )
        carry_exit(db, self.data_dir, stored)
        return stored

    def _link_followup(self, db, previous, plan, published_at):
        plan_id = previous["plan_id"]
        last = db.execute("SELECT basis FROM plan_followup_research WHERE plan_id=? "
                          "ORDER BY recorded_at DESC, rowid DESC LIMIT 1", (plan_id,)).fetchone()
        baseline = json.loads(last[0]) if last else {
            "dossier_version": previous.get("dossier_version"),
            "subjective_version": (previous.get("subjective_plan") or {}).get("version")}
        terms = plan.subjective_plan or {}
        versions = dict(dossier_version=plan.dossier_version, subjective_version=terms.get("version"))
        sources = defaultdict(list)
        if versions["dossier_version"] and versions["dossier_version"] != baseline["dossier_version"]:
            dossier = ResearchDossiers(self.data_dir).version(plan.symbol, plan.dossier_version, db=db)
            sources[dossier.get("source_result_id")].append("dossier")
        if versions["subjective_version"] and versions["subjective_version"] != baseline["subjective_version"]:
            sources[terms.get("source_result_id")].append("subjective")
        for source, groups in sources.items():
            basis = dict(**versions, source_result_id=source, source_groups=groups)
            db.execute("INSERT OR IGNORE INTO plan_followup_research VALUES (?,?,?)",
                       (plan_id, json_text(basis), published_at))


def _nonnegative(value):
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError("委托金额、冻结金额及可用现金须为非负金额") from error
    if not amount.is_finite() or amount < 0:
        raise ValueError("委托金额、冻结金额及可用现金须为非负金额")
    return money(amount)


def _observed_price(value):
    if value is None:
        return None
    try:
        number = Decimal(str(value))
    except (TypeError, ValueError, InvalidOperation):
        return None
    return number if number.is_finite() and number > 0 else None


def _daily_status(rows, dates):
    bars = {row["trade_date"]: row["payload"] for row in rows}
    prices = [_observed_price(bars.get(day, {}).get("close")) for day in dates]
    if len(prices) < 21 or any(price is None for price in prices):
        return "unknown"
    change = prices[-1] / prices[0] - 1
    if change > Decimal("0.03"):
        return "uptrend"
    if change < Decimal("-0.03"):
        return "downtrend"
    return "range"


def _load_inputs(data_dir, snapshot, symbols, registry, day, session, cutoff, rules, db, *, market_cutoff, legacy_industry=False):
    snapshot_id = snapshot["snapshot_id"]
    begin = max(date.fromisoformat(day) - timedelta(days=40), date(2013, 1, 1)).isoformat()
    extension = snapshot.get("calendar_extension") or extended_sessions(db)
    regime_dates = list(sessions(begin, day, extension))[-21:]
    industries = {symbol: industry_at(data_dir, snapshot_id, symbol, day, market_cutoff, db, legacy=legacy_industry) for symbol in symbols}
    scope = set(symbols) | ({DEFAULT_BENCHMARK} | set(industries.values())) - {None}
    observations = {
        symbol: read_snapshot(data_dir, snapshot_id, symbol=symbol, start=begin, end=day,
                              cutoff=market_cutoff, db=db)
        for symbol in scope
    }
    states = {symbol: _daily_status(out["observations"], regime_dates) for symbol, out in observations.items()}
    securities = {}
    for symbol in symbols:
        out = observations[symbol]
        rows = out["observations"]
        if not any(_observed_price(row["payload"].get("close")) for row in rows):
            rows = read_snapshot(data_dir, snapshot_id, symbol=symbol, end=day,
                                 cutoff=market_cutoff, db=db)["observations"]
        latest = next((row for row in reversed(rows) if row["trade_date"] == day or
                       _observed_price(row["payload"].get("close")) is not None), None)
        data_date = latest["trade_date"] if latest else None
        bar = latest["payload"] if latest else {}
        window = regime_dates
        if data_date and data_date != day:
            start = max(date(2013, 1, 1), date.fromisoformat(data_date) - timedelta(days=45))
            window = list(sessions(start.isoformat(), data_date, extension))[-21:]
        traded_closes = {r["trade_date"]: _observed_price(r["payload"].get("close")) for r in rows
                         if r["payload"].get("trading_status") == "trading"}
        changes = [abs(traded_closes[b] / traded_closes[a] - 1) for a, b in zip(window, window[1:])
                   if traded_closes.get(a) and traded_closes.get(b)]
        close = _observed_price(bar.get("close"))
        # Use the last visible mark when today's quote is unavailable, retaining unknown tradeability.
        mark = close or next((_observed_price(row["payload"].get("close")) for row in reversed(rows)
                              if _observed_price(row["payload"].get("close")) is not None), None)
        industry = industries[symbol]
        signals = {
            version: signal_at(data_dir, version, snapshot_id, symbol=symbol, as_of=cutoff, db=db, trade_date=data_date, market_cutoff=market_cutoff)
            for entry in registry[symbol] if (version := entry["strategy"]["version"]) and (
                entry["production_eligible"] or (
                    rules.simulated and version in rules.strategy_versions and entry["simulation_eligible"]
                )
            )
        }
        market_state = states[DEFAULT_BENCHMARK]
        industry_state, stock_state = states.get(industry, "unknown"), states[symbol]
        trading_status = bar.get("trading_status", "unknown")
        if trading_status == "trading" and close is None:
            trading_status = "unknown"
        research_facts = read_research_features(data_dir, snapshot_id, symbol=symbol, cutoff=market_cutoff, db=db)
        quote_cutoff = min(snapshot["as_of"], utc_timestamp(market_cutoff))
        if data_date and data_date < day:
            quote_cutoff = latest["selected_available_at"]
        market_features = dict(data_date=data_date, market_as_of=quote_cutoff,
                               market_gap=None if data_date == day else f"{day} 缺当日收盘，最近数据 {data_date or '未知'}",
                               daily_variation=sum(changes) / len(changes) if changes else None,
                               daily_variation_sessions=len(changes), close=close, market_state=market_state, industry_state=industry_state,
                               stock_state=stock_state, suspended=trading_status == "suspended",
                               trading_status_unknown=trading_status == "unknown", close_unavailable=close is None,
                               volume=bar.get("volume"), amount=bar.get("amount"),
                               turnover_rate=bar.get("turnover_rate"))
        features = {**{name: row["payload"].get("value") for name, row in research_facts.items()}, **market_features}
        security = SecurityInput(
            close=mark, trading_status=trading_status, industry=industry,
            industry_state=industry_state, stock_state=stock_state, signals=signals,
            upper_limit=_observed_price(bar.get("upper_limit")), lower_limit=_observed_price(bar.get("lower_limit")),
            features=features,
            feature_observations={
                name: {**{field: row[field] for field in ("seq", "trade_date", "source", "source_ref",
                                                         "selected_available_at")}, "value": features[name]}
                for name, row in research_facts.items() if name not in market_features
            },
        )
        securities[symbol] = security
    return DecisionData(cutoff, session, snapshot_id, securities, states[DEFAULT_BENCHMARK])


def _historical_samples(db, registry):
    """Read only metrics from the independent report referenced by this visible registry version."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='experiment_run'").fetchone():
        return
    for entries in registry.values():
        for entry in entries:
            run = entry["acceptance"]["independent_run"] or {}
            if not run.get("evidence_ref"):
                continue
            row = db.execute("""SELECT json_extract(report,'$.windows.acceptance') FROM experiment_run
                                WHERE run_id=? AND report_id=?""", (run["run_id"], run["evidence_ref"])).fetchone()
            if row and row[0]:
                window = json.loads(row[0])
                trend = window["paths"]["trend"]
                entry["historical_sample"] = {k: trend.get(k) for k in (
                    "fills", "completed_round_trips", "wins", "losses", "win_rate", "profit_loss_ratio")}
                entry["historical_sample"].update(start=window["start"], end=window["end"],
                                                  evaluable_sessions=window["evaluable_sessions"])


def _tradeoff(plans):
    feasible = [p for p in plans if p["comparison"]["confirmable"]]
    tradeoff = None
    if len(feasible) > 1:
        tradeoff = "；".join(f"{p['symbol']} 拟买 {p['quantity']} 股，占用 {p['cash_reserved']} 元" for p in feasible)
        available = Decimal(feasible[0]["comparison"]["account"]["initial_cash"])
        total = sum(Decimal(p["cash_reserved"]) for p in feasible)
        tradeoff += (f"；同时确认比可分配现金多 {money(total - available)} 元，须择一或缩减组合。" if total > available
                     else f"；合计占用 {money(total)} 元，现金余量 {money(available - total)} 元，组合仍须复核仓位上限。")
    return tradeoff


def _decision_session(cutoff, db):
    day = cutoff.date()
    extension = extended_sessions(db)
    return (day if is_session(day, extension) and cutoff < session_time(day, 15)
            else next_trading_day(day, extension)).isoformat()


def preview_terms(data_dir, book_id, symbol, as_of, *, proposed_subjective, proposed_dossier=None, db=None):
    """Compare effective and reviewed terms using the same positions, commitments and observations."""
    return generate_plans(data_dir, db=db, book_id=book_id, as_of=as_of, symbols=[symbol], publish=False,
                          terms_preview=(symbol.upper(), proposed_subjective, proposed_dossier))


def _tracking_inputs(data, registry, tracking, held, watched, inputs, compare):
    securities = {}
    entries = {}
    for symbol, security in data.securities.items():
        mode = tracking.get(symbol, {}).get("mode")
        candidates = registry[symbol]
        if symbol in held and symbol not in watched:
            mode = "removed"
        if inputs.subjective_plans.get(symbol) and mode != "removed":
            mode = None  # The account explicitly associated its own plan.
        if inputs.simulated and mode in {"observe", "plan"} and any(
            e["strategy"]["version"] in inputs.strategy_versions for e in candidates
        ):
            mode = None
        features = {**security.features, "requires_tracking": mode == "observe",
                    "tracking_stopped": mode == "removed" or mode == "observe" and not compare}
        securities[symbol] = replace(security, features=features)
        if mode == "removed":
            candidates = []
        elif mode == "observe" and not compare:
            candidates = [e for e in candidates if not inputs.simulated and not e["production_eligible"]]
        elif mode == "plan":
            candidates = [e for e in candidates if e["strategy"]["version"] == tracking[symbol]["strategy_version"]]
        entries[symbol] = candidates
    return replace(data, securities=securities), entries


def generate_plans(data_dir, *, book_id="real", as_of=None, symbols=(), snapshot_id=None, simulated=False,
                   strategy_versions=(), publish=True, db=None, allow_price_only=False, published_at=None,
                   rules=None, market_mode=LIVE_RUN, market_as_of=None, compare=False, confirm_symbols=(),
                   register_forward=False, confirmed_only=False, account_known_at=None, effective_at=None,
                   trigger_reason="计划生成", trigger_effective_at=None, recheck=False, preserve_confirmations=False, recheck_symbols=None, terms_preview=None):
    """Freeze and publish the next-session account plan; a caller can join it to an outer transaction."""
    chosen = {symbol.upper() for symbol in confirm_symbols}
    interactive = compare or bool(chosen)
    if interactive and publish:
        raise ValueError("独立试算与整批发布不能同时执行")
    inputs = rules or DecisionRules(simulated, tuple(strategy_versions), allow_price_only=allow_price_only)
    if chosen and (as_of or account_known_at or effective_at) and not inputs.simulated:
        raise ValueError("真实账户确认使用当前账户获知时点")
    with database(data_dir, write=True, db=db) as connection:
        cutoff = instant(account_known_at or as_of)
        day = cutoff.date()
        session = _decision_session(cutoff, connection)
        if not inputs.simulated and market_mode != LIVE_RUN:
            raise ValueError("真实账户计划须使用保留实际取得时间的 LIVE_RUN 数据快照")
        accounts = AccountLedger(data_dir, db=connection)
        if publish or chosen or compare or recheck:
            accounts.require_role(book_id, simulated=inputs.simulated)
        account = accounts.snapshot(book_id, as_of=effective_at or cutoff, known_at=cutoff)
        ledger = PlanLedger(data_dir, db=connection)
        confirmations = []
        if register_forward or preserve_confirmations:
            confirmations = [p for p in ledger.revisions(book_id, session, as_of=cutoff)
                             if p.get("confirmation_status") == "CONFIRMED"]
        pinned = {}
        if confirmations:
            pinned = {p["symbol"]: p for p in ledger.active(book_id, session, release_cutoff=cutoff)
                      if p.get("confirmation_status") == "CONFIRMED" and p["published_at"] <= utc_timestamp(cutoff)}
        selected = sorted({symbol.upper() for symbol in symbols or (STOCK,)}
                          | {p["symbol"] for p in confirmations}
                          | {lot.symbol for lot in account.lots}
                          | {receivable.symbol for receivable in account.receivables})
        if any(not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", symbol) for symbol in selected):
            raise ValueError("证券代码须包含交易所后缀，例如 600362.SH")
        research = ResearchDossiers(data_dir)
        strategies = StrategyRegistry(data_dir)
        dossiers = {symbol: research.effective_version(symbol, cutoff, db=connection) for symbol in selected}
        registry = {symbol: strategies.for_symbol(symbol, cutoff, include_ineligible=True, db=connection)
                    for symbol in selected}
        _historical_samples(connection, registry)
        associated = {symbol: p for symbol in selected if (p := associated_plan(connection, book_id, symbol, cutoff))}
        inputs = replace(inputs, subjective_plans=associated)
        if snapshot_id:
            snapshot = get_snapshot(data_dir, snapshot_id, db=connection)
            if not inputs.simulated and snapshot["use_mode"] != LIVE_RUN:
                raise ValueError("真实账户计划须使用保留实际取得时间的 LIVE_RUN 数据快照")
        else:
            slowest = max((entry["strategy"]["parameters"]["slow"] for entries in registry.values()
                           for entry in entries), default=60)
            start = max(day - timedelta(days=max(120, slowest * 3)), date(2013, 1, 1)).isoformat()
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name='observation'").fetchone():
                for symbol in selected:
                    latest = connection.execute("""SELECT MAX(trade_date) FROM observation WHERE series='daily_bar'
                        AND symbol=? AND trade_date<=? AND received_at<=?""",
                        (symbol, day.isoformat(), utc_timestamp(market_as_of or cutoff))).fetchone()[0]
                    if latest and latest < start:
                        start = max("2013-01-01", (date.fromisoformat(latest) - timedelta(days=120)).isoformat())
            snapshot = freeze_symbol_market(
                data_dir, selected, start, day.isoformat(), cutoff, connection,
                market_mode=market_mode, market_as_of=market_as_of or cutoff, dossiers=dossiers,
                feature_symbols=set(associated) | ({terms_preview[0]} if terms_preview else set()),
            )
        market_cutoff = min(cutoff, instant(market_as_of or snapshot["as_of"]))
        data = _load_inputs(data_dir, snapshot, selected, registry, day.isoformat(), session, cutoff, inputs,
                            connection, market_cutoff=market_cutoff)
        exits = exit_targets(data_dir, book_id, cutoff, connection)
        targets = {t["symbol"]: t for t in exits if t["status"] == "pending"}
        cancelled = {t["symbol"]: t["basis"] for t in exits if t["status"] == "cancelled"}
        # A session belongs to the confirmed adjustment, not to a mutable version name.
        # Look through releases and superseded revisions so a second edit cannot re-arm it.
        adjusted = set()
        adjustment_close = None
        if terms_preview or any(p["terms"].get("quantity_mode") for p in associated.values()):
            expected = lookback_sessions(session, 2, extended_sessions(connection))
            adjustment_close = expected[0] if len(expected) == 2 else None
            adjusted = {p["symbol"] for p in ledger.revisions(book_id, session, as_of=cutoff)
                        if p.get("confirmation_status") != "PREVIEW"
                        and p["action"] in {"BUY", "SELL", "RISK_EXIT_PENDING"}}
            if adjusted and publish and not recheck:
                # A second ordinary generation must not replace the confirmed
                # buy with its own duplicate-prevention WATCH and release cash.
                for old in ledger.active(book_id, session, release_cutoff=cutoff):
                    if (old["symbol"] in adjusted and old.get("confirmation_status") == "CONFIRMED"
                            and old["published_at"] <= utc_timestamp(cutoff) < old["valid_until"]):
                        pinned[old["symbol"]] = old
        tracking = tracking_states(connection)
        held = {lot.symbol for lot in account.lots}
        watched = {STOCK}
        if connection.execute("SELECT 1 FROM sqlite_master WHERE name='watchlist_item'").fetchone():
            watched = {row[0] for row in connection.execute("SELECT symbol FROM watchlist_item")}
        for symbol, security in data.securities.items():
            if adjustment_close and security.features.get("market_gap"):
                security.features["adjustment_close_current"] = security.features.get("data_date") == adjustment_close
            if symbol in adjusted:
                security.features["adjustment_recorded"] = True
            if targets.get(symbol, {}).get("basis", {}).get("manual_reduction"):
                security.features["remaining_adjustment"] = True
            security.features.update(cancelled_exit_version=cancelled.get(symbol, {}).get("version"),
                                     cancelled_subjective_version=cancelled.get(symbol, {}).get("subjective_version"),
                                     followups=conditions(data_dir, book_id, symbol, cutoff, connection),
                                     remaining_exit=targets.get(symbol, {}).get("remaining_quantity", 0))
        if recheck and not preserve_confirmations and recheck_symbols is None:
            recheck_symbols = {s.upper() for s in symbols} or set(selected)
        if interactive or terms_preview:
            reservations = ledger.reservations(book_id, as_of=account.effective_at, known_at=account.known_at)
        else:
            reservations = ledger.reservations(book_id, as_of=account.effective_at, known_at=account.known_at,
                                               replacing_session=session, replacing_symbols=(set(selected) if recheck_symbols is None
                                                                                   else set(recheck_symbols)) - pinned.keys())
        if not inputs.simulated:
            nav = valuation(account, data.securities)[3]
            basis = freeze_drawdown(connection, account, data.snapshot_id, nav)
            inputs = replace(inputs, drawdown_basis=basis)
        extra_reservations = inputs.reservations
        inputs = replace(inputs, reservations=(*reservations, *extra_reservations))
        if terms_preview:
            symbol, proposed_subjective, proposed_dossier = terms_preview
            proposed = dict(associated)
            if proposed_subjective is not None:
                proposed[symbol] = proposed_subjective
            outputs = {}
            for name, proposals, docs in (
                ("before", associated, dossiers),
                ("after", proposed, {**dossiers, symbol: proposed_dossier or dossiers[symbol]}),
            ):
                trial = replace(inputs, subjective_plans=proposals)
                scoped, eligible = _tracking_inputs(data, registry, tracking, held, watched, trial, True)
                evaluated = decide(scoped, account, account.risk_budget, docs, eligible, trial, allocate_shared=False)
                outputs[name] = next(p.as_dict() for p in evaluated if p.symbol == symbol)
            return {**outputs, "snapshot_id": data.snapshot_id, "account_snapshot_id": account.snapshot_id,
                    "session": session}
        data, registry = _tracking_inputs(data, registry, tracking, held, watched, inputs, compare)
        batch = DecisionBatch(replace(data, as_of=utc_timestamp(data.as_of)), account, dossiers, registry, inputs,
                              allocate_shared=not (interactive or recheck),
                              require_buy_confirmation=confirmed_only or (bool(confirmations) and not recheck))
        plans = batch.evaluate()
        for plan in plans:
            if plan.action == "RISK_EXIT_PENDING" or plan.reasons["P4"][0] in {"RISK_EXIT", "PARTIAL_RISK_EXIT"}:
                pinned.pop(plan.symbol, None)
        plans = tuple(replace(p, trigger_reason=trigger_reason, trigger_effective_at=trigger_effective_at) for p in plans)
        confirmed = []
        if chosen:
            active = ledger.active(book_id, session, release_cutoff=cutoff)
            if any(p["symbol"] in chosen and p["action"] == "BUY" and p.get("confirmation_status") == "CONFIRMED"
                   for p in active):
                raise ValueError("该时段已有已确认的买入计划")
            proposed = {plan.symbol: plan for plan in plans if plan.symbol in chosen and plan.action == "BUY"}
            if proposed.keys() != chosen:
                raise ValueError("所选标的未全部满足买入或加仓条件")
            # Keep all holdings in the valuation. Only the selected signals compete for allocation.
            combined_batch = replace(batch, allocate_shared=True, require_buy_confirmation=False,
                                     buy_symbols=tuple(sorted(chosen)))
            combined = combined_batch.evaluate()
            selected_plans = [plan for plan in combined if plan.symbol in chosen]
            if any(plan.quantity != proposed[plan.symbol].quantity or plan.action != "BUY" for plan in selected_plans):
                reasons = [reason for plan in selected_plans for reason in plan.comparison["drawdown"]["blocking_reasons"]]
                raise ValueError("组合超出共享资金、仓位或回撤上限，请重新选择" + ("：" + "；".join(reasons) if reasons else ""))
            confirmed = ledger.publish([replace(plan, confirmation_status="CONFIRMED", trigger_reason="用户确认") for plan in selected_plans],
                                       published_at=cutoff, decision_batch=combined_batch)
            inputs = replace(inputs, reservations=(*ledger.reservations(book_id, as_of=cutoff), *extra_reservations))
            batch = replace(batch, rules=inputs, allocate_shared=False, require_buy_confirmation=False)
            plans = tuple(plan for plan in batch.evaluate() if plan.symbol not in chosen)
        if interactive or recheck or (publish and not inputs.simulated and not book_id.startswith("review:")):
            ensure_schema(connection, _SCHEMA)
            previous = connection.execute("SELECT context FROM comparison_session WHERE book_id=? AND session=?",
                                          (book_id, session)).fetchone()
            scope = set(json.loads(previous[0])["symbols"]) if previous else set()
            context = dict(symbols=sorted(scope.union(selected)), simulated=inputs.simulated, strategy_versions=inputs.strategy_versions,
                           allow_price_only=inputs.allow_price_only)
            connection.execute("INSERT OR REPLACE INTO comparison_session VALUES (?,?,?)",
                               (book_id, session, json_text(context)))
        if chosen or recheck:
            already_confirmed = {p["symbol"] for p in ledger.active(book_id, session, release_cutoff=cutoff)
                                 if p.get("confirmation_status") == "CONFIRMED"}
            revision_scope = {s.upper() for s in symbols} or set(selected)
            pending = [replace(p, confirmation_status="PREVIEW" if p.action == "BUY" else "PENDING",
                               trigger_reason=trigger_reason if recheck else "确认后重算")
                       for p in plans if p.symbol not in already_confirmed or p.action in {"SELL", "RISK_EXIT_PENDING"} or
                       (recheck and not preserve_confirmations and p.symbol in revision_scope)]
            if recheck_symbols is not None:
                pending = [p for p in pending if p.symbol in recheck_symbols]
            result_plans = ledger.publish(pending, published_at=cutoff, decision_batch=batch)
        elif publish:
            stored = ledger.publish([plan for plan in plans if plan.symbol not in pinned],
                                    published_at=published_at, decision_batch=batch)
            by_symbol = {p["symbol"]: p for p in stored} | pinned
            result_plans = [by_symbol[p.symbol] for p in plans]
        else:
            result_plans = [
                pinned.get(p.symbol) or (replace(p, confirmation_status="PREVIEW") if p.action == "BUY" else p).as_dict()
                for p in plans
            ]
        balances = ledger._reservation_balances(book_id, cutoff, cutoff)
        active = {p["symbol"]: p for p in ledger.active(book_id, session, release_cutoff=cutoff)
                  if p["published_at"] <= utc_timestamp(cutoff) < p["valid_until"]}
        confirmed_buys = ledger._confirmed_buys(balances, session)
        remaining_ids = {details["plan_id"] for details, balance in balances if balance.quantity}
        sells = {symbol: p["plan_id"] for symbol, p in active.items()
                 if p["action"] == "SELL" and p["plan_id"] in remaining_ids}
        if compare:
            for p in result_plans:
                current = active.get(p["symbol"])
                published = ledger._with_comparison(connection, current, known_at=utc_timestamp(cutoff)) if current else {}
                p["active_revision_comparison"] = published.get("revision_comparison")
                if "followup_research" in published:
                    p["followup_research"] = published["followup_research"]
                if current and current.get("confirmation_status") == "CONFIRMED":
                    p["comparison"]["confirmable"] = False
                    p["comparison"]["blocking_reasons"].append("该时段已有已确认的买入计划")
        return {
            "tradeoff": _tradeoff(result_plans), "book_id": book_id, "as_of": utc_timestamp(data.as_of), "session": session, "snapshot_id": data.snapshot_id,
            "account_snapshot_id": account.snapshot_id,
            "current_executable_versions": confirmed_buys | sells,
            "confirmed_buys": confirmed_buys,
            **({"confirmed": confirmed} if chosen else {}),
            "plans": result_plans,
        }


def recalculate_candidates(data_dir, db, book_id, effective_at, known_at, reason):
    """Revalue the live comparison set in the transaction that recorded the account fact."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='comparison_session'").fetchone():
        return
    clock = instant(known_at)
    session = _decision_session(clock, db)
    row = db.execute("""SELECT context FROM comparison_session WHERE book_id=? AND session<=?
                        ORDER BY session DESC LIMIT 1""", (book_id, session)).fetchone()
    if row:
        generate_plans(data_dir, db=db, book_id=book_id, account_known_at=clock, effective_at=clock,
                       trigger_reason=reason, trigger_effective_at=effective_at, publish=False, recheck=True,
                       preserve_confirmations=True, **json.loads(row[0]))

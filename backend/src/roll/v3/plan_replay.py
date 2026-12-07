"""Persist a decision call once per portfolio and reconstruct its typed inputs offline."""
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json

from pydantic import TypeAdapter

from roll.v3.account import AccountLedger, AccountSnapshot
from roll.v3.decision import LEGACY_DECISION_RULES_VERSION, DecisionData, DecisionRules, decide
from roll.v3.decision_controls import exit_targets
from roll.v3.execution import ExecutionRules
from roll.v3.market import get_snapshot
from roll.v3.research import ResearchDossiers
from roll.v3.storage import instant, json_text
from roll.v3.strategy import StrategyRegistry


@dataclass(frozen=True)
class DecisionBatch:
    data: DecisionData
    account: AccountSnapshot
    dossiers: dict
    registry: dict
    rules: DecisionRules
    allocate_shared: bool = True
    require_buy_confirmation: bool = False
    buy_symbols: tuple[str, ...] | None = None

    def evaluate(self):
        return decide(self.data, self.account, self.account.risk_budget, self.dossiers, self.registry,
                      self.rules, allocate_shared=self.allocate_shared,
                      require_buy_confirmation=self.require_buy_confirmation, buy_symbols=self.buy_symbols)

    def store(self, db):
        encoded = json_text(asdict(self))
        reference = sha256(encoded.encode()).hexdigest()
        db.execute("INSERT OR IGNORE INTO plan_decision_input(reference, payload) VALUES (?,?)", (reference, encoded))
        return reference


_BATCH = TypeAdapter(DecisionBatch)


def replay(plan, encoded):
    inputs = json.loads(encoded)
    batch = _BATCH.validate_python(inputs)
    return _compare(plan, batch, inputs, legacy=False)


def _compare(plan, batch, inputs, *, legacy):
    decision = next(p for p in batch.evaluate() if p.symbol == plan["symbol"])
    recomputed = legacy_plan_payload(decision) if legacy else decision.as_dict()
    if recomputed["action"] == "BUY":
        recomputed["confirmation_status"] = ("CONFIRMED" if plan["symbol"] in (batch.buy_symbols or ())
                                             or legacy and plan["trigger_reason"] == "用户确认" else "PREVIEW")
    # The caller records publication metadata after arbitration.
    for field in ("trigger_reason", "trigger_effective_at"):
        recomputed.pop(field)
    differences = {k: {"published": plan.get(k), "recomputed": value}
                   for k, value in recomputed.items() if plan.get(k) != value}
    reference = plan.get("decision_input_id")
    if legacy:
        reference = sha256(json_text(inputs).encode()).hexdigest()
        published_payload = {**recomputed, "trigger_reason": plan["trigger_reason"],
                             "trigger_effective_at": plan["trigger_effective_at"]}
        input_hash = sha256(json_text(published_payload).encode()).hexdigest()
        identity = sha256(json_text((input_hash, plan["replaces_plan_id"])).encode()).hexdigest()
        if identity != plan["plan_id"]:
            differences["plan_id"] = {"published": plan["plan_id"], "recomputed": identity}
    return {"plan_id": plan["plan_id"], "decision_input_id": reference,
            "inputs": inputs, "matches": not differences, "differences": differences, "recomputed": recomputed}


def legacy_plan_payload(plan):
    """Project the original price/strategy decision contract used by frozen v1 reports."""
    result = plan.as_dict()
    result["decision_rules_version"] = LEGACY_DECISION_RULES_VERSION
    del result["subjective_plan"], result["comparison"]["drawdown"]
    for key in ("unpaid_outflows", "reserve_total", "scheduled_outflows", "max_drawdown_amount",
                "max_drawdown_fraction", "monthly_contribution"):
        del result["account_constraints"][key]
    return result


def replay_legacy(data_dir, db, ledger, plan):
    """Rebuild v1 inputs from immutable references and the publication's historical scope."""
    from roll.v3.plan import _historical_samples, _load_inputs

    cutoff = instant(plan["as_of"])
    book = plan["book_id"]
    account = AccountLedger(data_dir, db=db).read_snapshot(plan["account_snapshot_id"])
    market = get_snapshot(data_dir, plan["snapshot_id"], db=db)
    peers = db.execute(
        """SELECT rowid,payload FROM plan_revision WHERE book_id=? AND as_of=? AND published_at=?
           AND json_extract(payload,'$.account_snapshot_id')=? AND json_extract(payload,'$.snapshot_id')=?
           AND json_extract(payload,'$.trigger_reason')=? ORDER BY rowid""",
        (book, plan["as_of"], plan["published_at"], account.snapshot_id, market["snapshot_id"], plan["trigger_reason"]),
    ).fetchall()
    cohort = [json.loads(row["payload"]) for row in peers]
    receipts = {item["symbol"]: item for item in cohort}
    symbols = sorted(receipts.keys() | {lot.symbol for lot in account.lots}
                     | {item.symbol for item in account.receivables})
    strategy_registry = StrategyRegistry(data_dir)
    dossiers = ResearchDossiers(data_dir)
    registry, research = {}, {}
    requested = set()
    for symbol in symbols:
        receipt = receipts.get(symbol, {})
        entries = []
        for candidate in receipt.get("candidates", ()):
            version = candidate["strategy_version"]
            entry = strategy_registry.get(version, cutoff, db=db)
            if entry is None:
                raise ValueError(f"历史策略版本缺失 {version}")
            entries.append(entry)
            if (plan["simulated"] and candidate["simulation_only"] and
                    "STRATEGY_NOT_ADMITTED" not in candidate["applicability_reasons"]):
                requested.add(version)
        registry[symbol] = entries
        version = receipt.get("dossier_version")
        research[symbol] = dossiers.version(symbol, version, db=db) if version else None
    _historical_samples(db, registry)
    shared = plan["trigger_reason"] in {"用户确认", "计划生成"}
    balances = ledger._reservation_balances(book, account.effective_at, account.known_at,
                                            replacing_session=plan["session"],
                                            replacing_symbols=set(receipts) if plan["trigger_reason"] != "用户确认" else set(),
                                            before_rowid=peers[0]["rowid"])
    rules = DecisionRules(simulated=plan["simulated"], strategy_versions=tuple(sorted(requested)),
                          execution=TypeAdapter(ExecutionRules).validate_python(plan["execution_parameters"]),
                          reservations=tuple(r for _, r in balances if r.quantity or r.remaining),
                          allow_price_only="PRICE_ONLY_SIMULATION" in plan["reasons"]["P2"])
    data = _load_inputs(data_dir, market, symbols, registry, cutoff.date().isoformat(), plan["session"],
                        cutoff, rules, db, market_cutoff=min(cutoff, instant(market["as_of"])), legacy_industry=True)
    published_ids = {receipt["plan_id"] for receipt in cohort}
    exits = {item["symbol"]: item for item in exit_targets(data_dir, book, cutoff, db)
             if item["plan_id"] not in published_ids}
    for symbol, security in data.securities.items():
        receipt = receipts.get(symbol, {})
        comparison = receipt.get("comparison", {})
        target = exits.get(symbol, {})
        security.features.update(
            followups=comparison.get("evidence", {}).get("followups", ()),
            requires_tracking="关联预案并升级为方案跟踪后可确认" in comparison.get("blocking_reasons", ()),
            tracking_stopped="已停止方案跟踪" in receipt.get("reasons", {}).get("P2", ()),
            cancelled_exit_version=target["basis"].get("version") if target.get("status") == "cancelled" else None,
            remaining_exit=target["remaining_quantity"] if target.get("status") == "pending" else 0,
        )
    needs_confirm = any("AWAITING_USER_CONFIRMATION" in option.get("selection_reasons", ())
                        for receipt in receipts.values() for option in receipt["candidates"])
    batch = DecisionBatch(replace(data, as_of=plan["as_of"]), account, research, registry, rules,
                          allocate_shared=shared, require_buy_confirmation=needs_confirm)
    return _compare(plan, batch, json.loads(json_text(asdict(batch))), legacy=True)

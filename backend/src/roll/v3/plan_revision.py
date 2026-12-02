"""Compare the frozen inputs and decisions of two directly related plan revisions."""
from collections import Counter

from roll.v3.account import AccountLedger
from roll.v3.research import ResearchDossiers


_RESEARCH_FIELDS = ("fundamental_gate", "thesis_status", "strategy_whitelist", "invalidation_triggers", "valid_until")


def _side(data_dir, db, plan):
    version = plan.get("dossier_version")
    dossier = ResearchDossiers(data_dir).version(plan["symbol"], version, db=db) if version else None
    dossier = dossier or {}
    comparison = plan.get("comparison") or {}
    constraints = plan.get("account_constraints") or {}
    budget = {key: constraints.get(key) for key in (
        "cash_reserve", "max_total_exposure", "max_symbol_exposure", "max_industry_exposure",
        "funds_needed_at", "budget_expires_at", "pause_conditions", "scheduled_outflows", "monthly_contribution",
        "max_drawdown_amount", "max_drawdown_fraction")}
    if plan.get("budget_id") and "pause_conditions" not in constraints:
        frozen = AccountLedger(data_dir, db=db).read_snapshot(plan["account_snapshot_id"])
        budget["pause_conditions"] = list(frozen.risk_budget.pause_conditions)
    return {
        "budget": budget,
        **{key: plan.get(key) for key in (
            "plan_id", "dossier_version", "action", "quantity", "confirmation_status", "cash_reserved",
            "subjective_plan", "snapshot_id", "account_snapshot_id", "budget_id",
            "market_as_of", "account_known_at", "effective_at", "trigger_reason", "trigger_effective_at", "published_at",
            "reasons")},
        "risk": comparison.get("risk", {}), "drawdown": comparison.get("drawdown", {}),
        "confirmable": comparison.get("confirmable"),
        "blocking_reasons": comparison.get("blocking_reasons", []),
        "source_result_id": dossier.get("source_result_id"),
        "research": {field: dossier.get(field) for field in _RESEARCH_FIELDS},
    }


def _changes(previous, current):
    return {key: {"previous": previous.get(key), "current": current.get(key)}
            for key in dict.fromkeys((*previous, *current)) if previous.get(key) != current.get(key)}


def _trigger_changes(previous, current):
    # Match exact clauses first, including anonymous or repeated clauses.
    added = list(current)
    removed = []
    for clause in previous:
        if clause in added:
            added.remove(clause)
        else:
            removed.append(clause)

    def identity(clause):
        return clause.get("id") or clause.get("feature")

    old_ids = Counter(map(identity, removed))
    new_ids = Counter(map(identity, added))
    modified = []
    for old in removed.copy():
        key = identity(old)
        if key and old_ids[key] == new_ids[key] == 1:
            new = next(clause for clause in added if identity(clause) == key)
            modified.append({"previous": old, "current": new})
            removed.remove(old)
            added.remove(new)
    return {"added": added, "removed": removed, "modified": modified}


def _condition_changes(previous, current):
    def active(plan):
        evidence = (plan.get("comparison") or {}).get("evidence", {})
        return {item["id"]: item for item in evidence.get("followups", ())}

    old, new = active(previous), active(current)
    changes = []
    for key in dict.fromkeys((*old, *new)):
        if key in old and key in new:
            continue
        item = old.get(key) or new[key]
        changes.append({"id": key, "kind": item["kind"], "reason": item["reason"],
                        "previous": "active" if key in old else "absent",
                        "current": "active" if key in new else "resolved"})
    return changes


def revision_comparison(data_dir, db, previous, current):
    before = _side(data_dir, db, previous) if previous else None
    after = _side(data_dir, db, current)
    changes = _changes(before["research"], after["research"]) if before else {}
    if change := changes.get("strategy_whitelist"):
        old, new = change["previous"] or [], change["current"] or []
        change.update(added=[x for x in new if x not in old], removed=[x for x in old if x not in new])
        if old != new and set(old) == set(new):
            del changes["strategy_whitelist"]
    if change := changes.get("invalidation_triggers"):
        change.update(_trigger_changes(change["previous"] or [], change["current"] or []))
        if not any(change[key] for key in ("added", "removed", "modified")):
            del changes["invalidation_triggers"]
    old_terms = (before["subjective_plan"] or {}).get("terms", {}) if before else {}
    new_terms = (after["subjective_plan"] or {}).get("terms", {})
    return {"term_changes": _changes(old_terms, new_terms) if before else {},
            "risk_changes": _changes({**before["risk"], **before["drawdown"]},
                                     {**after["risk"], **after["drawdown"]}) if before else {},
            "kind": "revision" if before else "first", "previous": before, "current": after,
            "research_changes": changes, "condition_changes": _condition_changes(previous, current) if before else [],
            "budget_changes": _changes(before["budget"], after["budget"]) if before else {}}

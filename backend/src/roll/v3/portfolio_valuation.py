"""Comparable, frozen account valuations for personal drawdown budgets."""
from decimal import Decimal
import json

from roll.v3.commitments import money
from roll.v3.storage import ensure_schema


_SCHEMA = """
CREATE TABLE IF NOT EXISTS account_valuation (
    book_id TEXT NOT NULL,
    effective_at TEXT NOT NULL,
    known_at TEXT NOT NULL,
    account_snapshot_id TEXT NOT NULL,
    market_snapshot_id TEXT NOT NULL,
    nav TEXT NOT NULL,
    contributions TEXT NOT NULL,
    PRIMARY KEY (book_id, account_snapshot_id, market_snapshot_id)
);
CREATE INDEX IF NOT EXISTS account_valuation_as_of ON account_valuation(book_id, effective_at, known_at)
"""


def freeze_drawdown(db, account, market_snapshot_id, nav):
    """Shift each observed NAV onto today's contributed-capital basis before finding its peak."""
    ensure_schema(db, _SCHEMA)
    current = {flow["event_id"]: flow for flow in account.cash_flows}
    contributions = sum((Decimal(flow["delta"]) for flow in current.values()), Decimal(0))
    if nav is not None:
        db.execute("""INSERT OR IGNORE INTO account_valuation VALUES (?, ?, ?, ?, ?, ?, ?)""",
                   (account.book_id, account.effective_at, account.known_at, account.snapshot_id,
                    market_snapshot_id, str(nav), str(contributions)))
    history = db.execute(
        """SELECT * FROM account_valuation WHERE book_id=? AND effective_at<=? AND known_at<=?
           ORDER BY effective_at, known_at, rowid""",
        (account.book_id, account.effective_at, account.known_at),
    )
    opening = db.execute("SELECT effective_at,payload FROM trade_log WHERE book_id=? AND event_id='baseline'",
                         (account.book_id,)).fetchone()
    initial = json.loads(opening["payload"])
    baseline_at = peak = peak_ref = None
    if not initial["lots"] and not initial.get("receivables"):
        baseline_at = opening["effective_at"]
        peak = Decimal(initial["cash"]) + contributions
        peak_ref = {"effective_at": baseline_at, "event_id": "baseline", "nav": initial["cash"]}
    for point in history:
        adjusted = Decimal(point["nav"]) + contributions - Decimal(point["contributions"])
        if baseline_at is None:
            baseline_at = point["effective_at"]
        if peak is None or adjusted > peak:
            peak = adjusted
            peak_ref = {field: point[field] for field in ("effective_at", "account_snapshot_id", "market_snapshot_id", "nav")}
    peak_flows = {}
    if peak_ref and "account_snapshot_id" in peak_ref:
        row = db.execute("SELECT payload FROM account_snapshot WHERE snapshot_id=?", (peak_ref["account_snapshot_id"],)).fetchone()
        peak_flows = {flow["event_id"]: flow for flow in json.loads(row[0]).get("cash_flows", ())}
    adjustments = []
    for key in sorted(current.keys() | peak_flows.keys()) if peak_ref else ():
        before = Decimal(peak_flows[key]["delta"]) if key in peak_flows else Decimal(0)
        after = Decimal(current[key]["delta"]) if key in current else Decimal(0)
        if after != before:
            flow = current.get(key) or peak_flows[key]
            adjustments.append({"event_id": key, "effective_at": flow["effective_at"], "delta": money(after - before)})
    return {"baseline_at": baseline_at, "peak_reference": peak_ref, "adjustments": adjustments,
            "peak": money(peak) if peak is not None else None,
            "used": money(max(Decimal(0), peak - nav)) if nav is not None and peak is not None else None}

"""Account-scoped research follow-ups and carried risk exits."""
import json
from uuid import uuid4

from roll.v3.account import AccountLedger
from roll.v3.storage import database, ensure_schema, json_text
from roll.v3.market import utc_timestamp

_SCHEMA = """
CREATE TABLE IF NOT EXISTS risk_exit_import (book_id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS decision_condition (
    id TEXT PRIMARY KEY, book_id TEXT NOT NULL, symbol TEXT NOT NULL,
    kind TEXT NOT NULL, reason TEXT NOT NULL, opened_at TEXT NOT NULL,
    resolved_at TEXT, evidence_version TEXT, initial_version TEXT
);
CREATE TABLE IF NOT EXISTS risk_exit_target (
    plan_id TEXT PRIMARY KEY, book_id TEXT NOT NULL, symbol TEXT NOT NULL,
    quantity INTEGER NOT NULL, basis TEXT NOT NULL, opened_at TEXT NOT NULL,
    initial_seq INTEGER NOT NULL, cancelled_at TEXT
)
"""


def conditions(data_dir, book_id, symbol, at=None, db=None):
    clock = utc_timestamp(at)
    with database(data_dir, db=db) as conn:
        ensure_schema(conn, _SCHEMA)
        return [dict(row) for row in conn.execute(
            """SELECT id,book_id,symbol,kind,reason,opened_at,initial_version FROM decision_condition
               WHERE book_id=? AND symbol=? AND opened_at<=?
               AND (resolved_at IS NULL OR resolved_at>?) ORDER BY opened_at,id""",
            (book_id, symbol.upper(), clock, clock))]


def open_condition(data_dir, book_id, symbol, kind, reason, at=None, db=None, key=None):
    if kind not in {"question", "entry_condition", "user_pause"} or not reason.strip():
        raise ValueError("请指定跟进原因与权限")
    with database(data_dir, write=True, db=db) as db:
        ensure_schema(db, _SCHEMA)
        key = key or uuid4().hex
        from roll.v3.research import ResearchDossiers
        clock = utc_timestamp(at)
        dossier = ResearchDossiers(data_dir).effective_version(symbol, clock, db=db) if kind == "entry_condition" else None
        db.execute("INSERT INTO decision_condition VALUES (?,?,?,?,?,?,NULL,NULL,?) ON CONFLICT(id) DO NOTHING",
                   (key, book_id, symbol.upper(), kind, reason, clock, dossier["version"] if dossier else None))
        return key


def resolve_condition(data_dir, book_id, symbol, key, at=None, evidence_version=None):
    from roll.v3.research import ResearchDossiers
    clock = utc_timestamp(at)
    with database(data_dir, write=True) as db:
        item = next((i for i in conditions(data_dir, book_id, symbol, clock, db) if i["id"] == key), None)
        if item is None:
            raise ValueError("未找到待核实事项")
        if item["kind"] == "entry_condition":
            dossier = ResearchDossiers(data_dir).effective_version(symbol.upper(), clock, db=db)
            if not (dossier and dossier["version"] == evidence_version and evidence_version != item["initial_version"]
                    and dossier["fundamental_gate"] == "pass"
                    and not any(g.get("blocking") for g in dossier.get("gaps", ())) and dossier["evidence_refs"]
                    and dossier["thesis_status"] == "intact" and dossier["published_at"] >= item["opened_at"]
                    and (not dossier.get("valid_until") or dossier["valid_until"] > clock)):
                raise ValueError("须以新发布且通过门禁的研究档案重核该条件")
        db.execute("UPDATE decision_condition SET resolved_at=?,evidence_version=? WHERE id=?",
                   (clock, evidence_version, key))


def _import_published_exits(data_dir, db, book_id):
    """Adopt pre-workbench exits in publication order without changing a historical plan."""
    if db.execute("SELECT 1 FROM risk_exit_import WHERE book_id=?", (book_id,)).fetchone():
        return
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='plan_revision'").fetchone():
        return
    db.execute("INSERT OR IGNORE INTO risk_exit_import VALUES (?)", (book_id,))
    rows = db.execute("""SELECT payload FROM plan_revision WHERE book_id=?
        AND json_type(payload,'$.comparison') IS NULL
        AND json_extract(payload,'$.reasons.P4[0]') IN ('RISK_EXIT','PARTIAL_RISK_EXIT','RISK_EXIT_BLOCKED_P0')
        ORDER BY published_at, revision""", (book_id,)).fetchall()
    for row in rows:
        carry_exit(db, data_dir, json.loads(row[0]))


def exit_targets(data_dir, book_id, at=None, db=None):
    clock = utc_timestamp(at)
    with database(data_dir, db=db) as conn:
        ensure_schema(conn, _SCHEMA)
        _import_published_exits(data_dir, conn, book_id)
        rows = conn.execute("SELECT * FROM risk_exit_target WHERE book_id=? AND opened_at<=? ORDER BY opened_at",
                            (book_id, clock)).fetchall()
        fills = AccountLedger(data_dir, db=conn).effective_fills(book_id, as_of=clock) if rows else []
        result = []
        for row in rows:
            cancelled = row["cancelled_at"] and row["cancelled_at"] <= clock
            sold = sum(f["payload"]["quantity"] for f in fills if f["payload"]["symbol"] == row["symbol"]
                       and f["payload"]["side"] == "SELL" and (not cancelled or f["effective_at"] <= row["cancelled_at"])
                       and (f["effective_at"] > row["opened_at"]
                       or f["effective_at"] == row["opened_at"] and f["seq"] > row["initial_seq"]))
            remaining = max(0, row["quantity"] - sold)
            result.append({**dict(row), "basis": json.loads(row["basis"]), "remaining_quantity": remaining,
                           "cancelled_at": row["cancelled_at"] if cancelled else None,
                           "status": "cancelled" if cancelled else "pending" if remaining else "completed"})
        return result


def carry_exit(db, data_dir, plan):
    if not any(r in {"RISK_EXIT", "PARTIAL_RISK_EXIT", "RISK_EXIT_BLOCKED_P0"} for r in plan["reasons"]["P4"]):
        return
    targets = exit_targets(data_dir, plan["book_id"], plan["published_at"], db)
    reduction = plan.get("comparison", {}).get("reduction")
    quantity = plan["current_quantity"] - plan.get("target_quantity", 0)
    for existing in targets:
        if existing["symbol"] != plan["symbol"] or existing["status"] != "pending":
            continue
        if reduction or not existing["basis"].get("manual_reduction"):
            return
        # A newly authorised full exit supersedes a pending partial reduction.
        db.execute("UPDATE risk_exit_target SET cancelled_at=? WHERE plan_id=?",
                   (plan["published_at"], existing["plan_id"]))
    basis = _exit_basis(plan)
    if reduction:
        basis = {**basis, "manual_reduction": True}
    _insert_exit(db, plan["book_id"], plan["symbol"], plan["plan_id"], quantity, basis, plan["published_at"])


def _exit_basis(plan):
    research = plan["research"]
    subjective = plan.get("subjective_plan")
    if not subjective:
        return research
    option = next((c for c in plan["candidates"] if c.get("subjective_version") == subjective["version"]), {})
    basis = {"research": research, "subjective_version": subjective["version"], "subjective_plan": subjective,
             "triggers": option.get("risk_exits", [])}
    if research.get("thesis_status") == "broken" or any(
        t["status"] and t["effect"] in {"risk_exit", "exit"} for t in research.get("triggers", ())
    ):
        basis["version"] = research["version"]
    return basis


def _insert_exit(db, book_id, symbol, plan_id, quantity, basis, clock):
    watermark = db.execute("SELECT COALESCE(MAX(seq),0) FROM trade_log WHERE book_id=? AND known_at<=?", (book_id, clock)).fetchone()[0]
    db.execute("INSERT INTO risk_exit_target VALUES (?,?,?,?,?,?,?,NULL)",
               (plan_id, book_id, symbol, quantity, json_text(basis), clock, watermark))


def cancel_exit(data_dir, book_id, plan_id, at=None):
    clock = utc_timestamp(at)
    with database(data_dir, write=True) as db:
        if not any(t["plan_id"] == plan_id and t["status"] == "pending"
                   for t in exit_targets(data_dir, book_id, clock, db)):
            raise ValueError("找不到待执行风险退出")
        db.execute("UPDATE risk_exit_target SET cancelled_at=? WHERE plan_id=?", (clock, plan_id))


def request_exit(data_dir, book_id, plan_id):
    """Route an invalidated plan's remaining holding to an explicit account exit."""
    from roll.v3.plan import PlanLedger

    clock = utc_timestamp(None)
    with database(data_dir, write=True) as db:
        ledger = PlanLedger(data_dir, db=db)
        plan = ledger.read(plan_id)
        if not plan or plan["book_id"] != book_id or not plan.get("comparison", {}).get("holding_exits"):
            raise ValueError("请选择已失效且仍持仓的预案")
        latest = [p for p in ledger.active(book_id) if p["symbol"] == plan["symbol"] and p["published_at"] <= clock]
        if not latest or latest[-1]["plan_id"] != plan_id:
            raise ValueError("请从当前修订版本处置该持仓")
        existing = exit_targets(data_dir, book_id, clock, db)
        pending = next((t for t in existing if t["symbol"] == plan["symbol"] and t["status"] == "pending"), None)
        if pending:
            return pending
        if any(t["plan_id"] == plan_id for t in existing):
            raise ValueError("该版退出目标已结案，请重核当前持仓")
        account = AccountLedger(data_dir, db=db).snapshot(book_id, as_of=clock)
        quantity = sum(lot.quantity for lot in account.lots if lot.symbol == plan["symbol"])
        if not quantity:
            raise ValueError("当前已无该标的持仓")
        _insert_exit(db, book_id, plan["symbol"], plan_id, quantity, {**_exit_basis(plan),
                     "reason": "用户将失效预案持仓转入风险退出"}, clock)
        return next(t for t in exit_targets(data_dir, book_id, clock, db) if t["plan_id"] == plan_id)

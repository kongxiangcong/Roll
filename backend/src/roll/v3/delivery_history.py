"""Read frozen delivery records from the unified store in their original sequence space."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

from roll.v3.account import AccountLedger
from roll.v3.market import _SCHEMA, read_snapshot
from roll.v3.research_result_store import read_result


@contextmanager
def history_reader(data_dir, kind):
    """Materialize only the requested ledger in memory. The on-disk store is read-only."""
    uri = (Path(data_dir) / "roll-v3.sqlite3").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(":memory:", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("ATTACH ? AS store", (uri,))
        if not db.execute("SELECT 1 FROM store.sqlite_master WHERE name='delivery_version_map'").fetchone():
            raise ValueError("此工作库没有已迁移的交付历史")
        if kind == "market":
            db.executescript(_SCHEMA)
            for name in ("data_snapshot", "research_snapshot_calendar", "research_snapshot_clock", "observation"):
                db.execute(f"INSERT INTO main.{name} SELECT * FROM store.delivery_{name}")
        elif kind in ("account", "log"):
            AccountLedger(data_dir, db=db)
            for name in ("account_snapshot", "trade_log", "risk_budget"):
                db.execute(f"INSERT INTO main.{name} SELECT * FROM store.delivery_{name}")
        elif kind == "research":
            for name in ("research_result", "research_followup_result"):
                db.execute(f"CREATE TEMP VIEW {name} AS SELECT * FROM store.delivery_{name}")
        yield db


def history_record(data_dir, db, kind, record_id=None):
    if kind == "market":
        return read_snapshot(data_dir, record_id, series=None, db=db)
    if kind == "research":
        return read_result(db, record_id)
    ledger = AccountLedger(data_dir, db=db)
    if kind == "account":
        return ledger.read_snapshot(record_id).as_dict()
    return ledger.trade_log(record_id or "real", as_of=datetime.now(timezone.utc))


def _run(args, data_dir):
    with history_reader(data_dir, args.kind) as db:
        if args.kind == "list":
            return {kind: [r[0] for r in db.execute(f"SELECT {key} FROM store.delivery_{table} ORDER BY 1")]
                    for kind, table, key in (("market", "data_snapshot", "snapshot_id"),
                                             ("research", "research_result", "result_id"),
                                             ("account", "account_snapshot", "snapshot_id"))}
        return history_record(data_dir, db, args.kind, getattr(args, "id", None))


def register(commands):
    history = commands.add_parser("history", help="读取已迁入工作库的交付历史")
    operations = history.add_subparsers(dest="kind", required=True)
    operations.add_parser("list")
    for kind in ("market", "research", "account"):
        operations.add_parser(kind).add_argument("id")
    operations.add_parser("log").add_argument("id", nargs="?", help="账户簿，默认 real")
    history.set_defaults(handler=_run)

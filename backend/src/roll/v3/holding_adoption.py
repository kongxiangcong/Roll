"""Book-specific opt-in to local reviews. Adoption never changes a plan or dossier."""
import asyncio
from contextlib import asynccontextmanager
from functools import partial
import json
import logging
from threading import Event, Thread

from roll.v3 import holding_schedule
from roll.v3.holding_review import _last
from roll.v3.storage import database, instant, timestamp
from roll.v3.watchlist import _initialize, normalize_symbol, require_watched_symbol


_LOG = logging.getLogger(__name__)
_SCHEMA = """CREATE TABLE IF NOT EXISTS holding_adoption (
    book_id TEXT NOT NULL, symbol TEXT NOT NULL, added_at TEXT NOT NULL,
    result_id TEXT NOT NULL, active INTEGER NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY(book_id, symbol))"""
_MEMBERS = """FROM holding_adoption a JOIN watchlist_item w
              ON w.symbol=a.symbol AND w.added_at=a.added_at"""


class AdoptionConflict(ValueError):
    pass


def _exists(db, name):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def adoptable(result, now):
    """The POST additionally rechecks watch membership and the current head in its transaction."""
    public = result.get("public_input") or {}
    model = public.get("executor_model_id")
    return bool(result.get("status") == "delivered" and result.get("target_type") == "stock"
                and result.get("thread_kind") == "canonical" and result.get("purpose") == "LIVE_RUN"
                and result.get("attempt_id") and public.get("inquiry") and model and not model.startswith("offline")
                and (result.get("payload") or {}).get("assessment") and result.get("delivered_at")
                and public.get("as_of") and instant(result["delivered_at"]) <= now and instant(public["as_of"]) <= now)


def _current(db, symbol, now):
    """Use the same canonical stock head as the question page, including rechecks."""
    row = db.execute("""SELECT r.record FROM research_current c JOIN research_result r
        ON r.result_id=c.result_id AND r.target_type=c.target_type
        AND r.target_id=c.target_id AND r.purpose=c.purpose
        WHERE c.target_type='stock' AND c.target_id=? AND c.scenario_id='stock_initial'
        AND c.purpose='LIVE_RUN' AND r.thread_kind='canonical' AND r.attempt_id IS NOT NULL""",
        (symbol,)).fetchone()
    if not row:
        return None
    result = json.loads(row[0])
    return result if adoptable(result, now) else None


def _state(db, symbol, book_id):
    row = db.execute("SELECT a.* " + _MEMBERS + " WHERE a.symbol=? AND a.book_id=?",
                     (symbol, book_id)).fetchone()
    return {**dict(row), "active": bool(row["active"])} if row else None


def read_adoption(service, symbol, book_id="real"):
    with database(service.data_dir) as db:
        if _exists(db, "holding_adoption"):
            return _state(db, normalize_symbol(symbol), book_id)
    return None


def set_adoption(service, symbol, *, book_id, result_id, active):
    symbol = normalize_symbol(symbol)
    if not book_id.strip() or book_id != book_id.strip() or not result_id.strip() or type(active) is not bool:
        raise ValueError("请指定有效账本、研究结果和跟踪状态")
    with service.database(write=True) as db:
        require_watched_symbol(db, symbol)
        db.execute(_SCHEMA)
        previous = _state(db, symbol, book_id)
        now = instant(service.clock())
        if active:
            head = _current(db, symbol, now)
            if not head or head["result_id"] != result_id:
                raise AdoptionConflict("只能采纳当前正式交付的持仓研究，请刷新后核对最新判断")
        elif not previous or previous["result_id"] != result_id:
            raise AdoptionConflict("跟踪依据已变化，请刷新后核对本账本采纳的研究")
        if previous and previous["active"] == active and previous["result_id"] == result_id:
            return previous
        db.execute("""INSERT OR REPLACE INTO holding_adoption
            SELECT ?,symbol,added_at,?,?,? FROM watchlist_item WHERE symbol=?""",
            (book_id, result_id, int(active), timestamp(now), symbol))
        return _state(db, symbol, book_id)


def _notice(report):
    research = report.get("research") or {}
    execution = report.get("execution") or {}
    observation = report.get("observation") or {}
    if (research.get("thesis_status") == "broken" or research.get("gate") == "fail"
            or report.get("recommendation") == "暂停" or observation.get("rule") == "R0"):
        return "风险条件触发，请复核持有前提"
    if execution.get("pending_orders") or execution.get("status") in ("partial", "excess") or execution.get("unlinked"):
        return "委托或成交有差异，请核对回报"
    if (report.get("disclosure") or {}).get("items"):
        return "发现公告，请核对原文和更正"
    if observation.get("technical_rule") in ("R1", "R2", "R3", "R4", "R5", "R6"):
        return "量价观察条件触发，请复核判断"
    latest = (report.get("evaluation") or {}).get("latest") or {}
    if (latest.get("result_id") == research.get("result_id") and latest.get("status") == "mature"
            and "incorrect" in (latest.get("cash_verdict"), latest.get("index_verdict"))):
        return "短期判断与基准表现有偏差，请复核原因"
    return ""


def _latest_notice(db, state, now):
    scope = state["book_id"], state["symbol"]
    reports = [_last(db, scope, period) for period in ("daily", "weekly")]
    for report in sorted((x for x in reports if x), key=lambda r: r["as_of"], reverse=True):
        if ((report.get("research") or {}).get("result_id") != state["result_id"]
                or not instant(state["updated_at"]) <= instant(report["as_of"]) <= now):
            continue
        notice = _notice(report)
        if notice:
            return f"{report['trade_date']} {notice}"
        if report["period"] == "daily":
            break  # An older weekly snapshot must not reinstate a resolved daily alert.
    return ""


def journey(service, book_id="real"):
    items = []
    now = instant(service.clock())
    with service.database() as db:
        _initialize(db)
        has_adoptions = _exists(db, "holding_adoption")
        has_reviews = _exists(db, "holding_review")
        for row in db.execute("SELECT symbol FROM watchlist_item ORDER BY sort_order,added_at,symbol"):
            symbol = row["symbol"]
            result = _current(db, symbol, now)
            if not result:
                continue
            state = (_state(db, symbol, book_id) if has_adoptions else None) or {}
            active = state.get("active", False)
            payload = result["payload"]
            capital = payload.get("capital_argument") or {}
            assessment = payload["assessment"]
            notice = ""
            if active and state["result_id"] != result["result_id"]:
                notice = "研究判断已更新，自动复盘暂停，请审阅后重新采纳"
            elif active and has_reviews:
                notice = _latest_notice(db, state, now)
            items.append(dict(symbol=symbol, result_id=result["result_id"], headline=payload["headline"],
                              preferred=capital.get("preferred", "unresolved"), stance=assessment.get("stance", "wait"),
                              active=active, adopted_id=state.get("result_id"),
                              signal=capital.get("required_signal") or assessment.get("thesis_breaker") or "",
                              next_check=assessment.get("next_check") or "", notice=notice))
    return {"items": items}


def _require_adoption(expected, db, scope, report=None):
    # Compare the activation, not only the symbol. A stop and restart can
    # receive the same timestamp, so include the row replaced by set_adoption.
    same = db.execute("SELECT 1 " + _MEMBERS + """
        JOIN research_current c ON c.result_id=a.result_id AND c.target_id=a.symbol
        WHERE c.target_type='stock' AND c.purpose='LIVE_RUN' AND c.scenario_id='stock_initial'
        AND a.book_id=? AND a.symbol=? AND a.active=1 AND a.rowid=?
        AND a.added_at=? AND a.result_id=? AND a.updated_at=?""",
        (*scope, expected["revision"], expected["added_at"], expected["result_id"], expected["updated_at"])).fetchone()
    if (not same or scope != (expected["book_id"], expected["symbol"])
            or (report is not None and (report.get("research") or {}).get("result_id") != expected["result_id"])):
        raise holding_schedule.ReviewObsolete


def run_adopted(service, stop=None):
    """Do not hold a DB transaction across any refresh. Recheck after a slow preceding symbol."""
    with database(service.data_dir) as db:
        if not _exists(db, "holding_adoption"):
            return []
        targets = db.execute("SELECT a.*,a.rowid AS revision " + _MEMBERS +
                             " WHERE a.active=1 ORDER BY w.sort_order,a.book_id").fetchall()
    checks = []
    for row in targets:
        if stop and stop.is_set():
            break
        book, symbol = row["book_id"], row["symbol"]
        try:
            if instant(row["updated_at"]) > instant(service.clock()):
                continue
            guard = partial(_require_adoption, row)
            with database(service.data_dir) as db:
                guard(db, (book, symbol))
            check = holding_schedule.run_due(service, symbol, book_id=book, guard=guard)
            if check["status"] in ("failed", "calendar_unavailable"):
                _LOG.warning("自动复盘未完成 %s %s", symbol, check["status"])
            checks.append(check)
        except holding_schedule.ReviewObsolete:
            continue
        except Exception:
            _LOG.exception("自动复盘失败 %s", symbol)
            checks.append(dict(symbol=symbol, book_id=book, status="failed"))
    return checks


def tracking_lifespan(service, wake):
    @asynccontextmanager
    async def lifespan(_app):
        stop = Event()

        def poll():
            while not stop.is_set():
                wake.clear()
                try:
                    run_adopted(service, stop)
                except Exception:
                    _LOG.exception("读取已采纳的跟踪清单失败")
                if not stop.is_set():
                    wake.wait(60)

        worker = Thread(target=poll, name="roll-holding-reviews", daemon=True)
        worker.start()
        try:
            yield
        finally:
            stop.set()
            wake.set()
            await asyncio.to_thread(worker.join)
    return lifespan

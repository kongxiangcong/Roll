"""Opt-in local clock for holding reviews. Never registers a plan or an order."""
from datetime import datetime, time, timedelta
import json
import time as timer

from roll.market.calendar import latest_session
from roll.v3.storage import database, instant, timestamp
from roll.v3.watchlist import normalize_symbol


_DDL = """CREATE TABLE IF NOT EXISTS holding_schedule_run (
    book_id TEXT NOT NULL, symbol TEXT NOT NULL, day TEXT NOT NULL, period TEXT NOT NULL,
    slot INTEGER NOT NULL, started_at TEXT NOT NULL, status TEXT NOT NULL, review_id TEXT,
    PRIMARY KEY(book_id,symbol,day,period,slot))"""


class ReviewObsolete(Exception):
    """The subscribed judgment is no longer eligible. No review should be committed."""


def _schedule_time(value):
    try:
        result = datetime.strptime(value, "%H:%M").time()
    except ValueError as exc:
        raise ValueError("调度时间须为 HH:MM") from exc
    if result < time(15):
        raise ValueError("日周复盘仅支持收盘后运行")
    return result.hour * 60 + result.minute


def _claim(directory, key, now, period, slot, guard=None):
    with database(directory, write=True) as db:
        if guard:
            guard(db, key[:2])
        db.execute(_DDL)
        if "review_id" not in {r["name"] for r in db.execute("PRAGMA table_info(holding_schedule_run)")}:
            db.execute("ALTER TABLE holding_schedule_run ADD COLUMN review_id TEXT")
        states = {row["period"]: row for row in db.execute(
            "SELECT * FROM holding_schedule_run WHERE book_id=? AND symbol=? AND day=? ORDER BY slot", key)}
        prior = states.get(period)
        if prior:
            if prior["status"] == "running":
                if instant(prior["started_at"]) + timedelta(minutes=10) > now:
                    return False
            elif prior["slot"] >= slot or (period == "daily" and prior["status"] == "done"):
                return False
        if period == "weekly" and states.get("daily") and states["daily"]["status"] == "running":
            return False
        if period == "weekly" and prior and prior["status"] == "done":
            daily = states.get("daily")
            if not daily or daily["status"] != "done" or daily["started_at"] <= prior["started_at"]:
                return False
        db.execute("INSERT OR REPLACE INTO holding_schedule_run VALUES (?,?,?,?,?,?,?,?)",
                   (*key, period, slot, timestamp(now), "running", None))
        return True


def run_due(service, symbol, *, book_id="real", rules=None, daily_at="15:30", weekly_at="16:00", guard=None):
    from roll.v3.holding_review import review

    symbol = normalize_symbol(symbol)
    daily, weekly = _schedule_time(daily_at), _schedule_time(weekly_at)
    now = instant(service.clock())
    minute = now.hour * 60 + now.minute
    day = now.date()
    key = (book_id, symbol, day.isoformat())
    result = dict(symbol=symbol, book_id=book_id, checked_at=timestamp(now), status="idle", runs=[])
    if day.weekday() >= 5 or minute < min(daily, weekly):
        return result
    with database(service.data_dir) as db:
        last, unknown = latest_session(db, day)
    if unknown:
        return {**result, "status": "calendar_unavailable"}
    # A late start runs today's latest due check once, never three historical
    # attempts. Re-read Friday's summary only if its input subsequently settled.
    due = []
    if last == day and minute >= daily:
        due.append(("daily", int(minute >= daily + 15) + int(minute >= daily + 45)))
    if day.weekday() == 4 and minute >= weekly:
        due.append(("weekly", int(minute >= max(weekly + 15, daily + 45))))
    for period, slot in due:
        claimed = False
        try:
            claimed = _claim(service.data_dir, key, now, period, slot, guard)
            if not claimed:
                continue
            report = review(service, symbol, book_id=book_id, period=period, refresh=True,
                            rules=rules if period == "daily" else None, guard=guard)
            state = "waiting" if period == "daily" and report["status"] == "pending" else "done"
        except ReviewObsolete:
            if claimed:
                # Do not consume a retry or prevent a freshly adopted judgment
                # from claiming the same time slot on the next poll.
                with database(service.data_dir, write=True) as db:
                    db.execute("""DELETE FROM holding_schedule_run WHERE book_id=? AND symbol=? AND day=?
                        AND period=? AND slot=? AND started_at=? AND status='running'""",
                        (*key, period, slot, timestamp(now)))
            return {**result, "status": "cancelled"}
        except (ValueError, OSError) as error:
            if not claimed:
                raise
            report, state = {"error": str(error)}, "failed"
        with database(service.data_dir, write=True) as db:
            identity = report.get("review_id")
            repeated = identity and db.execute("""SELECT 1 FROM holding_schedule_run
                WHERE book_id=? AND symbol=? AND day=? AND period=? AND review_id=?""",
                (*key, period, identity)).fetchone()
            db.execute("""UPDATE holding_schedule_run SET status=?,review_id=?
                          WHERE book_id=? AND symbol=? AND day=? AND period=? AND slot=? AND started_at=?""",
                       (state, identity, *key, period, slot, timestamp(now)))
        result["runs"].append(dict(period=period, slot=slot, status=state, notify=not repeated, report=report))
    if result["runs"]:
        result["status"] = "failed" if any(r["status"] == "failed" for r in result["runs"]) else "checked"
    return result


def watch(service, symbol, **options):
    """Run only for the lifetime of this explicitly launched local process."""
    try:
        while True:
            result = run_due(service, symbol, **options)
            result["runs"] = [run for run in result["runs"] if run["notify"]]
            if result["status"] == "calendar_unavailable":
                return result
            if result["runs"]:
                print(json.dumps(result, ensure_ascii=False, default=str), flush=True)
            timer.sleep(60)
    except KeyboardInterrupt:
        return {"status": "stopped", "symbol": symbol}

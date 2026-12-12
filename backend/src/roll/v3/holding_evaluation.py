"""Forward checks on research direction alone. No strategy, trades or account inputs."""
from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
import json

from roll.market.calendar import LAST_NOTICE_DAY, is_session
from roll.market.rules import next_trading_day
from roll.v3.market import LIVE_RUN, _SCHEMA as MARKET_SCHEMA, _current_versions, utc_timestamp
from roll.v3.storage import database, ensure_schema, instant, json_text, session_time
from roll.v3.watchlist import normalize_symbol


_SCHEMA = """
CREATE TABLE IF NOT EXISTS holding_assessment (
    result_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, delivered_at TEXT NOT NULL,
    stance TEXT NOT NULL, watermark INTEGER NOT NULL, snapshot_id TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS holding_assessment_dates ON holding_assessment(symbol, delivered_at);
CREATE TABLE IF NOT EXISTS holding_assessment_first_check (
    result_id TEXT PRIMARY KEY, checked_at TEXT NOT NULL, payload TEXT NOT NULL
)
"""
_STANCES = {"add": "增持", "hold": "持有", "reduce": "减持", "wait": "等待"}
_VERDICTS = {"correct": "方向正确", "incorrect": "方向相反", "tie": "持平"}
_INDEX = "000300.SH"


def register_assessment(db, result):
    """Only called inside the delivery transaction. Never infer past calls from prose."""
    public = result.get("public_input") or {}
    stance = ((result.get("payload") or {}).get("assessment") or {}).get("stance")
    if (not public.get("inquiry") or result.get("target_type") != "stock"
            or result.get("thread_kind") != "canonical" or result.get("purpose") != LIVE_RUN
            or result.get("status") != "delivered" or stance not in _STANCES
            or not public.get("executor_model_id") or public["executor_model_id"].startswith("offline")):
        return
    ensure_schema(db, MARKET_SCHEMA)
    ensure_schema(db, _SCHEMA)
    db.execute("""INSERT OR IGNORE INTO holding_assessment
        SELECT ?,?,?,?,COALESCE(MAX(seq),0),? FROM observation""",
        (result["result_id"], result["target_id"], utc_timestamp(result["delivered_at"]),
         stance, result["snapshot_id"]))


def _visible_calendar(db, now):
    """A later withdrawal must not change the calendar for an earlier read."""
    grouped = defaultdict(list)
    for row in db.execute("""SELECT * FROM observation WHERE series='calendar' AND symbol='CN'
                             AND trade_date>?""", (str(LAST_NOTICE_DAY),)):
        grouped[row["trade_date"]].append(row)
    days = set()
    for day, dates in grouped.items():
        current = _current_versions(dates, {"use_mode": LIVE_RUN}, utc_timestamp(now))
        if any(row["source_ref"] and row["available_evidence"] and row["quality"] == "usable"
               and not row["withdrawn"] for _, row in current.values()):
            days.add(day)
    return days


def _window(delivered, extension):
    day = delivered.date()
    if delivered >= session_time(day, 9, 30) or not is_session(day, extension):
        day = next_trading_day(day, extension)
    days = [str(day)]
    for _ in range(19):
        try:
            day = next_trading_day(day, extension)
        except ValueError:
            break
        days.append(str(day))
    return days


def _positive(x):
    try:
        n = Decimal(str(x))
    except (ValueError, InvalidOperation):
        return None
    return n if n.is_finite() and Decimal("1e-18") < n < Decimal("1e18") else None


def _returns(db, symbol, days, as_of, watermark):
    """Use complete common sessions and actual acquisition times. Refuse a broken price basis."""
    grouped = defaultdict(list)
    for row in db.execute("""SELECT * FROM observation WHERE symbol=? AND item_id=''
        AND series IN ('daily_bar','adjustment_factor') AND trade_date BETWEEN ? AND ? AND seq>?""",
        (symbol, days[0], days[-1], watermark)):
        grouped[row["series"], row["trade_date"]].append(row)
    ids, opening, closing = [], None, None
    for day in days:
        def visible(series):
            rows = grouped[series, day]
            current = _current_versions(rows, {"use_mode": LIVE_RUN}, as_of)
            return [v for _, v in current.values() if not v["withdrawn"]]
        if day != days[0] and visible("adjustment_factor"):
            return None, ids, f"{day} 除权口径待核"
        bars = visible("daily_bar")
        if not bars:
            return None, ids, f"{day} 缺本地日线"
        closes, opens = set(), set()
        for row in bars:
            p = json.loads(row["payload"])
            unit = json.loads(row["unit"])
            expected = "index_point" if symbol == _INDEX else "CNY/share"
            if not isinstance(unit, dict) or unit.get("price", expected) != expected:
                return None, ids, f"{day} 价格单位待核"
            if (row["quality"] != "usable" or p.get("trading_status") != "trading"
                    or p.get("final", True) is not True or p.get("adjusted")
                    or instant(row["received_at"]) < session_time(day, 15)):
                return None, ids, f"{day} 交易状态或最终行情待核"
            prior, pre = _positive(p.get("prior_close")), _positive(p.get("pre_close"))
            if day != days[0] and (p.get("basis_changed") or (pre and pre != closing)
                                   or (prior and prior != closing)):
                return None, ids, f"{day} 价格口径变化"
            closes.add(_positive(p.get("close")))
            if day == days[0]:
                opens.add(_positive(p.get("open")))
            ids.append(row["seq"])
        if len(closes) != 1 or None in closes or len(opens) > 1 or None in opens:
            return None, ids, f"{day} 价格缺失或冲突"
        if opens:
            opening = opens.pop()
        closing = closes.pop()
    return closing / opening - 1, sorted(ids), None


def _verdict(value, stance):
    if value == 0:
        return "tie"
    return "correct" if (value > 0) == (stance != "reduce") else "incorrect"


def _check(db, entry, now, extension):
    stance = entry["stance"]
    label = _STANCES[stance]
    row = dict(entry, start=None, due=None, status="pending", cash_verdict=None, index_verdict=None)
    row.pop("watermark")
    try:
        days = _window(instant(entry["delivered_at"]), extension)
    except ValueError:
        days = []
    row.update(start=days[0] if days else None, due=days[-1] if len(days) == 20 else None)
    if stance == "wait":
        return dict(row, status="neutral", detail="等待未表达方向，不计入对错")
    if len(days) != 20:
        return dict(row, detail=f"{label}判断等待已核实的后续交易日历")
    if now < session_time(days[-1], 15):
        return dict(row, detail=f"{label}判断将在 {days[-1]} 收盘后核验")
    stock, stock_ids, reason = _returns(db, entry["symbol"], days, utc_timestamp(now), entry["watermark"])
    row.update(status="unverified", stock_observations=stock_ids)
    if reason:
        return dict(row, detail=f"{label}判断已到期，{reason}")
    cash = _verdict(stock, stance)
    row.update(stock_return=float(stock), cash_verdict=cash)
    detail = f"{label}判断，标的 {stock:+.2%}，对零息现金{_VERDICTS[cash]}"
    index, index_ids, reason = _returns(db, _INDEX, days, utc_timestamp(now), entry["watermark"])
    row.update(index_observations=index_ids)
    if reason:
        return dict(row, detail=f"{detail}。沪深300 {reason}")
    excess = stock - index
    verdict = _verdict(excess, stance)
    row.update(status="mature", index_return=float(index), excess_return=float(excess), index_verdict=verdict,
               detail=f"{detail}，比沪深300 {excess * 100:+.2f} 个百分点，{_VERDICTS[verdict]}")
    return row


def _capital_outcome(db, entry, start, now, extension):
    """Compare equal notional amounts at one year, separately from the 20-day view."""
    if not start:
        return None
    first = date.fromisoformat(start)
    try:
        end = first.replace(year=first.year+1)
    except ValueError:
        end = date(first.year+1, 2, 28)
    result = dict(result_id=entry["result_id"], start=start, anniversary=str(end),
                  status="pending", preference=entry["preference"])
    if now < session_time(end,15):
        return dict(result, detail=f"资金取舍到 {end} 再核验，暂不评价。")
    if end > LAST_NOTICE_DAY and not any(d >= str(end) for d in extension):
        return dict(result, status="unverified", detail="年度交易日历不完整，暂不比较")
    days = [start]
    day = first
    while day < end:
        try:
            day = next_trading_day(day, extension)
        except ValueError:
            if end <= LAST_NOTICE_DAY:
                break
            return dict(result, status="unverified", detail="年度交易日历尚待核对")
        if day <= end:
            days.append(str(day))
    stock, stock_ids, why = _returns(db, entry["symbol"], days, utc_timestamp(now), entry["watermark"])
    benchmark, index_ids, missing = _returns(db, _INDEX, days, utc_timestamp(now), entry["watermark"])
    if why or missing:
        return dict(result, status="unverified", detail="年度资金比较待核实。"+(why or "沪深300 "+missing))
    hurdle = entry["hurdle"]
    result.update(status="mature", end=days[-1], stock_observations=stock_ids, index_observations=index_ids,
                  stock_return=float(stock), index_return=float(benchmark),
                  vs_cash=round(float(stock*10000),2), vs_index=round(float((stock-benchmark)*10000),2))
    if hurdle is not None:
        result["vs_assumption"] = round(float((stock-Decimal(str(hurdle))/100)*10000),2)
    result["detail"] = (f"12 个月核验，等额每万元相对现金 {result['vs_cash']:+.2f} 元，"
                        f"相对沪深300 {result['vs_index']:+.2f} 元。价格口径，未计费用和分红。")
    if hurdle is not None:
        result["detail"] += f"相对原先假设的 {hurdle}% 门槛 {result['vs_assumption']:+.2f} 元。"
    return result


def evaluate(db, symbol, now, *, record=False):
    """An opening has one direction: the last eligible judgment known before that opening."""
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    entries = db.execute("""SELECT a.*, f.checked_at,f.payload AS first_check,
        json_extract(r.record, '$.payload.capital_argument.preferred') AS preference,
        json_extract(r.record, '$.public_input.valuation_test.hurdle_pct') AS hurdle
        FROM holding_assessment a LEFT JOIN research_result r USING(result_id)
        LEFT JOIN holding_assessment_first_check f USING(result_id)
        WHERE a.symbol=? AND a.delivered_at<=? ORDER BY a.delivered_at DESC,a.rowid DESC""",
        (symbol, utc_timestamp(now))).fetchall() if "holding_assessment" in tables else []
    extension = _visible_calendar(db, now) if entries else set()
    windows, rows, annual = set(), [], []
    counts = dict(mature=0, pending=0, unverified=0, neutral=0, superseded=0,
                  cash_correct=0, index_correct=0, cash_ties=0, index_ties=0, revised=0)
    for raw in entries:
        entry = dict(raw)
        checked_at, payload = entry.pop("checked_at"), entry.pop("first_check")
        row = _check(db, {k:v for k,v in entry.items() if k not in ("preference", "hurdle")}, now, extension)
        if row["start"] and row["start"] in windows:
            counts["superseded"] += 1
            continue
        windows.add(row["start"])
        if entry["preference"]:
            comparison = _capital_outcome(db, entry, row["start"], now, extension)
            if comparison:
                annual.append(comparison)
        if payload and checked_at <= utc_timestamp(now):
            original = json.loads(payload)
            if original != row:
                row["original"] = original
                row["detail"] += "。行情已修订，保留首次核验"
                counts["revised"] += 1
        elif record and row["status"] == "mature":
            db.execute("INSERT OR IGNORE INTO holding_assessment_first_check VALUES (?,?,?)",
                       (row["result_id"], utc_timestamp(now), json_text(row)))
        counts[row["status"]] += 1
        if row["status"] == "mature":
            for key in ("cash", "index"):
                counts[key + "_correct"] += int(row[key + "_verdict"] == "correct")
                counts[key + "_ties"] += int(row[key + "_verdict"] == "tie")
        rows.append(row)
    n = counts["mature"]
    summary = (f"20 日方向核验 {n} 笔可比，对现金正确 {counts['cash_correct']} 笔，对沪深300正确 {counts['index_correct']} 笔"
               if n else "尚无完成双基准核验的 20 日研究判断")
    if counts["cash_ties"] or counts["index_ties"]:
        summary += f"。与现金持平 {counts['cash_ties']} 笔，与沪深300持平 {counts['index_ties']} 笔"
    if counts["pending"] or counts["unverified"]:
        summary += f"。{counts['pending']} 笔未到期或等待日历，{counts['unverified']} 笔到期待核"
    if rows and rows[0]["status"] != "mature":
        summary += "。最近一次" + rows[0]["detail"]
    if counts["revised"]:
        summary += f"。{counts['revised']} 笔行情修订，按最新可见口径汇总"
    return dict(summary=summary, counts=counts, rows=rows, latest=rows[0] if rows else None,
                capital=annual[0] if annual else None,
                last_annual=next((r for r in annual if r["status"]=="mature"), None),
                latest_mature=next((r for r in rows if r["status"] == "mature"), None),
                method="交付后首个完整交易日开盘至第 20 日收盘，分别对比零息现金和沪深300。"
                       "持有或增持看相对上涨，减持看相对下跌，等待不评分。同次开盘只计最后判断。"
                       "价格收益未计分红费用，窗口可能重叠，不代表实际成交或策略收益。")


def effectiveness(service, symbol):
    with database(service.data_dir) as db:
        return evaluate(db, normalize_symbol(symbol), instant(service.clock()))

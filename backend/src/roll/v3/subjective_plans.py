"""User-reviewed, account-scoped versions of a single security's trading terms."""
import json
from datetime import date, time, datetime
from decimal import Decimal
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from roll.v3.market import utc_timestamp
from roll.v3.research_result_store import SCHEMA as RESEARCH_SCHEMA, read_result
from roll.v3.storage import database, ensure_schema, json_text
from roll.v3.watchlist import normalize_symbol, require_watched_symbol

_SCHEMA = """
CREATE TABLE IF NOT EXISTS subjective_version (
    version TEXT PRIMARY KEY, book_id TEXT NOT NULL, symbol TEXT NOT NULL,
    effective_at TEXT NOT NULL, record TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS subjective_current ON subjective_version(book_id,symbol,effective_at);
CREATE TABLE IF NOT EXISTS subjective_draft (
    book_id TEXT, symbol TEXT, record TEXT NOT NULL, PRIMARY KEY(book_id,symbol)
);
CREATE TABLE IF NOT EXISTS subjective_tracking (
    book_id TEXT NOT NULL, symbol TEXT NOT NULL, recorded_at TEXT NOT NULL, associated INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS subjective_tracking_at ON subjective_tracking(book_id,symbol,recorded_at)
"""


class Invalidation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: str = Field(min_length=1)
    operator: Literal["<", "<=", "==", "!=", ">=", ">"]
    value: str | int | float | bool
    action: Literal["pause", "exit"]


class TradingTerms(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entry_low: Decimal = Field(gt=0)
    entry_high: Decimal = Field(gt=0)
    target_fraction: Decimal | None = Field(default=None, gt=0, le=1)
    max_shares: int | None = Field(default=None, gt=0)
    stop_loss: Decimal = Field(gt=0)
    take_profit: Decimal = Field(gt=0)
    valid_until: str
    invalidation: Invalidation
    strategy_version: str | None = None
    # Absence retains the original allocation contract for saved and replayed plans.
    quantity_mode: Literal["add_step", "reduce_step", "reduce_to_cap"] | None = None
    step_shares: int | None = Field(default=None, strict=True, gt=0)
    adjustment_session: date | None = None

    @model_validator(mode="after")
    def boundaries(self):
        if self.entry_high < self.entry_low:
            raise ValueError("入场区间上限须大于等于下限")
        if self.quantity_mode is not None:
            if not self.adjustment_session or self.strategy_version is not None:
                raise ValueError("单次调整须指定交易日，不能将策略信号转为人工条款")
            if (self.quantity_mode == "reduce_to_cap") != (self.step_shares is None):
                raise ValueError("固定增减须指定股数，降至上限不能同时指定步长")
            if self.quantity_mode == "reduce_step" and self.max_shares is not None:
                raise ValueError("减固定股数和降至股数上限不能混用")
            if self.quantity_mode != "add_step" and self.target_fraction is not None:
                raise ValueError("单次减持按股数执行，请移除持仓比例")
        elif self.adjustment_session is not None or self.step_shares is not None:
            raise ValueError("请明确单次调整方向")
        if self.quantity_mode != "reduce_step" and self.target_fraction is None and self.max_shares is None:
            raise ValueError("请填写目标持仓比例或总股数上限")
        if self.stop_loss >= self.take_profit:
            raise ValueError("硬止损价须低于止盈价")
        return self


def _ts_limit(value):
    if len(value) == 10:
        value = datetime.combine(date.fromisoformat(value), time.max)
    return utc_timestamp(value)


def _current(db, book, symbol, cutoff):
    row = db.execute("SELECT record FROM subjective_version WHERE book_id=? AND symbol=? AND effective_at<=? "
                     "ORDER BY effective_at DESC,rowid DESC LIMIT 1", (book, symbol, cutoff)).fetchone()
    return json.loads(row[0]) if row else None


def _associated(db, book, symbol, cutoff):
    row = db.execute("SELECT associated FROM subjective_tracking WHERE book_id=? AND symbol=? AND recorded_at<=? "
                     "ORDER BY recorded_at DESC,rowid DESC LIMIT 1", (book, symbol, cutoff)).fetchone()
    return bool(row and row[0])


def associated_plan(db, book_id, symbol, as_of):
    """Preserve expired terms for exit handling and their original confirmation for audit."""
    ensure_schema(db, _SCHEMA)
    cutoff = utc_timestamp(as_of)
    if _associated(db, book_id, symbol, cutoff):
        return _current(db, book_id, symbol, cutoff)
    return None


def end_subjective_tracking(db, symbol, now):
    ensure_schema(db, _SCHEMA)
    for row in db.execute("SELECT DISTINCT book_id FROM subjective_tracking WHERE symbol=?", (symbol,)).fetchall():
        if _associated(db, row[0], symbol, now):
            db.execute("INSERT INTO subjective_tracking VALUES (?,?,?,0)", (row[0], symbol, now))


class SubjectivePlans:
    def __init__(self, data_dir):
        self.data_dir = data_dir

    def state(self, book_id, symbol, as_of=None, *, db=None):
        code, cutoff = normalize_symbol(symbol), utc_timestamp(as_of)
        with database(self.data_dir, db=db) as db:
            ensure_schema(db, _SCHEMA)
            versions = [json.loads(row[0]) for row in db.execute(
                "SELECT record FROM subjective_version WHERE book_id=? AND symbol=? AND effective_at<=? "
                "ORDER BY effective_at DESC,rowid DESC", (book_id, code, cutoff))]
            row = db.execute("SELECT record FROM subjective_draft WHERE book_id=? AND symbol=?",
                             (book_id, code)).fetchone()
            draft = json.loads(row[0]) if row else None
            return dict(current=versions[0] if versions else None, versions=versions,
                        draft=draft if draft and draft["saved_at"] <= cutoff else None,
                        associated=_associated(db, book_id, code, cutoff))

    def _review(self, db, book, symbol, now, terms, previous_version, source_result_id):
        ensure_schema(db, _SCHEMA)
        code = normalize_symbol(symbol)
        require_watched_symbol(db, code)
        current = _current(db, book, code, now)
        if previous_version != (current and current["version"]):
            raise ValueError("预案基线版本已变更，请查看最新差异后重新确认")
        if source_result_id:
            ensure_schema(db, RESEARCH_SCHEMA)
            result = read_result(db, source_result_id)
            if (result["target_type"] != "stock" or result["target_id"] != code or
                    utc_timestamp(result["delivered_at"]) > now):
                raise ValueError("请选择此标的截至审阅时已交付的研究结果")
        return dict(book_id=book, symbol=code, terms=terms,
                    previous_version=previous_version, source_result_id=source_result_id)

    def save(self, book_id, symbol, *, now, terms, previous_version, source_result_id=None, db=None):
        now = utc_timestamp(now)
        with database(self.data_dir, write=True, db=db) as db:
            draft = self._review(db, book_id, symbol, now, terms, previous_version, source_result_id)
            draft["saved_at"] = now
            db.execute("INSERT OR REPLACE INTO subjective_draft VALUES (?,?,?)",
                       (book_id, draft["symbol"], json_text(draft)))
            return draft

    def confirm(self, book_id, symbol, *, now, terms, previous_version, confirmed_by, source_result_id=None, db=None):
        now = utc_timestamp(now)
        with database(self.data_dir, write=True, db=db) as db:
            reviewed = self._review(db, book_id, symbol, now, terms, previous_version, source_result_id)
            key = (book_id, reviewed["symbol"])
            row = db.execute("SELECT record FROM subjective_draft WHERE book_id=? AND symbol=?", key).fetchone()
            saved = json.loads(row[0]) if row else {}
            if not row or any(saved.get(k) != v for k, v in reviewed.items()):
                raise ValueError("请先保存并审阅本次确认的预案草稿")
            record = self._publish(db, reviewed, now, confirmed_by)
            db.execute("DELETE FROM subjective_draft WHERE book_id=? AND symbol=?", key)
            return record

    def confirm_proposal(self, db, book_id, symbol, *, now, terms, previous_version, source_result_id, confirmed_by):
        """Publish the reviewed research proposal without consuming a separately authored trading draft."""
        reviewed = self._review(db, book_id, symbol, now, terms, previous_version, source_result_id)
        return self._publish(db, reviewed, now, confirmed_by)

    def _publish(self, db, reviewed, now, confirmed_by):
        if not confirmed_by.strip():
            raise ValueError("请填写确认人")
        record = self.complete(reviewed, now)
        if day := record["terms"].get("adjustment_session"):
            from roll.v3.plan import _decision_session
            from roll.v3.storage import instant
            if day != _decision_session(instant(now), db):
                raise ValueError("单次调整只能用于下一可交易时段，请核对交易日")
        record.update(version=f"subjective-{uuid4().hex}", confirmed_by=confirmed_by.strip(), effective_at=now)
        db.execute("INSERT INTO subjective_version VALUES (?,?,?,?,?)",
                   (record["version"], record["book_id"], record["symbol"], now, json_text(record)))
        return record

    @staticmethod
    def complete(reviewed, now):
        terms = TradingTerms.model_validate(reviewed["terms"]).model_dump(mode="json", exclude_none=True)
        terms["valid_until"] = _ts_limit(terms["valid_until"])
        if terms["valid_until"] <= now:
            raise ValueError("预案有效期须晚于审阅时点")
        if day := terms.get("adjustment_session"):
            from roll.v3.storage import instant, session_time
            opening = session_time(day, 9, 30)
            if not instant(now) < opening < instant(terms["valid_until"]):
                raise ValueError("单次调整须在开盘前确认，且有效期覆盖该次开盘")
        return {**reviewed, "terms": terms}

    def preview(self, book_id, symbol, *, now, terms, previous_version, source_result_id=None):
        now = utc_timestamp(now)
        with database(self.data_dir, write=True) as db:
            reviewed = self._review(db, book_id, symbol, now, terms, previous_version, source_result_id)
            proposed = self.complete(reviewed, now)
            from roll.v3.plan import preview_terms
            baseline = preview_terms(self.data_dir, book_id, reviewed["symbol"], now,
                                     proposed_subjective={**proposed, "version": "draft", "effective_at": now,
                                                          "confirmed_by": None}, db=db)
            return {**proposed, **baseline, "plan": baseline["after"]}

    def associate(self, book_id, symbol, associated, *, now):
        now, code = utc_timestamp(now), normalize_symbol(symbol)
        with database(self.data_dir, write=True) as db:
            state = self.state(book_id, code, now, db=db)
            require_watched_symbol(db, code)
            if associated and not state["current"]:
                raise ValueError("请先确认本票预案")
            if associated != state["associated"]:
                db.execute("INSERT INTO subjective_tracking VALUES (?,?,?,?)", (book_id, code, now, associated))
            return {**state, "associated": associated}

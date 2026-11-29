"""Submit a review announcement and reconnect its original research receipts."""
from contextlib import ExitStack

from fastapi import APIRouter
from pydantic import BaseModel, Field

from roll.v3.market import utc_timestamp
from roll.v3.research_lifecycle import attempt_lock


class AnnouncementInput(BaseModel):
    book_id: str = "real"
    registration_id: str | None = None
    submission_key: str | None = Field(default=None, min_length=1, max_length=128)
    question: str
    followup_kind: str = "question"
    user_pause: bool = False
    materials: list[dict] = Field(default_factory=list)


def announcement_router(decisions, service, pool):
    router = APIRouter(prefix="/api/announcements")

    def handoff(item, symbol, cutoff):
        request_id = item["request_id"]
        with ExitStack() as owner:
            lock = owner.enter_context(attempt_lock(service.data_dir, request_id))
            if lock is None:
                return
            with service.database(write=True) as db:
                if service.request_progress(db, request_id)["status"] != "awaiting_handoff":
                    return
                db.execute("UPDATE announcement_followup SET error=NULL WHERE request_id=?", (request_id,))
            lease = owner.pop_all()
            def prepare():
                with lease:
                    try:
                        service.run(target_type="stock", target_id=symbol, as_of=cutoff, request_id=request_id,
                                    followup_id=item["followup_id"], background=True)
                    except Exception as error:
                        with service.database(write=True) as db:
                            db.execute("UPDATE announcement_followup SET error=? WHERE request_id=?",
                                       (str(error), request_id))
            try:
                pool.submit(prepare)
            except RuntimeError:
                lease.close()
                raise

    @router.post("/{symbol}")
    def announce(symbol: str, payload: AnnouncementInput):
        now = service.clock()
        symbol = symbol.strip().upper()
        item = decisions.record_announcement(symbol, now=now, **payload.model_dump())
        handoff(item, symbol, item["recorded_at"])
        return item

    @router.post("/{symbol}/{followup_id}/retry")
    def retry_handoff(symbol: str, followup_id: str, book_id: str = "real"):
        item = decisions.research_followup(followup_id)
        if item.get("book_id") != book_id or item["symbol"] != symbol.upper():
            raise ValueError("请选择原公告事项")
        handoff(item, item["symbol"], item["recorded_at"])
        return {"request_id": item["request_id"]}

    @router.get("/{symbol}")
    def announcements(symbol: str, book_id: str = "real", registration_id: str | None = None):
        with service.database() as db:
            rows = decisions.announcements(db, book_id, symbol, registration_id)
            for row in rows:
                row.update(service.request_progress(db, row["request_id"]))
                if row["status"] == "awaiting_handoff":
                    with attempt_lock(service.data_dir, row["request_id"], observe=True) as vacant:
                        row["status"] = "pending" if vacant is None else "failed" if row["error"] else "interrupted"
            return rows

    @router.post("/{symbol}/{followup_id}/read")
    def read_announcement(symbol: str, followup_id: str, result_id: str, book_id: str = "real"):
        with service.database(write=True) as db:
            item = next((r for r in decisions.announcements(db, book_id, symbol, None)
                         if r["followup_id"] == followup_id), None)
            if not item or service.request_progress(db, item["request_id"])["result_id"] != result_id:
                raise ValueError("请选择原事项已交付的研究结果")
            db.execute("UPDATE announcement_followup SET read_at=COALESCE(read_at,?) WHERE followup_id=?",
                       (utc_timestamp(service.clock()), followup_id))
        return {"result_id": result_id}

    return router

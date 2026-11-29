"""HTTP entry points for delivered scenario research."""
from datetime import date
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel

from roll.v3.etf_basket_versions import FIXED_BASKET_VERSION
from roll.v3.research_pipeline import identity
from roll.v3.research_view import research_view
from roll.v3.research_result_store import layer_status


class ResearchRunInput(BaseModel):
    target_type: Literal["market", "stock"]
    target_id: str
    as_of: str | None = None
    purpose: str = "LIVE_RUN"
    scenario_id: Literal["market_short", "market_mid", "market_long", "stock_initial", "stock_recheck"] | None = None
    refresh_range: tuple[str, str] | None = None
    question: str | None = None
    followup_id: str | None = None


class DisplayInput(BaseModel):
    fulfilled_ids: list[str] = []
    displayed_hypothesis_ids: list[str] = []


class EtfSyncInput(BaseModel):
    trade_date: date
    basket_version: str = FIXED_BASKET_VERSION
    refresh: bool = False


class ResearchSyncInput(BaseModel):
    etf: EtfSyncInput | None = None
    target_id: str = "CN"
    as_of: str | None = None
    purpose: str = "LIVE_RUN"


def research_router(service):
    router = APIRouter(prefix="/api/research")

    @router.get("/sync")
    def sync_history():
        with service.database() as db:
            return [dict(row) for row in db.execute("""
                SELECT request_id, json_extract(record, '$.as_of') AS as_of
                FROM research_sync_receipt ORDER BY rowid DESC
            """)]

    @router.post("/sync")
    def sync(payload: ResearchSyncInput):
        return service.sync(target_id=payload.target_id, purpose=payload.purpose, as_of=payload.as_of,
                            etf=payload.etf.model_dump(mode="json") if payload.etf else None)

    @router.post("/run")
    def run(payload: ResearchRunInput):
        request_id = identity("request")
        request = payload.model_dump(exclude={"as_of"})
        outcomes = service.run(**request, as_of=payload.as_of,
                               request_id=request_id, background=True)
        layers = {}
        with service.database() as db:
            for outcome in outcomes if isinstance(outcomes, list) else [outcomes]:
                scenario = outcome["scenario_id"]
                layer = layer_status(db, request_id, scenario, outcome)
                if layer["decision_reason"] in ("reused", "fetch_failed"):
                    layer["status"] = "reused"
                elif outcome["status"] == "insufficient_evidence":
                    layer["result"] = outcome
                layers[scenario] = layer
        return {"request_id": request_id, "layers": layers}

    @router.post("/attempts/{attempt_id}/retry")
    def retry(attempt_id: str):
        return service.retry(attempt_id, background=True)

    @router.get("/results")
    def results(target_type: Literal["market", "stock"] = "market", target_id: str = "CN", purpose: str = "LIVE_RUN",
                request_id: str | None = None, result_id: str | None = None, include_history: bool = False):
        if result_id:
            return service.replay(result_id)
        if request_id:
            return service.sync_receipt(request_id, include_rechecks=True)
        return research_view(service, target_type, target_id, purpose, include_history=include_history)

    @router.post("/results/{result_id}/confirm-display")
    def confirm_display(result_id: str, payload: DisplayInput = DisplayInput()):
        return service.confirm_display(result_id, fulfilled_ids=payload.fulfilled_ids,
                                       displayed_hypothesis_ids=payload.displayed_hypothesis_ids)

    return router

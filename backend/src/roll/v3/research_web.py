"""HTTP entry points for delivered scenario research."""
from datetime import date
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from roll.v3.etf_basket_versions import FIXED_BASKET_VERSION
from roll.v3.research_proposals import ResearchProposal, ReviewConflict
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


class ProposalSave(BaseModel):
    group: Literal["dossier", "subjective", "both"]
    value: dict
    baseline: dict[str, str | None]


class ProposalConfirmation(BaseModel):
    group: Literal["dossier", "subjective"]
    review: str
    confirmed_by: str
    baseline: dict[str, str | None]


class ProposalPreview(BaseModel):
    dossier: dict
    subjective: dict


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

    proposal_path = "/{symbol}/proposals/{result_id}"

    def proposal_action(book_id, symbol, result_id, as_of, action, *args):
        try:
            with service.database(write=True) as db:
                proposal = ResearchProposal(service, db, book_id, symbol, result_id, as_of)
                return action(proposal, *args)
        except ReviewConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.get(proposal_path)
    def open_proposal(symbol: str, result_id: str, book_id: str = "real", as_of: str | None = None):
        return proposal_action(book_id, symbol, result_id, as_of, ResearchProposal.state)

    @router.post(proposal_path + "/save")
    def save_proposal(symbol: str, result_id: str, body: ProposalSave, book_id: str = "real", as_of: str | None = None):
        return proposal_action(book_id, symbol, result_id, as_of, ResearchProposal.save,
                               body.group, body.value, body.baseline)

    @router.post(proposal_path + "/confirm")
    def confirm_proposal(symbol: str, result_id: str, body: ProposalConfirmation,
                         book_id: str = "real", as_of: str | None = None):
        return proposal_action(book_id, symbol, result_id, as_of, ResearchProposal.confirm,
                               body.group, body.review, body.confirmed_by, body.baseline)

    @router.post(proposal_path + "/regenerate")
    def compare_regenerated(symbol: str, result_id: str, body: ProposalPreview, book_id: str = "real"):
        return proposal_action(book_id, symbol, result_id, None,
                               lambda proposal: proposal.compare_fields(body.dossier, body.subjective, regenerate=True))

    @router.post(proposal_path + "/preview")
    def preview_proposal(symbol: str, result_id: str, body: ProposalPreview,
                         book_id: str = "real", as_of: str | None = None):
        return proposal_action(book_id, symbol, result_id, as_of, ResearchProposal.preview,
                               body.dossier, body.subjective)

    @router.delete(proposal_path)
    def discard_proposal(symbol: str, result_id: str, group: Literal["dossier", "subjective", "both"] = "both",
                         book_id: str = "real", as_of: str | None = None):
        return proposal_action(book_id, symbol, result_id, as_of, ResearchProposal.discard, group)

    return router

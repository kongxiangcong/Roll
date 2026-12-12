"""HTTP entry points for delivered scenario research."""
from copy import copy
from datetime import date
from threading import Event
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, StrictBool

from roll.v3.etf_basket_versions import FIXED_BASKET_VERSION
from roll.v3.holding_adoption import (AdoptionConflict, adoptable, journey, read_adoption, set_adoption,
                                      tracking_lifespan)
from roll.v3.research_proposals import ResearchProposal, ReviewConflict
from roll.v3.research_pipeline import identity
from roll.v3.research_view import research_view
from roll.v3.research_result_store import layer_status
from roll.v3.storage import instant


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


class HoldingQuestion(BaseModel):
    symbol: str
    question: str = ""
    track: bool = True


class HoldingReview(BaseModel):
    period: Literal["daily", "weekly"] = "daily"
    rules: dict | None = None


class HoldingAdoption(BaseModel):
    book_id: str
    result_id: str
    active: StrictBool


def _answer(service, result):
    if not result:
        return None
    from roll.v3.holding_evaluation import effectiveness
    public, payload = result["public_input"], result["payload"]
    refs = {r for f in payload["findings"] for r in f["evidence_refs"]}
    refs.update(payload.get("assessment", {}).get("evidence_refs", []))
    refs.update(public.get("challenge", {}).get("evidence_refs", []))
    refs.update((payload.get("review") or {}).get("evidence_refs", []))
    refs.update((payload.get("capital_argument") or {}).get("evidence_refs", []))
    refs.add((public.get("valuation_test") or {}).get("anchor_id"))
    citations = {m["id"]: {k: m[k] for k in ("title", "symbol", "series", "source", "locator", "period_date",
                                             "extraction_version", "unverified_table")
                           if k in m} for m in public["materials"] + public["observations"] if m["id"] in refs}
    return {**payload, "track": result["thread_kind"] == "canonical", "result_id": result["result_id"],
            "adoptable": adoptable(result, instant(service.clock())),
            "question": public.get("question"), "as_of": public["as_of"], "citations": citations,
            "calculations": public.get("calculations", []),
            "valuation_test": public.get("valuation_test"),
            "web_leads": result.get("web_leads", []),
            "effectiveness": effectiveness(service, result["target_id"]) if result["thread_kind"] == "canonical" else None,
            "challenge": public.get("challenge"), "gaps": result["gaps"] + payload["gaps"]}


def research_router(service):
    wake = Event()
    router = APIRouter(prefix="/api/research", lifespan=tracking_lifespan(service, wake))

    @router.post("/ask")
    def ask(payload: HoldingQuestion):
        requester = service
        if service.resolve_executor and service.executor_name is None:
            from roll.v3.harness_settings import settings

            requester = copy(service)
            requester.executor_name = settings(service.data_dir)["stock_question"]
        result = requester.ask(payload.symbol, payload.question, track=payload.track, background=True)
        return {"attempt_id": result["attempt_id"], "status": result["status"]}

    @router.get("/inquiries/{attempt_id}")
    def inquiry(attempt_id: str):
        receipt = service.attempt(attempt_id)
        answer = service.replay(receipt["result_id"]) if receipt.get("result_id") else None
        return dict(status=receipt["status"], error=receipt.get("error"), answer=_answer(service, answer))

    @router.get("/holdings/{symbol}")
    def holding(symbol: str, book_id: str = "real"):
        from roll.v3.holding_review import read_reviews
        from roll.v3.watchlist import normalize_symbol

        symbol = normalize_symbol(symbol)
        head = service.current(symbol, "stock_initial", target_type="stock")
        return dict(answer=_answer(service, head), adoption=read_adoption(service, symbol, book_id),
                    **read_reviews(service, symbol, book_id=book_id))

    @router.get("/journey")
    def research_journey(book_id: str = "real"):
        return journey(service, book_id)

    @router.post("/holdings/{symbol}/adoption")
    def adopt_holding(symbol: str, payload: HoldingAdoption):
        try:
            state = set_adoption(service, symbol, **payload.model_dump())
        except AdoptionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        wake.set()
        return state

    @router.post("/holdings/{symbol}/review")
    def review_holding(symbol: str, payload: HoldingReview, book_id: str = "real"):
        from roll.v3.holding_review import review
        from roll.v3.watchlist import normalize_symbol

        return review(service, normalize_symbol(symbol), book_id=book_id, period=payload.period,
                      refresh=True, rules=payload.rules)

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

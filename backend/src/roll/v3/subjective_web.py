"""HTTP adapter for reviewed subjective trading plans."""
from fastapi import APIRouter
from pydantic import BaseModel

from roll.v3.subjective_plans import SubjectivePlans


class SubjectiveDraft(BaseModel):
    terms: dict
    previous_version: str | None
    source_result_id: str | None = None


class SubjectiveConfirmation(SubjectiveDraft):
    confirmed_by: str


class Association(BaseModel):
    associated: bool


def subjective_router(data_dir, clock):
    plans = SubjectivePlans(data_dir)
    router = APIRouter(prefix="/api/account/{book_id}/subjective-plans/{symbol}")

    @router.get("")
    def state(book_id: str, symbol: str, as_of: str | None = None):
        return plans.state(book_id, symbol, as_of or clock())

    @router.put("/draft")
    def draft(book_id: str, symbol: str, body: SubjectiveDraft):
        return plans.save(book_id, symbol, now=clock(), **body.model_dump())

    @router.post("/preview")
    def preview(book_id: str, symbol: str, body: SubjectiveDraft):
        return plans.preview(book_id, symbol, now=clock(), **body.model_dump())

    @router.post("/confirm")
    def confirm(book_id: str, symbol: str, body: SubjectiveConfirmation):
        return plans.confirm(book_id, symbol, now=clock(), **body.model_dump())

    @router.put("/association")
    def associate(book_id: str, symbol: str, body: Association):
        return plans.associate(book_id, symbol, body.associated, now=clock())

    return router

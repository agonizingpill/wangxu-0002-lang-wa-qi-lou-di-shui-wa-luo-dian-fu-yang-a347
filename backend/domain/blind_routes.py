"""Blind validation sessions: open, seal, submit curve predictions, reveal once."""
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from core.access import allow
from core.db import transaction
from domain import blind_book
from domain.blind_contracts import BlindPredictionsSubmit, BlindSessionCreate

router = APIRouter(prefix="/blind-sessions", tags=["Blind validation"])
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]


@router.get("")
def list_sessions(offset: Offset = 0, limit: Limit = 30, _=Depends(allow())):
    with transaction() as conn:
        return {"items": blind_book.list_sessions(conn, offset, limit)}


@router.post("", status_code=201)
def open_session(form: BlindSessionCreate, user=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        return blind_book.create_session(conn, form, user["id"])


@router.get("/{session_id}")
def read_session(session_id: int, _=Depends(allow())):
    with transaction() as conn:
        return blind_book.detail(conn, session_id)


@router.post("/{session_id}/seal")
def seal(session_id: int, user=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        return blind_book.seal_session(conn, session_id)


@router.post("/{session_id}/predictions", status_code=201)
def submit(session_id: int, form: BlindPredictionsSubmit, user=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        return blind_book.submit_predictions(conn, session_id, form.predictions, user["id"])


@router.post("/{session_id}/reveal")
def reveal(session_id: int, user=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        return blind_book.reveal_session(conn, session_id)

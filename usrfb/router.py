"""FastAPI router for user feedback endpoints."""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException

from .models import FeedbackRequest, FeedbackResponse
from .store import FeedbackStore

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["feedback"])

_store: FeedbackStore | None = None


def _get_store() -> FeedbackStore:
    global _store
    if _store is None:
        _store = FeedbackStore()
    return _store


@router.post("/feedback", response_model=FeedbackResponse)
async def submit_feedback(req: FeedbackRequest):
    """Submit thumbs-up/down feedback for a bot answer."""
    try:
        store = _get_store()
        row_id = store.save_feedback(
            session_id=req.session_id,
            message_index=req.message_index,
            question=req.question,
            answer=req.answer,
            rating=req.rating,
            comment=req.comment,
        )
        return FeedbackResponse(id=row_id)
    except Exception as exc:
        logger.exception("Error saving feedback")
        raise HTTPException(status_code=500, detail=str(exc))

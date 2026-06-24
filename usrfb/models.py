"""Pydantic models for feedback requests and responses."""

from typing import Optional
from pydantic import BaseModel, field_validator


class FeedbackRequest(BaseModel):
    session_id: str
    message_index: int
    question: str
    answer: str
    rating: str  # "up" | "down"
    comment: Optional[str] = None

    @field_validator("rating")
    @classmethod
    def validate_rating(cls, v: str) -> str:
        if v not in ("up", "down"):
            raise ValueError("rating must be 'up' or 'down'")
        return v

    @field_validator("comment", mode="before")
    @classmethod
    def require_comment_on_down(cls, v, info):
        rating = info.data.get("rating")
        if rating == "down" and not v:
            raise ValueError("comment is required when rating is 'down'")
        return v


class FeedbackResponse(BaseModel):
    id: int
    status: str = "ok"

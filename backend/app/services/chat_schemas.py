"""API contracts for candidate Chat."""

from typing import Any, Literal
from uuid import uuid4
from pydantic import BaseModel, Field


class ChatMessageIn(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class ChatRequest(BaseModel):
    messages: list[ChatMessageIn]
    session_id: str = Field(default_factory=lambda: str(uuid4()))
    candidate_id: str | None = None


class ChatResponse(BaseModel):
    reply: str
    session_id: str
    profile_updates: dict[str, Any] | None = None

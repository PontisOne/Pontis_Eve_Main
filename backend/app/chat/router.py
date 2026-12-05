"""HTTP routes for chat and conversational search."""

from __future__ import annotations

from fastapi import APIRouter, Header, Query

from app.chat import service

router = APIRouter()


@router.get("/candidate/{candidate_id}/chat")
async def get_candidate_chat(
    candidate_id: str,
    session_id: str | None = Query(default=None, max_length=160),
    authorization: str | None = Header(default=None),
):
    return await service.get_candidate_chat(
        candidate_id, session_id=session_id, authorization=authorization
    )


@router.post("/chat", response_model=service.ChatResponse)
async def chat(request: service.ChatRequest, authorization: str | None = Header(default=None)):
    return await service.chat(request, authorization=authorization)
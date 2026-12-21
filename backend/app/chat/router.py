"""HTTP routes for chat and conversational search."""

from __future__ import annotations

from fastapi import APIRouter, Header, Query
from pydantic import BaseModel, Field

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


@router.post("/candidate/{candidate_id}/chat/opening")
async def get_chat_opening(
    candidate_id: str,
    session_id: str = Query(..., min_length=8, max_length=160),
    authorization: str | None = Header(default=None),
):
    return await service.get_chat_opening(candidate_id, session_id, authorization)


@router.post("/candidate/{candidate_id}/chat/jobs-ready")
async def post_chat_jobs_ready(
    candidate_id: str,
    session_id: str = Query(..., min_length=8, max_length=160),
    authorization: str | None = Header(default=None),
):
    return await service.get_chat_jobs_ready(candidate_id, session_id, authorization)


@router.post("/candidate/{candidate_id}/chat/check-in")
async def post_chat_check_in(
    candidate_id: str,
    session_id: str = Query(..., min_length=8, max_length=160),
    authorization: str | None = Header(default=None),
):
    return await service.get_chat_check_in(candidate_id, session_id, authorization)


@router.get("/candidate/{candidate_id}/chat/requests/{request_id}/progress")
async def get_chat_request_progress(
    candidate_id: str,
    request_id: str,
    session_id: str = Query(..., min_length=1, max_length=160),
    authorization: str | None = Header(default=None),
):
    return await service.get_chat_request_progress(
        candidate_id, session_id, request_id, authorization
    )


class UndoProfileEditsRequest(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=160)
    edit_ids: list[str] = Field(..., min_length=1, max_length=20)


@router.post("/candidate/{candidate_id}/chat/profile-edits/undo")
async def undo_profile_edits(
    candidate_id: str,
    body: UndoProfileEditsRequest,
    authorization: str | None = Header(default=None),
):
    return await service.undo_profile_edits(
        candidate_id, body.session_id, body.edit_ids, authorization
    )


@router.get("/candidate/{candidate_id}/chat/confirmation")
async def get_pending_confirmation(
    candidate_id: str,
    session_id: str,
    authorization: str | None = Header(default=None),
):
    return await service.get_pending_confirmation(
        candidate_id, session_id, authorization
    )


@router.post("/candidate/{candidate_id}/chat/confirmation/{confirmation_id}/confirm")
async def confirm_chat_profile_change(
    candidate_id: str,
    confirmation_id: str,
    session_id: str = Query(..., max_length=160),
    authorization: str | None = Header(default=None),
):
    return await service.confirm_pending_confirmation(
        candidate_id, session_id, confirmation_id, authorization
    )


@router.post("/candidate/{candidate_id}/chat/confirmation/{confirmation_id}/reject")
async def reject_chat_profile_change(
    candidate_id: str,
    confirmation_id: str,
    session_id: str = Query(..., max_length=160),
    authorization: str | None = Header(default=None),
):
    return await service.reject_pending_confirmation(
        candidate_id, session_id, confirmation_id, authorization
    )


@router.post("/chat", response_model=service.ChatResponse)
async def chat(request: service.ChatRequest, authorization: str | None = Header(default=None)):
    return await service.chat(request, authorization=authorization)

"""HTTP routes for voice intake and provider callbacks."""

from __future__ import annotations

from fastapi import APIRouter, Header
from starlette.requests import Request as StarletteRequest

from app.voice import service

router = APIRouter()


@router.post("/voice/candidate-intake")
async def candidate_voice_intake(
    request: service.VoiceCandidateIntakeRequest,
    authorization: str | None = Header(default=None),
    x_request_id: str | None = Header(default=None, alias="X-Request-ID"),
):
    return await service.candidate_voice_intake(
        request, authorization=authorization, x_request_id=x_request_id
    )


@router.post("/voice/candidate-intake/progress")
async def candidate_voice_intake_progress(
    request: service.VoiceCandidateIntakeProgressRequest,
    authorization: str | None = Header(default=None),
    x_request_id: str | None = Header(default=None, alias="X-Request-ID"),
):
    return await service.candidate_voice_intake_progress(
        request, authorization=authorization, x_request_id=x_request_id
    )


@router.post("/webhooks/vapi")
async def vapi_webhook(request: StarletteRequest):
    return await service.vapi_webhook(request)

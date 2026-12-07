"""HTTP routes for voice intake and provider callbacks."""

from __future__ import annotations

from fastapi import APIRouter, Header
from starlette.requests import Request as StarletteRequest

from app.voice import service
from vapi_config import vapi_configuration_status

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


@router.get("/config/vapi")
async def get_vapi_config():
    """Return browser-safe Vapi configuration without exposing private keys."""
    import logging
    import os

    public_key = os.environ.get("VAPI_PUBLIC_KEY", "")
    assistant_id = os.environ.get("EVE_VAPI_ASSISTANT_ID", "")
    status = vapi_configuration_status()
    if not status["VAPI_PUBLIC_KEY"] or not status["EVE_VAPI_ASSISTANT_ID"]:
        missing = [name for name, configured in status.items() if not configured]
        logging.getLogger(__name__).error(
            "Vapi browser configuration incomplete; missing=%s", ",".join(missing)
        )
        from fastapi import HTTPException

        raise HTTPException(status_code=503, detail="Voice intake is not configured.")
    return {"publicKey": public_key, "assistantId": assistant_id}

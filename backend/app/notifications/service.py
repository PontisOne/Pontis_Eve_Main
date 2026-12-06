"""Notification service and provider integration."""

import asyncio
import logging
import os
from typing import Any

from fastapi import HTTPException

SessionLocal = None
def _build_support_email_text(message: str) -> str:
    return message.strip()
resend = None
SUPPORT_EMAIL_TO = "info@pontis.one"
logger = logging.getLogger(__name__)


def configure_dependencies(dependencies: dict[str, Any]) -> None:
    globals().update(
        {
            key: value
            for key, value in dependencies.items()
            if key not in {"_send_support_email", "_build_support_email_text"}
        }
    )


async def _send_support_email(subject: str, message: str, candidate_email: str = "") -> None:
    api_key = os.environ.get("RESEND_API_KEY", "").strip()
    from_email = os.environ.get("RESEND_FROM_EMAIL", "").strip()
    if not api_key or not from_email:
        raise HTTPException(status_code=503, detail="Support email is not configured.")
    if resend is None or not hasattr(resend, "Emails"):
        raise HTTPException(status_code=503, detail="Support email is unavailable.")

    params: dict[str, Any] = {
        "from": from_email,
        "to": [SUPPORT_EMAIL_TO],
        "subject": subject.strip(),
        "text": _build_support_email_text(message=message),
    }
    if candidate_email.strip():
        params["reply_to"] = candidate_email.strip()

    def _deliver() -> Any:
        resend.api_key = api_key
        return resend.Emails.send(params)

    try:
        await asyncio.to_thread(_deliver)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Failed to send candidate help email via Resend: %s", exc)
        raise HTTPException(status_code=502, detail="Failed to send support email.") from exc

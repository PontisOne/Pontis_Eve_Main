"""HTTP routes for candidate Chat."""

from dataclasses import dataclass
from typing import Any, Awaitable, Callable
from fastapi import APIRouter, Header
from app.services.chat_schemas import ChatRequest, ChatResponse


@dataclass(frozen=True)
class ChatRouteDependencies:
    chat: Callable[[Any, str | None], Awaitable[Any]]
    get_chat_history: Callable[[str, str | None], Awaitable[dict[str, Any]]]


def create_chat_router(dependencies: ChatRouteDependencies) -> APIRouter:
    router = APIRouter()

    @router.post("/chat", response_model=ChatResponse)
    async def chat_route(request: ChatRequest, authorization: str | None = Header(default=None)):
        return await dependencies.chat(request, authorization)

    @router.get("/candidate/{candidate_id}/chat")
    async def get_chat_route(candidate_id: str, authorization: str | None = Header(default=None)):
        return await dependencies.get_chat_history(candidate_id, authorization)

    return router

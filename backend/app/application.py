"""Application composition and process-level runtime construction.

Feature modules expose routers and dependency contracts; this module owns the
FastAPI process assembled from those pieces.  It deliberately does not import
``server`` or any feature implementation.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from dotenv import load_dotenv
from fastapi import APIRouter, FastAPI
from groq_client import GroqClientPool
from starlette.middleware.cors import CORSMiddleware

from app.database_config import AsyncDatabaseRuntime, create_async_database_runtime
from app.http_middleware import MiddlewareDependencies
from app.llm_runtime import (
    LLMRuntime,
    activate_legacy_runtime_provider,
)
from app.runtime_dependencies import configure_database


@dataclass(frozen=True)
class ApplicationRuntime:
    """Process-owned resources created once during application import."""

    app: FastAPI
    api_router: APIRouter
    database: AsyncDatabaseRuntime
    database_url: str | None
    llm_client: GroqClientPool
    llm_model: str
    docs_dir: Path
    cors_origins: tuple[str, ...]


@dataclass(frozen=True)
class RouterRegistration:
    router: APIRouter
    prefix: str | None = None


@dataclass(frozen=True)
class ApplicationComposition:
    """Dependencies needed to finish assembling the application."""

    api_router: APIRouter
    feature_routers: tuple[RouterRegistration, ...]
    middleware: MiddlewareDependencies
    on_startup: Callable[[], Awaitable[None]]
    on_shutdown: Callable[[], Awaitable[None]]
    cors_origins: tuple[str, ...]


def runtime_environment() -> str:
    return (
        os.environ.get("EVE_ENVIRONMENT")
        or os.environ.get("ENVIRONMENT")
        or os.environ.get("RAILWAY_ENVIRONMENT")
        or "development"
    ).strip().lower()


def configured_cors_origins() -> tuple[str, ...]:
    raw = os.environ.get("CORS_ORIGINS") or os.environ.get("ALLOWED_ORIGINS") or ""
    origins = [origin.strip().rstrip("/") for origin in raw.split(",") if origin.strip()]
    if not origins:
        origins = ["http://localhost:3000"]
    return tuple(dict.fromkeys(origins))


def create_application_runtime(root_dir: Path) -> ApplicationRuntime:
    """Create the app shell and process resources without importing features."""
    load_dotenv(root_dir / ".env")
    database_url = os.environ.get("DATABASE_URL")
    database = create_async_database_runtime(database_url)
    configure_database(database.session_local, database.engine)

    llm_model = os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile")
    llm_client = GroqClientPool(base_url="https://api.groq.com/openai/v1")
    environment = runtime_environment()
    app = FastAPI(
        docs_url=None if environment in {"production", "prod"} else "/docs",
        redoc_url=None if environment in {"production", "prod"} else "/redoc",
        openapi_url=None if environment in {"production", "prod"} else "/openapi.json",
    )
    docs_dir = Path(os.environ.get("EVE_DOCS_DIR", str(root_dir / "data" / "documents")))
    docs_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    return ApplicationRuntime(
        app=app,
        api_router=APIRouter(prefix="/api"),
        database=database,
        database_url=database_url,
        llm_client=llm_client,
        llm_model=llm_model,
        docs_dir=docs_dir,
        cors_origins=configured_cors_origins(),
    )


def activate_application_llm_runtime(
    client_provider: Callable[[], Any], model_provider: Callable[[], str]
) -> None:
    """Keep the legacy provider dynamic for compatibility patches and tests."""
    activate_legacy_runtime_provider(
        lambda: LLMRuntime(client=client_provider(), model=model_provider())
    )


def compose_application(app: FastAPI, composition: ApplicationComposition) -> FastAPI:
    """Register middleware, routers, CORS, and lifecycle handlers exactly once."""
    middleware = composition.middleware

    @app.middleware("http")
    async def reject_empty_voice_transcript_early(request, call_next):
        from app.http_middleware import reject_empty_voice_transcript_early as handler

        return await handler(request, call_next, middleware)

    @app.middleware("http")
    async def protect_resume_processing(request, call_next):
        from app.http_middleware import protect_resume_processing as handler

        return await handler(request, call_next, middleware)

    @app.middleware("http")
    async def enforce_candidate_route_ownership(request, call_next):
        from app.http_middleware import enforce_candidate_route_ownership as handler

        return await handler(request, call_next, middleware)

    @app.middleware("http")
    async def add_security_headers(request, call_next):
        from app.http_middleware import add_security_headers as handler

        return await handler(request, call_next, middleware)

    app.add_event_handler("startup", composition.on_startup)
    app.add_event_handler("shutdown", composition.on_shutdown)

    for registration in composition.feature_routers:
        if registration.prefix is None:
            app.include_router(registration.router)
        else:
            app.include_router(registration.router, prefix=registration.prefix)
    app.include_router(composition.api_router)
    app.add_middleware(
        CORSMiddleware,
        allow_credentials=True,
        allow_origins=list(composition.cors_origins),
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["Content-Disposition", "X-Total-Matching-Jobs"],
    )
    return app

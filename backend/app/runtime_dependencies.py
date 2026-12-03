"""Explicit runtime bindings shared by application subsystems.

The application bootstrap configures these bindings once after creating the
database engine.  Modules may still override them in focused tests without
importing the HTTP application module.
"""

from __future__ import annotations

import sys
from typing import Any

_session_local: Any = None
_engine: Any = None


def _ensure_configured() -> None:
    if _session_local is not None and _engine is not None:
        return
    # Direct job-module CLI execution does not pass through FastAPI startup.
    # Importing the legacy bootstrap here preserves that supported entrypoint;
    # normal application imports configure the registry before consumers run.
    from server import SessionLocal, engine  # noqa: PLC0415

    configure_database(SessionLocal, engine)


def configure_database(session_local: Any, engine: Any) -> None:
    global _session_local, _engine
    _session_local = session_local
    _engine = engine


def session_local() -> Any:
    _ensure_configured()
    server_module = sys.modules.get("server")
    if server_module is not None and getattr(server_module, "SessionLocal", _session_local) is not _session_local:
        return server_module.SessionLocal
    if _session_local is None:
        raise RuntimeError("Database runtime dependencies are not configured")
    return _session_local


def engine() -> Any:
    _ensure_configured()
    server_module = sys.modules.get("server")
    if server_module is not None and getattr(server_module, "engine", _engine) is not _engine:
        return server_module.engine
    if _engine is None:
        raise RuntimeError("Database runtime dependencies are not configured")
    return _engine

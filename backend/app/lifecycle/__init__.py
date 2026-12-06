"""Application lifecycle and middleware coordination."""

from .runtime import on_shutdown, on_startup

__all__ = ["on_shutdown", "on_startup"]

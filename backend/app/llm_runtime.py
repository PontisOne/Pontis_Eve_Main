"""Ownership and lifecycle for the process-wide LLM runtime."""

from __future__ import annotations

from dataclasses import dataclass
from threading import RLock, local
from typing import Any, Callable


class LLMRuntimeConfigurationError(RuntimeError):
    """Raised when no default LLM runtime has been configured."""


@dataclass(frozen=True)
class LLMRuntime:
    client: Any
    model: str


RuntimeProvider = Callable[[], LLMRuntime]

_lock = RLock()
_runtime: LLMRuntime | None = None
_legacy_provider: RuntimeProvider | None = None
_ownership_generation = 0
_resolution_sequence = 0
_committed_resolution = 0
_resolution_state = local()


def configure_llm_runtime(client: Any, model: str) -> None:
    """Atomically make an explicit client/model pair authoritative.

    Explicit configuration owns the runtime until a caller deliberately
    reactivates a legacy provider.  This prevents an old provider callback from
    silently overriding a later runtime update.
    """
    if client is None:
        raise ValueError("client is required")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("model is required")
    with _lock:
        global _legacy_provider, _ownership_generation, _runtime
        _runtime = LLMRuntime(client=client, model=model)
        _legacy_provider = None
        _ownership_generation += 1


def activate_legacy_runtime_provider(provider: RuntimeProvider) -> None:
    """Deliberately transfer ownership to a live legacy compatibility provider.

    Activation reserves ownership and a generation under the runtime lock, then
    invokes the provider outside that lock.  The returned value must be a
    complete ``LLMRuntime`` pair and is installed only if the same ownership
    generation is still active.  A stale activation therefore cannot overwrite
    newer configuration or provider ownership.  It cannot make two
    independently assigned legacy module globals atomic; callers needing
    atomic updates must use ``configure_llm_runtime``.
    """
    with _lock:
        global _ownership_generation
        _ownership_generation += 1
        activation_generation = _ownership_generation
    runtime = provider()
    if not isinstance(runtime, LLMRuntime):
        raise TypeError("legacy provider must return LLMRuntime")
    with _lock:
        global _legacy_provider, _runtime
        if activation_generation != _ownership_generation:
            return
        _legacy_provider = provider
        _runtime = runtime


def unregister_legacy_runtime_provider() -> None:
    """Stop using the legacy provider while retaining the current snapshot."""
    with _lock:
        global _legacy_provider, _ownership_generation
        _legacy_provider = None
        _ownership_generation += 1


def reset_llm_runtime() -> None:
    """Clear runtime state for isolated application/test teardown."""
    with _lock:
        global _legacy_provider, _ownership_generation, _runtime
        _legacy_provider = None
        _runtime = None
        _ownership_generation += 1


def get_llm_runtime() -> LLMRuntime:
    """Return one coherent runtime snapshot without invoking providers under lock."""
    global _committed_resolution, _runtime, _resolution_sequence
    while True:
        with _lock:
            provider = _legacy_provider
            generation = _ownership_generation
            snapshot = _runtime
            if provider is not None and getattr(_resolution_state, "provider", None) is not provider:
                _resolution_sequence += 1
            resolution = _resolution_sequence
        if provider is None:
            if snapshot is None:
                raise LLMRuntimeConfigurationError(
                    "LLM runtime dependencies are not configured"
                )
            return snapshot

        if getattr(_resolution_state, "provider", None) is provider:
            if snapshot is None:
                raise LLMRuntimeConfigurationError(
                    "LLM runtime dependencies are not configured"
                )
            return snapshot

        _resolution_state.provider = provider
        try:
            current = provider()
        finally:
            _resolution_state.provider = None
        if not isinstance(current, LLMRuntime):
            raise TypeError("legacy provider must return LLMRuntime")

        with _lock:
            if _legacy_provider is provider and _ownership_generation == generation:
                if resolution > _committed_resolution:
                    _runtime = current
                    _committed_resolution = resolution
                    return current
                # A later-started read has already committed a snapshot.
                if _runtime is not None:
                    return _runtime

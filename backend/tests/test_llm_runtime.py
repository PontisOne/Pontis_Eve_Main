"""Focused tests for the explicit LLM runtime contract."""

import ast
import importlib
import inspect
import os
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import llm_runtime as runtime_module
from app.llm_runtime import (
    LLMRuntime,
    LLMRuntimeConfigurationError,
    activate_legacy_runtime_provider,
    configure_llm_runtime,
    get_llm_runtime,
    reset_llm_runtime,
    unregister_legacy_runtime_provider,
)
from profile_extraction_service import extract_profile_field
from profile_extraction_schemas import ExtractionResult


@pytest.fixture(autouse=True)
def restore_runtime_ownership():
    """Restore process-wide runtime ownership after every runtime test."""
    server_was_loaded = "server" in sys.modules
    with runtime_module._lock:
        provider = runtime_module._legacy_provider
        snapshot = runtime_module._runtime
    yield
    if provider is not None:
        activate_legacy_runtime_provider(provider)
    elif snapshot is not None:
        configure_llm_runtime(snapshot.client, snapshot.model)
    elif not server_was_loaded and "server" in sys.modules:
        # Importing server installs its provider; retain that initialization
        # even when this test deliberately resets the runtime afterwards.
        server = sys.modules["server"]
        activate_legacy_runtime_provider(
            lambda: LLMRuntime(server.openai_client, server.GROQ_MODEL)
        )
    else:
        reset_llm_runtime()


def _response(content: str) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
    )


def _client(content: str) -> SimpleNamespace:
    return SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(return_value=_response(content))
            )
        )
    )


def test_configure_and_read_runtime():
    reset_llm_runtime()
    client = object()
    configure_llm_runtime(client, "runtime-model")
    runtime = get_llm_runtime()
    assert runtime.client is client
    assert runtime.model == "runtime-model"


def test_runtime_reconfiguration_replaces_previous_bindings():
    reset_llm_runtime()
    first_client = object()
    second_client = object()
    configure_llm_runtime(first_client, "first-model")
    configure_llm_runtime(second_client, "second-model")
    runtime = get_llm_runtime()
    assert runtime.client is second_client
    assert runtime.model == "second-model"


def test_live_provider_reflects_legacy_global_changes():
    reset_llm_runtime()
    state = {"client": object(), "model": "first-model"}
    activate_legacy_runtime_provider(
        lambda: LLMRuntime(client=state["client"], model=state["model"])
    )
    first = get_llm_runtime()
    state["client"] = object()
    state["model"] = "second-model"
    second = get_llm_runtime()
    assert second.client is state["client"]
    assert second.model == "second-model"
    assert second.client is not first.client


def test_reconfiguration_remains_authoritative_until_provider_reactivation():
    reset_llm_runtime()
    state = {"client": object(), "model": "legacy-model"}
    activate_legacy_runtime_provider(
        lambda: LLMRuntime(client=state["client"], model=state["model"])
    )
    configured_client = object()
    configure_llm_runtime(configured_client, "configured-model")
    configured = get_llm_runtime()
    assert configured.client is configured_client
    assert configured.model == "configured-model"
    state["model"] = "patched-legacy-model"
    assert get_llm_runtime() is configured
    activate_legacy_runtime_provider(
        lambda: LLMRuntime(client=state["client"], model=state["model"])
    )
    patched = get_llm_runtime()
    assert patched.client is state["client"]
    assert patched.model == "patched-legacy-model"


def test_legacy_provider_can_be_unregistered_without_stale_callback():
    reset_llm_runtime()
    state = {"client": object(), "model": "legacy-model"}
    activate_legacy_runtime_provider(
        lambda: LLMRuntime(client=state["client"], model=state["model"])
    )
    unregister_legacy_runtime_provider()
    state["model"] = "stale-provider-model"
    assert get_llm_runtime().model == "legacy-model"
    configure_llm_runtime(object(), "explicit-model")
    runtime = get_llm_runtime()
    assert runtime.model == "explicit-model"


def test_reset_requires_clean_reconfiguration():
    reset_llm_runtime()
    with pytest.raises(LLMRuntimeConfigurationError):
        get_llm_runtime()
    configure_llm_runtime(object(), "fresh-model")
    assert get_llm_runtime().model == "fresh-model"


def test_concurrent_configuration_reads_only_complete_pairs():
    reset_llm_runtime()
    pairs = [(object(), "model-a"), (object(), "model-b")]
    configure_llm_runtime(*pairs[0])
    observed = []
    barrier = threading.Barrier(2)

    def update() -> None:
        for pair in pairs * 100:
            configure_llm_runtime(*pair)
            barrier.wait()
            barrier.wait()

    def read() -> None:
        for _ in pairs * 100:
            barrier.wait()
            runtime = get_llm_runtime()
            observed.append((runtime.client, runtime.model))
            barrier.wait()

    writer = threading.Thread(target=update)
    reader = threading.Thread(target=read)
    writer.start()
    reader.start()
    writer.join()
    reader.join()
    assert observed
    assert all(pair in pairs for pair in observed)


def test_multiple_concurrent_readers_and_writers_observe_complete_pairs():
    reset_llm_runtime()
    writer_count = 3
    reader_count = 4
    iterations = 100
    pairs = [(object(), f"writer-model-{index}") for index in range(writer_count)]
    configure_llm_runtime(*pairs[0])
    observed = []
    failures = []
    observed_lock = threading.Lock()
    start = threading.Barrier(writer_count + reader_count + 1)
    finish = threading.Barrier(writer_count + reader_count + 1)

    def worker(action):
        try:
            start.wait(timeout=10)
            action()
        except BaseException as exc:  # propagate worker failures to the test
            with observed_lock:
                failures.append(exc)
        finally:
            try:
                finish.wait(timeout=10)
            except BaseException as exc:
                with observed_lock:
                    failures.append(exc)

    def writer(pair):
        def write_pairs():
            for _ in range(iterations):
                configure_llm_runtime(*pair)

        return write_pairs

    def read_pairs():
        for _ in range(iterations * writer_count):
            runtime = get_llm_runtime()
            with observed_lock:
                observed.append((runtime.client, runtime.model))

    threads = [
        threading.Thread(target=worker, args=(writer(pair),)) for pair in pairs
    ] + [threading.Thread(target=worker, args=(read_pairs,)) for _ in range(reader_count)]
    for thread in threads:
        thread.start()
    start.wait(timeout=10)
    finish.wait(timeout=30)
    for thread in threads:
        thread.join(timeout=10)

    assert not failures, failures
    assert all(thread.is_alive() is False for thread in threads)
    assert observed
    assert all(pair in pairs for pair in observed)


def test_provider_can_reenter_runtime_without_deadlock():
    reset_llm_runtime()
    baseline = LLMRuntime(client=object(), model="baseline")
    configure_llm_runtime(baseline.client, baseline.model)
    reentrant_result = []

    def provider():
        reentrant_result.append(get_llm_runtime())
        return LLMRuntime(client=object(), model="provider")

    activate_legacy_runtime_provider(provider)
    assert reentrant_result == [baseline]
    assert get_llm_runtime().model == "provider"


def test_provider_can_reconfigure_runtime_without_deadlock():
    reset_llm_runtime()
    replacement = object()
    should_reconfigure = {"value": False}

    def provider():
        if should_reconfigure["value"]:
            configure_llm_runtime(replacement, "replacement")
        return LLMRuntime(client=object(), model="provider")

    activate_legacy_runtime_provider(provider)
    should_reconfigure["value"] = True
    assert get_llm_runtime().client is replacement
    assert get_llm_runtime().model == "replacement"


def test_provider_exception_preserves_previous_snapshot():
    reset_llm_runtime()
    previous = object()
    configure_llm_runtime(previous, "previous")
    should_raise = {"value": False}

    def provider():
        if should_raise["value"]:
            raise RuntimeError("provider failed")
        return LLMRuntime(client=previous, model="provider")

    activate_legacy_runtime_provider(provider)
    should_raise["value"] = True
    with pytest.raises(RuntimeError, match="provider failed"):
        get_llm_runtime()
    unregister_legacy_runtime_provider()
    assert get_llm_runtime().client is previous
    assert get_llm_runtime().model == "provider"


def test_older_provider_read_cannot_replace_newer_snapshot():
    reset_llm_runtime()
    state = {"model": "initial"}
    entered = threading.Event()
    release = threading.Event()
    block = {"enabled": False}

    def provider():
        snapshot = LLMRuntime(client=state, model=state["model"])
        if block["enabled"] and threading.current_thread().name == "older-reader":
            entered.set()
            assert release.wait(timeout=5)
        return snapshot

    activate_legacy_runtime_provider(provider)
    block["enabled"] = True
    result = []
    reader = threading.Thread(name="older-reader", target=lambda: result.append(get_llm_runtime()))
    reader.start()
    assert entered.wait(timeout=5)
    state["model"] = "newer"
    assert get_llm_runtime().model == "newer"
    block["enabled"] = False
    release.set()
    reader.join(timeout=5)
    assert not reader.is_alive()
    assert result[0].model == "newer"
    unregister_legacy_runtime_provider()
    assert get_llm_runtime().model == "newer"


def test_overlapping_provider_reads_do_not_retry_callback():
    reset_llm_runtime()
    barrier = threading.Barrier(2, timeout=5)
    enabled = threading.Event()
    calls = []
    results = []
    errors = []

    def provider():
        if enabled.is_set():
            calls.append(threading.current_thread().name)
            barrier.wait()
        return LLMRuntime(client=object(), model="provider")

    activate_legacy_runtime_provider(provider)
    enabled.set()

    def read():
        try:
            results.append(get_llm_runtime())
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=read, name=str(i)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=7)
    assert not any(thread.is_alive() for thread in threads)
    assert not errors
    assert len(results) == 2
    assert sorted(calls) == ["0", "1"]


def test_earlier_read_returns_its_new_snapshot_while_later_read_is_blocked():
    reset_llm_runtime()
    first_entered = threading.Event()
    second_entered = threading.Event()
    release_first = threading.Event()
    release_second = threading.Event()
    enabled = threading.Event()
    results = {}
    errors = []

    def provider():
        if not enabled.is_set():
            return LLMRuntime("old-client", "old-model")
        if threading.current_thread().name == "first-reader":
            first_entered.set()
            assert release_first.wait(timeout=5)
        else:
            second_entered.set()
            assert release_second.wait(timeout=5)
        return LLMRuntime("new-client", "new-model")

    activate_legacy_runtime_provider(provider)
    enabled.set()

    def read(name):
        try:
            results[name] = get_llm_runtime()
        except BaseException as exc:
            errors.append(exc)

    first = threading.Thread(target=read, args=("first",), name="first-reader")
    second = threading.Thread(target=read, args=("second",), name="second-reader")
    first.start()
    assert first_entered.wait(timeout=5)
    second.start()
    assert second_entered.wait(timeout=5)
    try:
        release_first.set()
        first.join(timeout=5)
        assert not first.is_alive()
        assert results["first"] == LLMRuntime("new-client", "new-model")
    finally:
        release_first.set()
        release_second.set()
        first.join(timeout=5)
        second.join(timeout=5)
    assert not second.is_alive()
    assert not errors
    assert results["second"] == LLMRuntime("new-client", "new-model")


def test_provider_exception_clears_reentrancy_guard_for_same_thread():
    reset_llm_runtime()
    state = {"raise": False}
    valid_client = object()

    def provider():
        if state["raise"]:
            raise RuntimeError("provider failed")
        return LLMRuntime(client=valid_client, model="valid")

    activate_legacy_runtime_provider(provider)
    state["raise"] = True
    with pytest.raises(RuntimeError, match="provider failed"):
        get_llm_runtime()
    state["raise"] = False
    assert get_llm_runtime().client is valid_client
    assert get_llm_runtime().model == "valid"


def test_provider_exception_allows_same_thread_reactivation():
    reset_llm_runtime()
    should_raise = {"value": False}

    def failing_provider():
        if should_raise["value"]:
            raise RuntimeError("provider failed")
        return LLMRuntime(client=object(), model="initial")

    activate_legacy_runtime_provider(failing_provider)
    should_raise["value"] = True
    with pytest.raises(RuntimeError, match="provider failed"):
        get_llm_runtime()

    replacement = LLMRuntime(client=object(), model="replacement")
    activate_legacy_runtime_provider(lambda: replacement)
    assert get_llm_runtime() is replacement


def test_blocked_provider_cannot_overwrite_unregister_or_explicit_configuration():
    reset_llm_runtime()
    configure_llm_runtime(object(), "initial")
    started = threading.Event()
    release = threading.Event()

    def blocked_provider():
        started.set()
        release.wait()
        return LLMRuntime(client=object(), model="stale")

    activation = threading.Thread(
        target=activate_legacy_runtime_provider, args=(blocked_provider,)
    )
    activation.start()
    assert started.wait()
    configure_llm_runtime(object(), "new-explicit")
    release.set()
    activation.join()
    assert get_llm_runtime().model == "new-explicit"


def test_blocked_provider_cannot_overwrite_unregister():
    reset_llm_runtime()
    configure_llm_runtime(object(), "initial")
    started = threading.Event()
    release = threading.Event()

    def blocked_provider():
        started.set()
        release.wait()
        return LLMRuntime(client=object(), model="stale")

    activation = threading.Thread(
        target=activate_legacy_runtime_provider, args=(blocked_provider,)
    )
    activation.start()
    assert started.wait()
    unregister_legacy_runtime_provider()
    release.set()
    activation.join()
    assert get_llm_runtime().model == "initial"


def test_blocked_provider_cannot_overwrite_replacement_provider():
    reset_llm_runtime()
    configure_llm_runtime(object(), "initial")
    started = threading.Event()
    release = threading.Event()

    def blocked_provider():
        started.set()
        release.wait()
        return LLMRuntime(client=object(), model="stale")

    activation = threading.Thread(
        target=activate_legacy_runtime_provider, args=(blocked_provider,)
    )
    activation.start()
    assert started.wait()
    replacement = LLMRuntime(client=object(), model="replacement")
    activate_legacy_runtime_provider(lambda: replacement)
    release.set()
    activation.join()
    assert get_llm_runtime() is replacement


def test_server_wrapper_annotation_matches_service_contract():
    source = inspect.getsource(
        importlib.import_module("profile_extraction_service")
    )
    server_source = Path(__file__).resolve().parents[1].joinpath("server.py").read_text(
        encoding="utf-8"
    )
    assert "target_field: TargetField" in source
    assert "target_field: TargetField" in server_source


@pytest.mark.asyncio
async def test_server_wrapper_explicit_overrides_need_no_default_runtime():
    server_source = Path(__file__).resolve().parents[1].joinpath("server.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(server_source)
    wrapper = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "extract_profile_field"
    )
    extract = AsyncMock(return_value="sentinel")

    def unexpected_runtime_lookup():
        raise AssertionError("explicit overrides must not require a runtime")

    namespace = {
        "Any": object,
        "TargetField": str,
        "ExtractionResult": object,
        "get_llm_runtime": unexpected_runtime_lookup,
        "_extract_profile_field": extract,
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=[wrapper], type_ignores=[])), "server-wrapper", "exec"), namespace)
    client = object()
    result = await namespace["extract_profile_field"](
        target_field="skills", candidate_response="Python", client=client, model="explicit"
    )
    assert result == "sentinel"
    assert extract.await_args.kwargs["client"] is client
    assert extract.await_args.kwargs["model"] == "explicit"


@pytest.mark.asyncio
async def test_direct_extraction_uses_configured_runtime(monkeypatch):
    client = _client(
        '{"status":"ok","skills":["Python"],"confidence":0.9}'
    )
    configure_llm_runtime(client, "configured-model")
    monkeypatch.setattr(
        "profile_extraction_service.profile_extraction_cache.get",
        AsyncMock(return_value=None),
    )
    result = await extract_profile_field(
        target_field="skills",
        candidate_response="I use Python.",
    )
    assert result.status == "ok"
    assert client.chat.completions.create.await_args.kwargs["model"] == (
        "configured-model"
    )


@pytest.mark.asyncio
async def test_model_only_direct_call_uses_configured_default_client(monkeypatch):
    client = _client(
        '{"status":"ok","skills":["Python"],"confidence":0.9}'
    )
    configure_llm_runtime(client, "configured-model")
    monkeypatch.setattr(
        "profile_extraction_service.profile_extraction_cache.get",
        AsyncMock(return_value=None),
    )
    result = await extract_profile_field(
        target_field="skills",
        candidate_response="I use Python.",
        model="model-only-override",
    )
    assert result.status == "ok"
    assert client.chat.completions.create.await_args.kwargs["model"] == (
        "model-only-override"
    )


@pytest.mark.asyncio
async def test_explicit_model_cache_hit_does_not_require_runtime(monkeypatch):
    cached = ExtractionResult(status="ok", target_field="skills", value=["Python"])
    monkeypatch.setattr(
        "profile_extraction_service.profile_extraction_cache.get",
        AsyncMock(return_value=cached),
    )
    monkeypatch.setattr(
        "profile_extraction_service.get_llm_runtime",
        lambda: (_ for _ in ()).throw(LLMRuntimeConfigurationError("not configured")),
    )
    assert await extract_profile_field(
        target_field="skills", candidate_response="Python", model="explicit"
    ) is cached


@pytest.mark.asyncio
async def test_explicit_client_and_model_override_runtime(monkeypatch):
    configured = _client(
        '{"status":"ok","skills":["Configured"],"confidence":0.9}'
    )
    explicit = _client(
        '{"status":"ok","skills":["Explicit"],"confidence":0.9}'
    )
    configure_llm_runtime(configured, "configured-model")
    monkeypatch.setattr(
        "profile_extraction_service.profile_extraction_cache.get",
        AsyncMock(return_value=None),
    )
    result = await extract_profile_field(
        target_field="skills",
        candidate_response="I use Explicit.",
        client=explicit,
        model="explicit-model",
    )
    assert result.value == ["Explicit"]
    assert explicit.chat.completions.create.await_args.kwargs["model"] == (
        "explicit-model"
    )
    configured.chat.completions.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_client_uses_runtime_default_model(monkeypatch):
    configured = _client(
        '{"status":"ok","skills":["Configured"],"confidence":0.9}'
    )
    explicit = _client(
        '{"status":"ok","skills":["Explicit"],"confidence":0.9}'
    )
    configure_llm_runtime(configured, "default-model")
    monkeypatch.setattr(
        "profile_extraction_service.profile_extraction_cache.get",
        AsyncMock(return_value=None),
    )
    await extract_profile_field(
        target_field="skills",
        candidate_response="I use Explicit.",
        client=explicit,
    )
    assert explicit.chat.completions.create.await_args.kwargs["model"] == (
        "default-model"
    )


@pytest.mark.asyncio
async def test_explicit_model_uses_runtime_default_client(monkeypatch):
    configured = _client(
        '{"status":"ok","skills":["Configured"],"confidence":0.9}'
    )
    configure_llm_runtime(configured, "default-model")
    monkeypatch.setattr(
        "profile_extraction_service.profile_extraction_cache.get",
        AsyncMock(return_value=None),
    )
    await extract_profile_field(
        target_field="skills",
        candidate_response="I use Configured.",
        model="override-model",
    )
    assert configured.chat.completions.create.await_args.kwargs["model"] == (
        "override-model"
    )


def test_profile_extraction_has_no_server_import():
    source = inspect.getsource(importlib.import_module("profile_extraction_service"))
    assert "from server import" not in source
    assert "import server" not in source


@pytest.mark.asyncio
async def test_server_compatibility_wrapper_reads_patched_globals(monkeypatch):
    pytest.importorskip("aiosqlite")
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
    server = importlib.import_module("server")
    client = _client(
        '{"status":"ok","skills":["Patched"],"confidence":0.9}'
    )
    monkeypatch.setattr(server, "openai_client", client)
    monkeypatch.setattr(server, "GROQ_MODEL", "patched-model")
    monkeypatch.setattr(
        "profile_extraction_service.profile_extraction_cache.get",
        AsyncMock(return_value=None),
    )
    result = await server.extract_profile_field(
        target_field="skills",
        candidate_response="I use Patched.",
    )
    assert result.value == ["Patched"]
    assert client.chat.completions.create.await_args.kwargs["model"] == (
        "patched-model"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("configure_first", [True, False])
async def test_server_patch_and_runtime_configuration_have_explicit_precedence(
    monkeypatch, configure_first
):
    pytest.importorskip("aiosqlite")
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    server = importlib.import_module("server")
    configured_client = _client(
        '{"status":"ok","skills":["Configured"],"confidence":0.9}'
    )
    patched_client = object()
    monkeypatch.setattr(
        "profile_extraction_service.profile_extraction_cache.get",
        AsyncMock(return_value=None),
    )
    if configure_first:
        configure_llm_runtime(configured_client, "configured-model")
        monkeypatch.setattr(server, "openai_client", patched_client)
    else:
        monkeypatch.setattr(server, "openai_client", patched_client)
        configure_llm_runtime(configured_client, "configured-model")

    result = await server.extract_profile_field(
        target_field="skills", candidate_response="Python"
    )
    # Explicit configuration owns the shared runtime until the legacy
    # provider is deliberately reactivated, regardless of patch order.
    assert result.value == ["Configured"]
    assert configured_client.chat.completions.create.await_args.kwargs["model"] == "configured-model"
    assert get_llm_runtime().client is configured_client

    explicit_client = _client(
        '{"status":"ok","skills":["Explicit"],"confidence":0.9}'
    )
    explicit_result = await server.extract_profile_field(
        target_field="skills", candidate_response="Python",
        client=explicit_client, model="explicit-model",
    )
    assert explicit_result.value == ["Explicit"]
    assert explicit_client.chat.completions.create.await_args.kwargs["model"] == "explicit-model"


@pytest.mark.asyncio
async def test_server_wrapper_empty_input_needs_no_runtime():
    pytest.importorskip("aiosqlite")
    server = importlib.import_module("server")
    reset_llm_runtime()
    result = await server.extract_profile_field(
        target_field="skills", candidate_response="  "
    )
    assert result.status == "empty"


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [None, "explicit-model"])
async def test_server_wrapper_cache_hit_needs_no_runtime(monkeypatch, model):
    pytest.importorskip("aiosqlite")
    server = importlib.import_module("server")
    reset_llm_runtime()
    monkeypatch.setenv("GROQ_MODEL", "cache-default-model")
    cached = ExtractionResult(status="ok", target_field="skills", value=["Python"])
    lookup = AsyncMock(return_value=cached)
    monkeypatch.setattr("profile_extraction_service.profile_extraction_cache.get", lookup)
    result = await server.extract_profile_field(
        target_field="skills", candidate_response="Python", model=model
    )
    assert result is cached
    lookup.assert_awaited_once()

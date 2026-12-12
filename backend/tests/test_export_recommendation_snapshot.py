import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.export_recommendation_snapshot import (  # noqa: I001
    ExportSafetyError,
    ReadOnlyQdrantClient,
    _approved_output_dir,
    _read_rows,
    _pseudonym,
    _qdrant_payload_ids,
    redact_text,
    validate_arguments,
)


def test_missing_hmac_secret_fails_closed():
    with pytest.raises(ExportSafetyError):
        _pseudonym("id", b"candidate", "too-short")


def test_redaction_removes_contact_data_and_urls():
    value = redact_text("Call +1 555-555-1234 or a@example.com https://example.com/x")
    assert "555-555" not in value
    assert "a@example.com" not in value
    assert "https://" not in value


def test_unsupported_mode_and_confirmation_are_rejected(tmp_path, monkeypatch):
    root = tmp_path / "exports"
    root.mkdir()
    monkeypatch.setenv("RECOMMENDATION_EXPORT_ROOT", str(root))
    with pytest.raises(ExportSafetyError):
        validate_arguments("original-refresh-snapshot", True, str(root / "x"))
    with pytest.raises(ExportSafetyError):
        validate_arguments("reconstructed-current-state", False, str(root / "x"))


def test_output_is_restricted_to_approved_root(tmp_path, monkeypatch):
    root = tmp_path / "exports"
    root.mkdir()
    monkeypatch.setenv("RECOMMENDATION_EXPORT_ROOT", str(root))
    assert _approved_output_dir(str(root / "safe")).is_relative_to(root)
    with pytest.raises(ExportSafetyError):
        _approved_output_dir(str(tmp_path / "outside"))


class _Point:
    def __init__(self, job_id):
        self.payload = {"job_id": job_id}


class _ReadOnlyQdrant:
    collection_name = "job_chunks"

    def __init__(self):
        self.calls = []

    def scroll(self, **kwargs):
        self.calls.append(kwargs)
        return ([_Point("job-1")], None)

    def __getattr__(self, name):
        if name in {
            "upsert",
            "delete",
            "set_payload",
            "overwrite_payload",
            "create_collection",
        }:
            raise AssertionError(f"mutation method accessed: {name}")
        raise AttributeError(name)


def test_qdrant_collection_uses_scroll_only_and_no_vectors():
    client = _ReadOnlyQdrant()
    ids, complete = _qdrant_payload_ids(client)
    assert ids == {"job-1"}
    assert complete is True
    assert client.calls[0]["with_vectors"] is False


def test_read_only_qdrant_wrapper_exposes_no_mutation_methods():
    wrapped = ReadOnlyQdrantClient(_ReadOnlyQdrant(), "job_chunks")
    for method in ("upsert", "delete", "set_payload", "overwrite_payload"):
        with pytest.raises(AttributeError):
            getattr(wrapped, method)


class _Result:
    def mappings(self):
        return self

    def all(self):
        return [{"ok": True}]


class _ReadOnlySession:
    def __init__(self):
        self.statements = []
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def execute(self, statement, _params=None):
        self.statements.append(str(statement))
        return _Result()

    async def commit(self):
        self.committed = True


def test_postgres_query_starts_read_only_and_never_commits():
    session = _ReadOnlySession()

    def factory():
        return session

    rows = asyncio.run(_read_rows(factory, "SELECT 1"))
    assert rows == [{"ok": True}]
    assert session.statements[0] == "SET TRANSACTION READ ONLY"
    assert session.committed is False


class _PartialQdrant(_ReadOnlyQdrant):
    def scroll(self, **kwargs):
        self.calls.append(kwargs)
        raise RuntimeError("offline transport failure")


def test_partial_qdrant_scan_is_marked_incomplete():
    ids, complete = _qdrant_payload_ids(_PartialQdrant())
    assert ids == set()
    assert complete is False

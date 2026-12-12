from types import SimpleNamespace
from uuid import UUID

from scripts.audit_job_index_integrity import (
    classify_event_history,
    classify_point,
    normalize_point_id,
)


def point(
    job_id=None,
    point_id=None,
    version="v2_structured",
    model="all-MiniLM-L6-v2",
    dimension=384,
):
    payload = {}
    if job_id is not None:
        payload["job_id"] = job_id
    payload.update({"embedding_version": version, "embedding_model": model})
    return SimpleNamespace(id=point_id, payload=payload, vector=[0.0] * dimension)


def audit_point(point_value):
    counters = __import__("collections").Counter()
    examples = {
        name: []
        for name in (
            "missing_job_id",
            "invalid_job_id",
            "invalid_point_id",
            "point_id_mismatch",
            "incorrect_version",
            "incorrect_model",
            "invalid_dimension",
        )
    }
    job_id = classify_point(point_value, counters, examples)
    return job_id, counters


def test_correct_point_id_and_payload_job_id():
    job_id = "00000000-0000-0000-0000-000000000001"
    assert audit_point(point(job_id, UUID(job_id).int % (2**63)))[0] == job_id


def test_incorrect_deterministic_point_id():
    job_id = "00000000-0000-0000-0000-000000000001"
    _, counters = audit_point(point(job_id, 123))
    assert counters["point_id_payload_mismatches"] == 1


def test_invalid_job_uuid():
    _, counters = audit_point(point("not-a-uuid", 1))
    assert counters["invalid_job_id_formats"] == 1


def test_missing_job_id():
    _, counters = audit_point(point())
    assert counters["missing_job_id_payloads"] == 1


def test_duplicate_payload_job_ids_are_countable():
    job_id = "00000000-0000-0000-0000-000000000001"
    first = audit_point(point(job_id, UUID(job_id).int % (2**63)))
    second = audit_point(point(job_id, UUID(job_id).int % (2**63)))
    assert first[0] == second[0] == job_id


def test_missing_postgres_job_and_orphan_job_set_operations():
    postgres_visible = {"a", "b"}
    qdrant_ids = {"b", "c"}
    assert postgres_visible - qdrant_ids == {"a"}
    assert qdrant_ids - postgres_visible == {"c"}


def test_incorrect_embedding_metadata_and_dimension():
    _, counters = audit_point(
        point(
            "00000000-0000-0000-0000-000000000001",
            1,
            version="old",
            model="old-model",
            dimension=3,
        )
    )
    assert counters["incorrect_embedding_versions"] == 1
    assert counters["incorrect_embedding_models"] == 1
    assert counters["invalid_vector_dimensions"] == 1


def test_historical_failed_event_followed_by_succeeded_event():
    result = classify_event_history(
        [
            {
                "status": "succeeded",
                "event_type": "job_updated",
                "attempt_count": 1,
                "updated_at": "2026-12-02",
            },
            {
                "status": "failed",
                "event_type": "job_updated",
                "attempt_count": 1,
                "updated_at": "2026-12-01",
            },
        ]
    )
    assert result["latest"]["status"] == "succeeded"
    assert result["historical_failed_count"] == 1


def test_latest_event_failed():
    result = classify_event_history(
        [
            {
                "status": "failed",
                "event_type": "job_updated",
                "attempt_count": 5,
                "updated_at": "2026-12-02",
            },
        ]
    )
    assert result["latest"]["status"] == "failed"
    assert result["latest"]["attempt_count"] == 5


def test_job_with_no_event():
    result = classify_event_history([])
    assert result["latest"]["status"] is None
    assert result["historical_failed_count"] == 0


def test_event_history_orders_real_datetimes_and_nulls_last():
    result = classify_event_history([
        {"event_id": "old", "status": "failed", "updated_at": "2026-12-01T12:00:00+00:00", "created_at": None},
        {"event_id": "new", "status": "succeeded", "updated_at": "2026-12-02T12:00:00+00:00", "created_at": None},
        {"event_id": "null", "status": "pending_indexing", "updated_at": None, "created_at": None},
    ])
    assert result["latest"]["event_id"] == "new"
    assert result["historical_failed_count"] == 1


def test_event_revision_is_preserved_for_comparison():
    result = classify_event_history([
        {"event_id": "e1", "revision": "rev-1", "status": "succeeded", "updated_at": "2026-12-02T00:00:00+00:00"},
    ])
    assert result["latest"]["revision"] == "rev-1"


def test_point_id_normalization_rejects_bool_and_invalid_text():
    assert normalize_point_id(True) is None
    assert normalize_point_id("not-an-id") is None
    assert normalize_point_id("42") == 42

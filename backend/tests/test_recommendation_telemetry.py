"""Focused tests for recommendation telemetry primitives."""

import re

import pytest


@pytest.fixture(autouse=True)
def _reset_provider():
    import recommendation_telemetry as telemetry

    telemetry.reset_secret_provider_for_tests()
    yield
    telemetry.reset_secret_provider_for_tests()


def test_correlation_ids_are_unique_and_prefixed():
    import recommendation_telemetry as telemetry

    refresh_ids = {telemetry.new_refresh_correlation_id() for _ in range(20)}
    request_ids = {telemetry.new_request_correlation_id() for _ in range(20)}
    assert len(refresh_ids) == 20
    assert len(request_ids) == 20
    assert all(re.fullmatch(r"rfr_[0-9a-f]{32}", value) for value in refresh_ids)
    assert all(re.fullmatch(r"req_[0-9a-f]{32}", value) for value in request_ids)


def test_candidate_pseudonym_is_stable_and_distinct(monkeypatch):
    import recommendation_telemetry as telemetry

    telemetry.configure_secret_provider(lambda: "a" * 48)
    first = telemetry.pseudonymize_candidate_id("candidate-1")
    assert first == telemetry.pseudonymize_candidate_id("candidate-1")
    assert first != telemetry.pseudonymize_candidate_id("candidate-2")
    assert "candidate-1" not in first
    assert "a" * 48 not in first


def test_missing_or_invalid_secret_fails_closed():
    import recommendation_telemetry as telemetry

    telemetry.configure_secret_provider(lambda: "")
    with pytest.raises(RuntimeError):
        telemetry.pseudonymize_candidate_id("candidate-1")

    telemetry.configure_secret_provider(lambda: None)
    with pytest.raises(RuntimeError):
        telemetry.pseudonymize_candidate_id("candidate-1")


def test_event_schema_and_names_are_versioned_and_opaque():
    import recommendation_telemetry as telemetry

    telemetry.configure_secret_provider(lambda: "b" * 48)
    event = telemetry.diagnostic_event(
        telemetry.REFRESH_DIAGNOSTIC_EVENT,
        correlation_id=telemetry.new_refresh_correlation_id(),
        candidate_key=telemetry.pseudonymize_candidate_id("candidate-1"),
        fields={"final_recommendations": 2, "fallback_executed": False},
    )
    assert event["event"] == "recommendation_refresh_diagnostics"
    assert event["schema_version"] == 1
    assert event["final_recommendations"] == 2
    assert "candidate-1" not in repr(event)
    assert "b" * 48 not in repr(event)


def test_event_rejects_unknown_name_and_invalid_fields():
    import recommendation_telemetry as telemetry

    telemetry.configure_secret_provider(lambda: "c" * 48)
    key = telemetry.pseudonymize_candidate_id("candidate-1")
    with pytest.raises(ValueError):
        telemetry.diagnostic_event(
            "other_event", correlation_id="rfr_x", candidate_key=key
        )
    with pytest.raises(ValueError):
        telemetry.diagnostic_event(
            telemetry.GET_DIAGNOSTIC_EVENT,
            correlation_id="req_x",
            candidate_key=key,
            fields={"_raw_candidate_id": "candidate-1"},
        )


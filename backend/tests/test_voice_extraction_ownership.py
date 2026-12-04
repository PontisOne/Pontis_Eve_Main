"""Focused regression checks for PR07 Voice Intake ownership seams."""

from app.api.voice_intake_routes import (
    VoiceCandidateIntakeProgressRequest,
    VoiceCandidateIntakeRequest,
    VoiceNote,
)
from app.services import voice_intake_observability
from app.services.voice_intake_persistence_service import (
    VoiceIntakePersistenceDependencies,
    VoiceIntakePersistenceService,
)
from app.services.voice_intake_schema import ensure_voice_intake_schema


def test_voice_request_models_are_owned_by_voice_routes():
    assert VoiceCandidateIntakeRequest.__module__ == "app.api.voice_intake_routes"
    assert VoiceCandidateIntakeProgressRequest.__module__ == "app.api.voice_intake_routes"
    assert VoiceNote.__module__ == "app.api.voice_intake_routes"


def test_server_compatibility_seams_delegate_to_extracted_modules():
    import server

    assert server.VoiceCandidateIntakeRequest is VoiceCandidateIntakeRequest
    assert server.VoiceCandidateIntakeProgressRequest is VoiceCandidateIntakeProgressRequest
    assert server.VoiceNote is VoiceNote
    assert server._safe_voice_request_id("not-a-uuid") != "not-a-uuid"
    assert server._voice_observability is voice_intake_observability
    assert callable(ensure_voice_intake_schema)


def test_voice_persistence_service_public_constructor_is_available():
    dependencies = VoiceIntakePersistenceDependencies(
        session_local=lambda: None,
        parse_raw_data=lambda value: value,
    )
    service = VoiceIntakePersistenceService(dependencies)

    assert service.dependencies is dependencies

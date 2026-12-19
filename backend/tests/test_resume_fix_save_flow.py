"""Fix My Resume save: the server applies approved changes and undoes removed ones."""

import asyncio
import json

import fitz
import pytest

import server
from tests.test_pdf_inplace_editor import change, single_column


class _Result:
    def __init__(self, row=None):
        self._row = row

    def mappings(self):
        return self

    def first(self):
        return self._row


class _Db:
    def __init__(self, store):
        self.store = store

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.store.setdefault("sql", []).append(sql)
        if "INSERT INTO candidate_recommendation_resumes" in sql:
            row = dict(params)
            for key in (
                "parsed_resume_json",
                "applied_document_change_ids",
                "confirmation_state",
            ):
                row[key] = json.loads(row[key])
            self.store["row"] = row
            return _Result()
        if "internal_candidate_resumes" in sql:
            return _Result(self.store.get("internal_resume"))
        return _Result(self.store.get("row"))

    async def commit(self):
        return None


@pytest.fixture
def save_env(monkeypatch, tmp_path):
    original = tmp_path / "uploads" / "resume.pdf"
    original.parent.mkdir()
    original.write_bytes(single_column())
    store: dict = {}
    base_resume = {
        "name": "Asha Rao",
        "headline": "Backend Engineer",
        "bio": "Backend engineer building Python services for payments at scale.",
        "skills": ["Python", "FastAPI", "PostgreSQL", "Redis"],
        "work_experience": [],
        "education": [],
        "certifications": [],
        "projects": [],
        "experience_years": 3,
    }

    async def candidate_row(_cid):
        return {
            "raw_data": {
                "original_resume_storage_key": "resume.pdf",
                "original_resume_mime_type": "application/pdf",
            }
        }

    async def job_row(*_):
        return {"id": "job-1", "job_id": "job-1"}

    async def scoped_state(*_):
        return store.get("row")

    monkeypatch.setattr(server, "_get_candidate_row", candidate_row)
    monkeypatch.setattr(server._jobs_service, "_get_job_match_improvement_row", job_row)
    monkeypatch.setattr(
        server._jobs_service, "get_recommendation_resume_state", scoped_state
    )
    monkeypatch.setattr(server, "_resume_editor_payload", lambda _c: dict(base_resume))
    monkeypatch.setattr(
        server, "_candidate_storage_dir", lambda _cid: tmp_path / "store"
    )
    monkeypatch.setattr(server, "_resolve_candidate_document_path", lambda *_: original)
    monkeypatch.setattr(server, "SessionLocal", lambda: _Db(store))
    return store, base_resume


def _save(updates):
    return asyncio.run(
        server._save_recommendation_resume_updates("cand", "rec", updates)
    )


def _pdf_text(store, tmp_path):
    name = store["row"]["edited_resume_storage_key"]
    path = tmp_path / "store" / "recommendations" / "rec" / "resume" / name
    return fitz.open(path)[0].get_text()


def test_server_applies_approved_changes_to_the_scored_copy(save_env, tmp_path):
    store, base = save_env
    docker = change(section="skills", action="add_skill", content="Docker")
    kubernetes = change(section="skills", action="add_skill", content="Kubernetes")
    # The editor sends its draft without the changes merged in.
    result = _save({**base, "document_changes": [docker, kubernetes]})
    parsed = store["row"]["parsed_resume_json"]
    assert parsed["skills"][-2:] == ["Docker", "Kubernetes"]
    assert result["unplaced_change_ids"] == []
    assert set(store["row"]["applied_document_change_ids"]) == {
        docker["change_id"],
        kubernetes["change_id"],
    }
    assert ", Docker, Kubernetes" in _pdf_text(store, tmp_path)
    # Saving again with the same (already applied) changes adds nothing twice.
    _save({**parsed, "document_changes": [docker, kubernetes]})
    assert store["row"]["parsed_resume_json"]["skills"].count("Docker") == 1


def test_undo_takes_a_saved_change_out_of_the_document_and_the_score(
    save_env, tmp_path
):
    store, base = save_env
    docker = change(section="skills", action="add_skill", content="Docker")
    rewrite = change(
        section="summary",
        action="replace_text",
        original_text="Python services for payments at scale",
        content="Python payment services at scale",
    )
    _save({**base, "document_changes": [docker, rewrite]})
    saved = store["row"]["parsed_resume_json"]
    assert "Python payment services" in saved["bio"]

    result = _save(
        {
            **saved,
            "document_changes": [docker, rewrite],
            "removed_change_ids": [docker["change_id"]],
        }
    )
    parsed = store["row"]["parsed_resume_json"]
    assert result["removed_change_ids"] == [docker["change_id"]]
    assert store["row"]["confirmation_state"]["removed_change_ids"] == [
        docker["change_id"]
    ]
    assert "Docker" not in parsed["skills"]
    assert "Python payment services" in parsed["bio"]
    assert store["row"]["applied_document_change_ids"] == [rewrite["change_id"]]
    assert [c["change_id"] for c in parsed["_applied_document_changes"]] == [
        rewrite["change_id"]
    ]
    text = _pdf_text(store, tmp_path)
    assert "Docker" not in text
    assert "Python payment services" in text


def test_undo_before_the_first_save_never_applies_the_change(save_env):
    store, base = save_env
    docker = change(section="skills", action="add_skill", content="Docker")
    result = _save(
        {
            **base,
            "document_changes": [docker],
            "removed_change_ids": [docker["change_id"]],
        }
    )
    assert "Docker" not in store["row"]["parsed_resume_json"]["skills"]
    assert store["row"]["applied_document_change_ids"] == []
    assert result["removed_change_ids"] == []


def test_removed_ids_must_be_uuids(save_env):
    _store, base = save_env
    with pytest.raises(server.HTTPException) as caught:
        _save({**base, "removed_change_ids": ["not-a-uuid"]})
    assert caught.value.status_code == 422


def test_text_resume_without_an_upload_can_undo_and_reflects_text_edits(
    save_env, monkeypatch, tmp_path
):
    """No uploaded file: the job's resume is built from the edited text."""
    store, base = save_env
    monkeypatch.setattr(
        server, "_resolve_candidate_document_path", lambda *_: tmp_path / "missing.pdf"
    )
    docker = change(section="skills", action="add_skill", content="Docker")
    _save({**base, "document_changes": [docker]})
    saved = store["row"]["parsed_resume_json"]
    assert "Docker" in saved["skills"]
    assert store["row"]["edited_resume_mime_type"] == "application/pdf"

    # Undo used to fail with 409 here and block every later save.
    result = _save(
        {
            **saved,
            "bio": "Typed in the text editor.",
            "document_changes": [docker],
            "removed_change_ids": [docker["change_id"]],
        }
    )
    parsed = store["row"]["parsed_resume_json"]
    assert result["removed_change_ids"] == [docker["change_id"]]
    assert "Docker" not in parsed["skills"]
    text = _pdf_text(store, tmp_path)
    assert "Typed in the text editor." in text
    assert "Docker" not in text


def test_original_found_through_the_internal_resume_record(
    save_env, monkeypatch, tmp_path
):
    """The save edits the same file the live view shows, wherever it is stored."""
    store, base = save_env
    original = tmp_path / "uploads" / "resume.pdf"

    async def candidate_row(_cid):
        return {"raw_data": {}}

    monkeypatch.setattr(server, "_get_candidate_row", candidate_row)
    monkeypatch.setattr(
        server,
        "_resolve_candidate_document_path",
        lambda _cid, _kind, key: original if key == "legacy/resume.pdf" else None,
    )
    store["internal_resume"] = {"source_path": "legacy/resume.pdf"}
    docker = change(section="skills", action="add_skill", content="Docker")
    _save({**base, "document_changes": [docker]})
    # Edited in place in the candidate's own PDF, not a generated resume.
    assert ", Docker" in _pdf_text(store, tmp_path)


def test_docx_save_with_nothing_new_keeps_the_document(save_env, monkeypatch, tmp_path):
    """Undoing a change before it was saved must not fail on a DOCX resume."""
    from docx import Document

    store, base = save_env
    original = tmp_path / "uploads" / "resume.docx"
    document = Document()
    document.add_paragraph("Asha Rao")
    document.save(str(original))
    monkeypatch.setattr(server, "_resolve_candidate_document_path", lambda *_: original)
    docker = change(section="skills", action="add_skill", content="Docker")
    result = _save(
        {**base, "document_changes": [], "removed_change_ids": [docker["change_id"]]}
    )
    assert result["updated"] is True
    row = store["row"]
    assert row["edited_resume_mime_type"] == server._DOCX_MIME_TYPE
    assert row["edited_resume_storage_key"].endswith(".docx")


def test_a_save_changes_only_this_jobs_copy(save_env, tmp_path):
    """Back in Eve's main chat everything is as before: the candidate's
    profile and their uploaded file are never written by Fix My Resume."""
    store, base = save_env
    original = tmp_path / "uploads" / "resume.pdf"
    before = original.read_bytes()
    name = change(
        section="document", action="remove_text", original_text="Asha", content=""
    )
    skill = change(
        section="skills", action="remove_text", original_text="Redis", content=""
    )

    _save({**base, "document_changes": [name, skill]})

    writes = [
        sql
        for sql in store["sql"]
        if any(word in sql.upper() for word in ("INSERT", "UPDATE", "DELETE"))
    ]
    assert writes and all("candidate_recommendation_resumes" in sql for sql in writes)
    assert original.read_bytes() == before


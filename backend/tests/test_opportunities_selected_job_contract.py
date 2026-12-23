from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_selected_opportunity_has_serializer_id_mapping():
    source = (ROOT / "backend/app/jobs/router.py").read_text(encoding="utf-8")
    assert '"id": selected["job_id"]' in source
    assert '"id": str(r["id"])' in source


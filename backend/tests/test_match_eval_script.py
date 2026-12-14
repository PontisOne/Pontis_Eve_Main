"""Scoring math of the offline matching evaluation script."""

import json

from scripts import match_eval


def test_score_reports_precision_and_suggests_floor(tmp_path, capsys):
    jobs = [
        {"job_id": "a", "v1_rank": 1, "v2_rank": 1, "similarity": 0.8, "label": "good"},
        {"job_id": "b", "v1_rank": 2, "v2_rank": 2, "similarity": 0.7, "label": "good"},
        {"job_id": "c", "v1_rank": 3, "similarity": 0.2, "label": "bad"},
        {"job_id": "d", "v2_rank": 3, "similarity": 0.3, "label": "bad"},
    ]
    path = tmp_path / "eval.json"
    path.write_text(json.dumps({"c1": {"jobs": jobs}}), encoding="utf-8")

    match_eval.score(path)
    out = capsys.readouterr().out

    assert "v1 precision@10: 2/3" in out
    assert "v2 precision@10: 2/3" in out
    floor = float(out.split("MATCHING_V2_MIN_SIMILARITY=")[1].split()[0])
    assert 0.3 < floor <= 0.7

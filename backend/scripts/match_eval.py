"""Compare v1 and v2 job matching for real candidates and calibrate v2.

Never writes recommendations: the save step is replaced by a capture, and the
refresh lease taken by each run is released straight after.  Needs the same
DATABASE_URL / Qdrant settings as the backend.

Run from backend/:

  # 1. Generate side-by-side top lists and a labels template
  python -m scripts.match_eval --candidates c1,c2 --out eval.json

  # 2. Fill "label" with "good" or "bad" for each job in eval.json, then:
  python -m scripts.match_eval --score eval.json

Step 1 runs v2 with the similarity floor disabled so every candidate job
carries its similarity; step 2 reports precision@10 for v1 and v2 and the
floor that best separates good from bad labels.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
from typing import Any

TOP_N = 10


async def _ranked(candidate_id: str, mode: str) -> list[dict[str, Any]]:
    """Run one refresh in ``mode`` and return the ranked jobs it would save."""
    import candidate_job_matching_service as matching
    from app.db.infrastructure import SessionLocal

    os.environ["MATCHING_V2_MODE"] = mode
    captured: list[tuple[str, float, dict]] = []

    async def capture(_db, **kwargs):
        captured.extend(kwargs["ranked_jobs"])
        async with SessionLocal() as lease_db:
            await matching.release_refresh_lease(
                lease_db,
                kwargs["candidate_id"],
                kwargs["owner_token"],
                kwargs["lease_generation"],
            )
            await lease_db.commit()
        return False  # nothing is persisted

    original = matching._persist_candidate_recommendations
    matching._persist_candidate_recommendations = capture
    try:
        result = await matching.refresh_candidate_job_matches(
            candidate_id, {}, SessionLocal
        )
    finally:
        matching._persist_candidate_recommendations = original
    if not captured and getattr(result, "status", "") != "persistence_failed":
        print(
            f"  {candidate_id} {mode}: no ranking ({getattr(result, 'status', result)})"
        )
    job_ids = [job_id for job_id, _, _ in captured]
    titles = await _titles(job_ids)
    return [
        {
            "job_id": job_id,
            "title": titles.get(job_id, ("", ""))[0],
            "company": titles.get(job_id, ("", ""))[1],
            "score": round(score, 4),
            "similarity": components.get("similarity"),
        }
        for job_id, score, components in captured
    ]


async def _titles(job_ids: list[str]) -> dict[str, tuple[str, str]]:
    if not job_ids:
        return {}
    from sqlalchemy import text

    from app.db.infrastructure import SessionLocal

    async with SessionLocal() as db:
        rows = await db.execute(
            text(
                "SELECT id::text, title, company_name FROM job_descriptions "
                "WHERE id::text = ANY(:ids)"
            ),
            {"ids": job_ids},
        )
        return {row[0]: (row[1] or "", row[2] or "") for row in rows.fetchall()}


async def generate(candidate_ids: list[str], out: Path) -> None:
    os.environ["MATCHING_V2_MIN_SIMILARITY"] = "0"  # expose every similarity
    report: dict[str, Any] = {}
    for candidate_id in candidate_ids:
        v1 = await _ranked(candidate_id, "off")
        v2 = await _ranked(candidate_id, "on")
        jobs: dict[str, dict[str, Any]] = {}
        for source, ranked in (("v1", v1), ("v2", v2)):
            for rank, job in enumerate(ranked, start=1):
                entry = jobs.setdefault(job["job_id"], {**job, "label": ""})
                entry[f"{source}_rank"] = rank
                if source == "v2":
                    entry["similarity"] = job["similarity"]
        report[candidate_id] = {
            "v1_count": len(v1),
            "v2_count_floor_off": len(v2),
            "jobs": sorted(
                jobs.values(),
                key=lambda job: min(job.get("v1_rank", 999), job.get("v2_rank", 999)),
            ),
        }
        print(f"{candidate_id}: v1={len(v1)} v2(floor off)={len(v2)}")
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"Label each job 'good' or 'bad' in {out}, then run --score {out}")


def _precision(
    jobs: list[dict[str, Any]], key: str, floor: float | None = None
) -> tuple[int, int]:
    top = [
        job
        for job in sorted((job for job in jobs if key in job), key=lambda job: job[key])
        if floor is None or (job.get("similarity") or 0.0) >= floor
    ][:TOP_N]
    labelled = [job for job in top if job.get("label") in {"good", "bad"}]
    return sum(job["label"] == "good" for job in labelled), len(labelled)


def score(path: Path) -> None:
    report = json.loads(path.read_text(encoding="utf-8"))
    all_jobs = [job for entry in report.values() for job in entry["jobs"]]
    for name, key in (("v1", "v1_rank"), ("v2", "v2_rank")):
        good = total = 0
        for entry in report.values():
            g, t = _precision(entry["jobs"], key)
            good, total = good + g, total + t
        print(
            f"{name} precision@{TOP_N}: {good}/{total} labelled = {good / total:.0%}"
            if total
            else f"{name}: no labels"
        )
    labelled = [
        job
        for job in all_jobs
        if job.get("label") in {"good", "bad"} and job.get("similarity") is not None
    ]
    if not labelled:
        print("No labelled v2 jobs with similarity; cannot suggest a floor.")
        return
    best = max(
        (round(step * 0.05, 2) for step in range(0, 20)),
        key=lambda floor: _f1(labelled, floor),
    )
    print(f"Suggested MATCHING_V2_MIN_SIMILARITY={best} (F1={_f1(labelled, best):.2f})")
    for floor in (0.25, 0.3, 0.35, 0.4, 0.45, 0.5, 0.55, 0.6):
        kept = [job for job in labelled if job["similarity"] >= floor]
        good = sum(job["label"] == "good" for job in kept)
        print(
            f"  floor {floor:.2f}: keeps {len(kept)} "
            f"({good} good, {len(kept) - good} bad)"
        )


def _f1(labelled: list[dict[str, Any]], floor: float) -> float:
    kept = [job for job in labelled if job["similarity"] >= floor]
    good_total = sum(job["label"] == "good" for job in labelled)
    true_pos = sum(job["label"] == "good" for job in kept)
    if not kept or not good_total:
        return 0.0
    precision, recall = true_pos / len(kept), true_pos / good_total
    return 0.0 if not true_pos else 2 * precision * recall / (precision + recall)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--candidates", help="comma-separated candidate ids")
    parser.add_argument("--out", type=Path, default=Path("match_eval.json"))
    parser.add_argument("--score", type=Path, help="labelled report to score")
    args = parser.parse_args()
    if args.score:
        score(args.score)
    elif args.candidates:
        ids = [value.strip() for value in args.candidates.split(",") if value.strip()]
        asyncio.run(generate(ids, args.out))
    else:
        parser.error("pass --candidates or --score")


if __name__ == "__main__":
    main()

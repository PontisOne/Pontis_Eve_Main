"""One-off: re-extract must-have skills for active jobs stored before the split.

Run from backend/:  python -m scripts.backfill_job_skill_split [--limit N]
The scheduler also does this in small batches; this script just finishes it
faster.  Safe to re-run: marked rows are skipped.
"""

from __future__ import annotations

import argparse
import asyncio
import logging

from app.job_ingestion.scheduler import backfill_job_skill_split


async def _run(limit: int | None, batch_size: int) -> None:
    cursor: str | None = None
    total_updated = total_scanned = 0
    while limit is None or total_scanned < limit:
        updated, scanned, cursor = await backfill_job_skill_split(
            batch_size=batch_size, after_id=cursor
        )
        total_updated += updated
        total_scanned += scanned
        print(f"scanned={total_scanned} updated={total_updated}", flush=True)
        if not scanned:
            break


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=None, help="max jobs to scan")
    parser.add_argument("--batch-size", type=int, default=20)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_run(args.limit, args.batch_size))


if __name__ == "__main__":
    main()

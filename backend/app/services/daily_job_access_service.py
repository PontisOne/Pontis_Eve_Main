from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from sqlalchemy import text


@dataclass(frozen=True)
class DailyJobAccessDependencies:
    session_local: Callable[..., Any]
    product_current_date: Callable[[], Any]
    has_active_subscription: Callable[[dict], bool]
    daily_limit: Callable[[], int]
    http_exception: Callable[..., Exception]
    candidate_visible_where: Callable[[str], str]


def daily_job_limit_reached(used: int, request_more: bool, dependencies: DailyJobAccessDependencies) -> bool:
    return request_more and used >= dependencies.daily_limit()


async def claim_daily_job_access(
    candidate_id: str,
    candidate: dict,
    request_more: bool = False,
    access_date: Any = None,
    eligible_ids: list[str] | None = None,
    opportunity_type: str = "jobs",
    dependencies: DailyJobAccessDependencies | None = None,
) -> bool:
    if dependencies.has_active_subscription(candidate):
        return False

    access_date = access_date or dependencies.product_current_date()
    async with dependencies.session_local() as db:
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
            {"lock_key": f"daily-job-access:{candidate_id}"},
        )
        used_row = await db.execute(
            text("""
            SELECT COUNT(*) FROM candidate_daily_job_access
            WHERE candidate_id = :cid AND access_date = :access_date
        """),
            {"cid": candidate_id, "access_date": access_date},
        )
        used = used_row.scalar() or 0
        if daily_job_limit_reached(used, request_more, dependencies):
            raise dependencies.http_exception(
                status_code=403,
                detail={
                    "code": "daily_job_limit_reached",
                    "message": "Unlock more jobs by subscribing.",
                },
            )

        slots = max(0, dependencies.daily_limit() - used)
        if slots:
            eligible_clause = ""
            params = {"cid": candidate_id, "slots": slots, "opportunity_type": opportunity_type}
            if eligible_ids is not None:
                eligible_clause = "AND cjr.id = ANY(CAST(:eligible_ids AS uuid[]))"
                params["eligible_ids"] = eligible_ids
            candidates = await db.execute(
                text(f"""
                SELECT cjr.id
                FROM candidate_job_recommendations cjr
                JOIN job_descriptions jd ON jd.id = cjr.job_id
                WHERE cjr.candidate_id = :cid AND cjr.hidden_at IS NULL
                  {eligible_clause}
                  AND {dependencies.candidate_visible_where("jd")}
                  AND jd.is_active IS TRUE
                  AND COALESCE(jd.opportunity_type, 'jobs') = :opportunity_type
                  AND NOT EXISTS (
                    SELECT 1 FROM candidate_daily_job_access access
                    WHERE access.candidate_id = cjr.candidate_id
                      AND access.recommendation_id = cjr.id
                  )
                ORDER BY cjr.recommendation_rank ASC NULLS LAST,
                         cjr.match_score DESC NULLS LAST
                LIMIT :slots
            """),
                params,
            )
            for row in candidates.fetchall():
                await db.execute(
                    text("""
                    INSERT INTO candidate_daily_job_access
                        (candidate_id, recommendation_id, access_date)
                    VALUES (:cid, :rid, :access_date)
                    ON CONFLICT (candidate_id, recommendation_id, access_date) DO NOTHING
                """),
                    {
                        "cid": candidate_id,
                        "rid": str(row[0]),
                        "access_date": access_date,
                    },
                )
        await db.commit()
    return True

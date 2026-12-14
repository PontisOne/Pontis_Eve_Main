"""Bounded TheirStack jobs API client."""

import logging
import os
import re
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)
BASE_URL = "https://api.theirstack.com"

IT_JOB_TITLE_PATTERNS = (
    "python developer",
    "backend developer",
    "software engineer",
    "software developer",
    "java developer",
    "full stack developer",
    "frontend developer",
    "api developer",
    "ai engineer",
    "machine learning engineer",
    "data engineer",
    "data scientist",
    "devops engineer",
    "cloud engineer",
    "aws engineer",
    "azure engineer",
    "qa automation engineer",
    "test automation engineer",
    "cybersecurity engineer",
    "site reliability engineer",
    "platform engineer",
    "database administrator",
    "software architect",
    "technical lead",
    "mobile developer",
    "android developer",
    "ios developer",
    "generative ai engineer",
    "llm engineer",
    "rag engineer",
)

NON_TECHNICAL_JOB_TITLE_PATTERNS = (
    "sales",
    "marketing",
    "human resources",
    "recruitment",
    "finance",
    "accounting",
    "customer support",
    "business development",
)

# These explicit phrases cover common technical titles that are not represented
# by the API allowlist above.  Do not accept a bare "engineer": titles such as
# procurement engineer must not pass merely because they contain that word.
ADDITIONAL_IT_JOB_TITLE_PATTERNS = (
    "fullstack developer",
    "backend engineer",
    "rag developer",
    "server administrator",
    "support engineer",
    "technical support engineer",
    "service delivery engineer",
)


def is_it_job_title(title: Any) -> bool:
    """Return whether a title contains an approved technical role phrase."""
    normalized_title = re.sub(r"[^a-z0-9]+", " ", str(title or "").casefold()).strip()
    if not normalized_title:
        return False
    patterns = (*IT_JOB_TITLE_PATTERNS, *ADDITIONAL_IT_JOB_TITLE_PATTERNS)
    return any(
        re.search(
            rf"(?<![a-z0-9]){re.escape(pattern)}(?![a-z0-9])",
            normalized_title,
        )
        for pattern in patterns
    )


class TheirStackAPIError(RuntimeError):
    pass


@dataclass(frozen=True)
class TheirStackConfig:
    api_key: str
    limit: int = 25
    max_pages: int = 1
    max_jobs_per_run: int = 25
    timeout: float = 20.0

    @classmethod
    def from_env(cls):
        def integer(name, default):
            try:
                return max(1, int(os.getenv(name, default)))
            except (TypeError, ValueError):
                return default

        try:
            timeout = max(1.0, float(os.getenv("THEIRSTACK_TIMEOUT", "20")))
        except ValueError:
            timeout = 20.0
        return cls(
            os.getenv("THEIRSTACK_API_KEY", "").strip(),
            integer("THEIRSTACK_LIMIT", 25),
            integer("THEIRSTACK_MAX_PAGES", 1),
            integer("THEIRSTACK_MAX_JOBS_PER_RUN", 25),
            timeout,
        )


class TheirStackClient:
    def __init__(self, config=None, client=None):
        self.config = config or TheirStackConfig.from_env()
        self.client = client

    async def fetch_jobs(self) -> list[dict[str, Any]]:
        if not self.config.api_key:
            raise TheirStackAPIError("THEIRSTACK_API_KEY is not configured")
        owned = self.client is None
        client = self.client or httpx.AsyncClient(timeout=self.config.timeout)
        jobs = []
        try:
            for page in range(self.config.max_pages):
                remaining = self.config.max_jobs_per_run - len(jobs)
                if remaining <= 0:
                    break
                payload = {
                    "limit": min(self.config.limit, remaining),
                    "page": page,
                    "posted_at_max_age_days": 30,
                    "job_country_code_or": ["IN"],
                    "job_title_or": list(IT_JOB_TITLE_PATTERNS),
                    "job_title_not": list(NON_TECHNICAL_JOB_TITLE_PATTERNS),
                }
                try:
                    response = await client.post(
                        f"{BASE_URL}/v1/jobs/search",
                        json=payload,
                        headers={
                            "Authorization": f"Bearer {self.config.api_key}",
                            "Accept": "application/json",
                            "Content-Type": "application/json",
                        },
                    )
                except httpx.TimeoutException as exc:
                    raise TheirStackAPIError("TheirStack request timed out") from exc
                except httpx.RequestError as exc:
                    raise TheirStackAPIError("TheirStack request failed") from exc
                if response.status_code == 429:
                    raise TheirStackAPIError("TheirStack rate limit reached")
                if response.status_code in (401, 403):
                    raise TheirStackAPIError(
                        f"TheirStack authorization failed (HTTP {response.status_code})"
                    )
                if response.status_code >= 500:
                    raise TheirStackAPIError(
                        f"TheirStack server error (HTTP {response.status_code})"
                    )
                try:
                    response.raise_for_status()
                    data = response.json()
                except (httpx.HTTPStatusError, ValueError) as exc:
                    raise TheirStackAPIError(
                        "TheirStack returned a malformed response"
                    ) from exc
                batch = (
                    data.get("jobs", data.get("data", []))
                    if isinstance(data, dict)
                    else []
                )
                if not isinstance(batch, list):
                    batch = []
                jobs.extend(x for x in batch if isinstance(x, dict))
                if len(batch) < payload["limit"]:
                    break
            return jobs[: self.config.max_jobs_per_run]
        finally:
            if owned:
                await client.aclose()

    async def fetch_jobs_by_ids(self, job_ids: list[str]) -> list[dict[str, Any]]:
        """Look up stored jobs in one exact-ID batch."""
        if not self.config.api_key:
            raise TheirStackAPIError("THEIRSTACK_API_KEY is not configured")
        if not job_ids:
            return []
        owned = self.client is None
        client = self.client or httpx.AsyncClient(timeout=self.config.timeout)
        try:
            payload = {
                "job_id_or": [int(job_id) for job_id in job_ids],
                "limit": len(job_ids),
                "page": 0,
            }
            try:
                response = await client.post(
                    f"{BASE_URL}/v1/jobs/search",
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {self.config.api_key}",
                        "Accept": "application/json",
                        "Content-Type": "application/json",
                    },
                )
            except httpx.TimeoutException as exc:
                raise TheirStackAPIError("TheirStack request timed out") from exc
            except httpx.RequestError as exc:
                raise TheirStackAPIError("TheirStack request failed") from exc
            if response.status_code == 429:
                raise TheirStackAPIError("TheirStack rate limit reached")
            if response.status_code in (401, 403):
                raise TheirStackAPIError(
                    f"TheirStack authorization failed (HTTP {response.status_code})"
                )
            if response.status_code >= 500:
                raise TheirStackAPIError(
                    f"TheirStack server error (HTTP {response.status_code})"
                )
            response.raise_for_status()
            data = response.json()
            jobs = (
                data.get("jobs", data.get("data", [])) if isinstance(data, dict) else []
            )
            if not isinstance(jobs, list):
                raise TheirStackAPIError("TheirStack returned a malformed response")
            return [job for job in jobs if isinstance(job, dict)]
        except TheirStackAPIError:
            raise
        except (httpx.HTTPStatusError, ValueError) as exc:
            raise TheirStackAPIError(
                "TheirStack returned a malformed response"
            ) from exc
        finally:
            if owned:
                await client.aclose()

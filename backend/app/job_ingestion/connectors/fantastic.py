"""Async, budget-conscious client for Fantastic.jobs' global active ATS feed."""

import asyncio
import logging
import os
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)
BASE_URL = "https://data.fantastic.jobs/v1"

IT_TITLE_SEARCH = (
    "(python | java | javascript | typescript | backend | 'back end' | frontend | "
    "'front end' | 'full stack' | developer | programmer | 'software engineer' | "
    "'software developer' | 'api developer' | 'ai engineer' | 'machine learning' | "
    "'data engineer' | 'data scientist' | devops | 'cloud engineer' | aws | azure | "
    "gcp | 'qa automation' | 'test automation' | cybersecurity | 'cyber security' | "
    "'security engineer' | sre | 'site reliability' | 'database administrator' | "
    "'technical lead' | 'software architect' | 'generative ai' | llm | 'rag engineer' | "
    "'platform engineer' | 'mobile developer' | 'android developer' | 'ios developer') "
    "& !(sales | marketing | accountant | accounting | 'human resources' | "
    "'business development' | operations | 'customer support' | 'customer service' | "
    "finance | recruiter | recruitment | 'talent acquisition' | manager)"
)


class FantasticAPIError(RuntimeError):
    """A Fantastic response that should stop the current conservative sync."""


@dataclass(frozen=True)
class FantasticConfig:
    api_key: str
    time_frame: str = "24h"
    limit: int = 1000
    max_pages: int = 1
    max_jobs_per_run: int = 1000
    max_requests_per_run: int = 8
    timeout: float = 20.0
    countries: tuple[str, ...] = ("India", "United States", "Canada", "Australia")
    experience_levels: tuple[str, ...] = ("0-2", "2-5", "5-10")

    @classmethod
    def from_env(cls) -> "FantasticConfig":
        def integer(name: str, default: int, minimum: int = 1) -> int:
            try:
                return max(minimum, int(os.getenv(name, default)))
            except ValueError:
                return default

        try:
            timeout = max(1.0, float(os.getenv("FANTASTIC_TIMEOUT", "20")))
        except ValueError:
            timeout = 20.0
        return cls(
            api_key=os.getenv("FANTASTIC_JOBS_API_KEY", "").strip(),
            time_frame=os.getenv("FANTASTIC_TIME_FRAME", "24h").strip() or "24h",
            limit=1000,
            # Retained for configuration compatibility; ingestion is always one page.
            max_pages=1,
            # Retained for configuration compatibility; the scheduler owns the
            # shared accepted-job budget and fixes it at 1,000 per run.
            max_jobs_per_run=1000,
            # Retained for compatibility; the approved daily budget is fixed.
            max_requests_per_run=8,
            timeout=timeout,
            countries=("India", "United States", "Canada", "Australia"),
            experience_levels=("0-2", "2-5", "5-10"),
        )


def _jobs_from_payload(payload: Any) -> list[dict[str, Any]]:
    """Accept documented collection envelopes without accepting malformed jobs."""
    if isinstance(payload, list):
        jobs = payload
    elif isinstance(payload, dict):
        jobs = payload.get("jobs", payload.get("data", payload.get("results", [])))
    else:
        return []
    return (
        [job for job in jobs if isinstance(job, dict)] if isinstance(jobs, list) else []
    )


def _text_values(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple, set)):
        return [item for item in value if isinstance(item, str)]
    if isinstance(value, dict):
        return [item for item in value.values() if isinstance(item, str)]
    return []


def _is_indian_job(job: dict[str, Any], allowed_country: str = "India") -> bool:
    """Require exact country evidence and reject missing or conflicting locations."""
    allowed = allowed_country.casefold().strip()
    structured = job.get("locations_normalized_structured")
    if isinstance(structured, list):
        countries = {
            str(item.get("country_code") or item.get("country") or "").casefold().strip()
            for item in structured
            if isinstance(item, dict)
        }
        countries.discard("")
        return bool(countries) and countries <= {"in", "ind", allowed, "india"} and bool(
            countries & {"in", "ind", allowed, "india"}
        )

    country_values = []
    for key in ("country", "country_code", "countries", "countries_derived"):
        country_values.extend(_text_values(job.get(key)))
    normalized_countries = {value.casefold().strip() for value in country_values if value.strip()}
    if normalized_countries:
        accepted = {"in", "ind", allowed, "india"}
        return normalized_countries <= accepted and bool(normalized_countries & accepted)

    normalized_locations = []
    for key in ("locations_normalized", "location", "locations", "locations_derived", "locations_alt"):
        normalized_locations.extend(_text_values(job.get(key)))
    if not normalized_locations:
        return False
    for location in normalized_locations:
        parts = [part.strip().casefold() for part in location.split(",") if part.strip()]
        if len(parts) > 1 and parts[-1] != allowed and parts[-1] not in {"india", "in", "ind"}:
            return False
    return any(
        value.strip().casefold() in {allowed, "india", "in", "ind"}
        or value.split(",")[-1].strip().casefold() in {allowed, "india", "in", "ind"}
        for value in normalized_locations
    )


def _eligible_jobs(jobs: list[dict[str, Any]], allowed_country: str) -> list[dict[str, Any]]:
    return [job for job in jobs if _is_indian_job(job, allowed_country)]


class FantasticClient:
    def __init__(
        self,
        config: FantasticConfig | None = None,
        client: httpx.AsyncClient | None = None,
    ):
        self.config = config or FantasticConfig.from_env()
        self.client = client
        self._requests_used = 0

    async def _fetch_feed(
        self, endpoint: str, country: str | None = None
    ) -> list[dict[str, Any]]:
        if not self.config.api_key:
            raise FantasticAPIError("FANTASTIC_JOBS_API_KEY is not configured")
        owned_client = self.client is None
        client = self.client or httpx.AsyncClient(timeout=self.config.timeout)
        jobs: list[dict[str, Any]] = []
        requests_made = 0
        pages_requested = 0
        try:
            available_requests = max(
                0, self.config.max_requests_per_run - self._requests_used
            )
            # Exactly one initial request per feed-country combination. A bounded
            # 429 retry below may repeat this same request, but is not pagination.
            for page in range(min(1, available_requests)):
                remaining = self.config.max_jobs_per_run - len(jobs)
                if remaining <= 0:
                    break
                params = {
                    "time_frame": self.config.time_frame,
                    "limit": 1000,
                    "offset": 0,
                    "description_format": "text",
                    "location": country or " OR ".join(self.config.countries),
                    "ai_experience_level": ",".join(self.config.experience_levels),
                    "title_advanced": IT_TITLE_SEARCH,
                }
                logger.info(
                    "[fantastic] requesting %s page=%d request=%d",
                    endpoint,
                    page + 1,
                    page + 1,
                )
                pages_requested += 1
                try:
                    response = await client.get(
                        f"{BASE_URL}/{endpoint}",
                        params=params,
                        headers={"Authorization": f"Bearer {self.config.api_key}"},
                    )
                    requests_made += 1
                    self._requests_used += 1
                except httpx.TimeoutException as exc:
                    raise FantasticAPIError("Fantastic request timed out") from exc
                except httpx.RequestError as exc:
                    raise FantasticAPIError(f"Fantastic request failed: {exc}") from exc
                headers = {
                    key: value
                    for key, value in response.headers.items()
                    if key.lower().startswith(
                        ("x-api-", "x-rate", "rate-limit", "retry-after")
                    )
                }
                logger.info(
                    "[fantastic] response status=%d headers=%s",
                    response.status_code,
                    headers,
                )
                if response.status_code == 429:
                    # A single bounded retry respects Retry-After without burning request credits.
                    retry_after = response.headers.get("Retry-After")
                    try:
                        delay = min(float(retry_after or 0), 30.0)
                    except ValueError:
                        delay = 0
                    if (
                        delay
                        and page == 0
                        and self._requests_used < self.config.max_requests_per_run
                    ):
                        await asyncio.sleep(delay)
                        response = await client.get(
                            f"{BASE_URL}/{endpoint}",
                            params=params,
                            headers={"Authorization": f"Bearer {self.config.api_key}"},
                        )
                        requests_made += 1
                        self._requests_used += 1
                    if response.status_code == 429:
                        raise FantasticAPIError("Fantastic rate limit reached")
                if response.status_code in {401, 403}:
                    raise FantasticAPIError(
                        f"Fantastic authorization failed (HTTP {response.status_code})"
                    )
                if response.status_code >= 500:
                    raise FantasticAPIError(
                        f"Fantastic server error (HTTP {response.status_code})"
                    )
                try:
                    response.raise_for_status()
                    batch = _jobs_from_payload(response.json())
                except (httpx.HTTPStatusError, ValueError) as exc:
                    raise FantasticAPIError(
                        "Fantastic returned a malformed response"
                    ) from exc
                if country:
                    jobs.extend(_eligible_jobs(batch, country))
                else:
                    jobs.extend(batch)
                logger.info(
                    "[fantastic] fetched %d jobs (total=%d)", len(batch), len(jobs)
                )
                if len(batch) < params["limit"]:
                    break
            result = jobs[: self.config.max_jobs_per_run]
            self.last_fetch_stats = {
                "endpoint": endpoint,
                "pages_requested": pages_requested,
                "requests_made": requests_made,
                "fetched": len(result),
            }
            return result
        finally:
            if owned_client:
                await client.aclose()

    async def fetch_active_ats(self, country: str | None = None) -> list[dict[str, Any]]:
        if country:
            return await self._fetch_feed("active-ats", country)
        jobs = []
        for requested_country in self.config.countries:
            jobs.extend(await self._fetch_feed("active-ats", requested_country))
        return jobs

    async def fetch_active_job_boards(
        self, country: str | None = None
    ) -> list[dict[str, Any]]:
        if country:
            return await self._fetch_feed("active-jb", country)
        jobs = []
        for requested_country in self.config.countries:
            jobs.extend(await self._fetch_feed("active-jb", requested_country))
        return jobs

    async def fetch_expired_ats_ids(self, time_frame: str = "1d") -> list[str]:
        """Return Fantastic-confirmed expired ATS IDs for the requested window."""
        if not self.config.api_key:
            raise FantasticAPIError("FANTASTIC_JOBS_API_KEY is not configured")
        owned_client = self.client is None
        client = self.client or httpx.AsyncClient(timeout=self.config.timeout)
        try:
            response = await client.get(
                f"{BASE_URL}/expired-ats",
                params={"time_frame": time_frame},
                headers={"Authorization": f"Bearer {self.config.api_key}"},
            )
            if response.status_code == 429:
                raise FantasticAPIError("Fantastic rate limit reached")
            if response.status_code in {401, 403}:
                raise FantasticAPIError(
                    f"Fantastic authorization failed (HTTP {response.status_code})"
                )
            if response.status_code >= 500:
                raise FantasticAPIError(
                    f"Fantastic server error (HTTP {response.status_code})"
                )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, list):
                raise FantasticAPIError("Fantastic expired response was malformed")
            return [str(value).strip() for value in payload if str(value).strip()]
        except FantasticAPIError:
            raise
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            raise FantasticAPIError("Fantastic expiration request failed") from exc
        except (httpx.HTTPStatusError, ValueError) as exc:
            raise FantasticAPIError("Fantastic expired response was malformed") from exc
        finally:
            if owned_client:
                await client.aclose()

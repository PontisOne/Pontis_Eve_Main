"""Async, budget-conscious client for Fantastic.jobs' global active ATS feed."""

import asyncio
import logging
import os
import re
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)
BASE_URL = "https://data.fantastic.jobs/v1"
FANTASTIC_PER_FEED_LIMIT = 250

# Fantastic's advanced title syntax supports ``|`` OR, quoted phrases, and
# ``:*`` prefix matching. Keep one request per active feed, with a 250-job
# response limit and a shared 500-job daily acceptance budget in the scheduler.
APPROVED_TITLE_TERMS = (
    "'ai engineer' | 'machine learning engineer' | 'data scientist' | 'data analyst' | "
    "'bi specialist' | 'bi developer' | 'full stack developer' | 'software engineer' | "
    "'cloud engineer' | 'cloud architect' | devops | mlops | cybersecurity | 'info sec' | "
    "'erp consultant' | 'sap consultant' | 'oracle fusion consultant' | 'servicenow consultant' | "
    "'rpa engineer' | 'rpa developer' | 'it support technician' | 'service desk technician' | "
    "'qa engineer' | 'qa automation' | 'test automation engineer' | 'data center technician' | "
    "'commissioning manager' | 'prompt engineer' | 'ai solutions consultant' | 'ai strategist' | "
    "'ai consultant' | 'semiconductor engineer' | 'electronics design engineer' | 'product manager' | "
    "'financial analyst' | 'risk manager' | 'sales executive' | 'business development executive' | "
    "'performance marketing specialist' | 'digital marketing specialist' | 'new home sales' | "
    "'commercial real estate specialist' | 'talent acquisition specialist' | 'hr operations specialist' | "
    "'hr business partner' | 'hr generalist' | 'hr executive' | 'hr manager' | 'hr director' | chro | "
    "'customer support specialist' | 'bpo specialist' | 'supply chain operations' | 'logistics operations manager' | "
    "'delivery operations executive' | 'fleet operations executive' | 'retail supervisor' | 'restaurant supervisor' | "
    "'clinical research associate' | 'pharma qa specialist' | 'medical coder' | 'healthcare professional' | "
    "'nursing professional' | 'aged care worker' | 'disability support worker' | 'pharmacy technician' | "
    "'medical laboratory assistant' | 'nurse practitioner' | 'home health aide' | 'mental health counselor' | "
    "'behavioral therapist' | 'edtech academic counselor' | 'academic trainer' | 'secondary school teacher' | "
    "'early childhood educator' | 'educational assistant' | 'renewable energy technician' | 'skilled trade technician' | "
    "'mining technician' | 'fifo technician' | geologist | 'civil engineer' | 'structural engineer' | "
    "carpenter | plumber | electrician | welder | 'construction millwright' | 'industrial mechanic' | "
    "'long haul truck driver'"
)
IT_TITLE_SEARCH = f"({APPROVED_TITLE_TERMS})"

APPROVED_ROLE_CATEGORIES = (
    "AI / ML Engineer", "Data Scientist", "Data Analyst / BI Specialist",
    "Full-Stack Software Developer", "Cloud Engineer / Cloud Architect", "DevOps / MLOps Engineer",
    "Cybersecurity Analyst / InfoSec Specialist", "ERP / Enterprise Platform Consultant",
    "Automation / RPA Engineer", "IT Support / Service Desk Technician", "Quality Assurance (QA) & Automation Test Engineer",
    "Data Center Technician & Commissioning Manager", "Prompt Engineer / AI Solutions Consultant", "AI Consultant & Strategist",
    "Semiconductor & Electronics Design Engineer", "Product Manager", "Financial Analyst / Risk Manager",
    "Sales & Business Development Executive", "Digital & Performance Marketing Specialist",
    "New Home Sales & Commercial Real Estate Specialist", "Talent Acquisition Specialist", "HR Operations Specialist",
    "HR Generalist / HR Executive", "HR Manager", "HR Director / CHRO", "Customer Support / BPO Specialist",
    "Supply Chain & Logistics Operations Manager", "Delivery & Fleet Operations Executive", "Retail & Food Service Supervisor",
    "Clinical Research / Pharma QA Specialist", "Medical Coder / Health Tech Specialist", "Healthcare & Nursing Professionals",
    "Aged Care & Disability Support Worker", "Pharmacy Technician & Medical Laboratory Assistant",
    "Nurse Practitioner & Home Health Aide", "Mental Health Counselor & Behavioral Therapist",
    "EdTech Academic Counselor & Trainer", "Early Childhood & Secondary School Teacher",
    "Early Childhood Educator (ECE) & Educational Assistant", "Renewable Energy & Skilled Trade Technicians",
    "Mining & Resources Technician", "Civil & Structural Engineer", "Construction Trades",
    "Construction Millwright & Industrial Mechanic", "Long-Haul Transport Truck Driver",
)

# Auditable contract: each approved category names one API phrase and one
# title used by the backend/test suite.  The API phrase is deliberately
# specific; broad single words are not sufficient coverage.
APPROVED_ROLE_COVERAGE = dict(zip(APPROVED_ROLE_CATEGORIES, (
    ("'ai engineer'", "AI Engineer"), ("'data scientist'", "Data Scientist"),
    ("'bi specialist'", "BI Specialist"), ("'full stack developer'", "Full-Stack Developer"),
    ("'cloud engineer'", "Cloud Engineer"), ("mlops", "MLOps Engineer"),
    ("cybersecurity", "Cybersecurity Analyst"), ("'erp consultant'", "ERP Consultant"),
    ("'rpa engineer'", "RPA Engineer"), ("'service desk technician'", "Service Desk Technician"),
    ("'qa automation'", "QA Automation Engineer"), ("'data center technician'", "Data Center Technician"),
    ("'prompt engineer'", "Prompt Engineer"), ("'ai strategist'", "AI Strategist"),
    ("'semiconductor engineer'", "Semiconductor Engineer"), ("'product manager'", "Product Manager"),
    ("'financial analyst'", "Financial Analyst"), ("'sales executive'", "Sales Executive"),
    ("'performance marketing specialist'", "Performance Marketing Specialist"),
    ("'commercial real estate specialist'", "Commercial Real Estate Specialist"),
    ("'talent acquisition specialist'", "Talent Acquisition Specialist"),
    ("'hr operations specialist'", "HR Operations Specialist"), ("'hr generalist'", "HR Generalist"),
    ("'hr manager'", "HR Manager"), ("'hr director'", "HR Director"),
    ("'customer support specialist'", "Customer Support Specialist"),
    ("'supply chain operations'", "Supply Chain Operations Manager"),
    ("'delivery operations executive'", "Delivery Operations Executive"),
    ("'retail supervisor'", "Retail Supervisor"), ("'clinical research associate'", "Clinical Research Associate"),
    ("'medical coder'", "Medical Coder"), ("'healthcare professional'", "Healthcare Professional"),
    ("'nursing professional'", "Nursing Professional"), ("'aged care worker'", "Aged Care Worker"),
    ("'pharmacy technician'", "Pharmacy Technician"), ("'nurse practitioner'", "Nurse Practitioner"),
    ("'mental health counselor'", "Mental Health Counselor"), ("'edtech academic counselor'", "EdTech Academic Counselor"),
    ("'secondary school teacher'", "Secondary School Teacher"), ("'early childhood educator'", "Early Childhood Educator"),
    ("'renewable energy technician'", "Renewable Energy Technician"), ("'mining technician'", "Mining Technician"),
    ("'civil engineer'", "Civil Engineer"), ("carpenter", "Carpenter"),
    ("'construction millwright'", "Construction Millwright"), ("'long haul truck driver'", "Long-Haul Truck Driver"),
)))

_TITLE_RULES: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = (
    ("technology_ai_software", (re.compile(r"\b(ai|ml|machine learning)\s+(engineer|developer)|data scientist|data (analyst|analytics)|((bi|business intelligence)\s+(specialist|analyst|developer))|full[ -]?stack (software )?(developer|engineer)|software (developer|engineer)|cloud (engineer|architect)|devops|mlops|cybersecurity (analyst|engineer)|information security|(?:erp|sap|oracle fusion|servicenow) (functional )?consultant|enterprise platform consultant|(?:rpa|robotic process automation) (engineer|developer)|automation (engineer|developer)|it support (technician|engineer)?|service desk (technician|analyst)|qa (automation )?(test )?(engineer|analyst)|quality assurance (engineer|analyst)|test automation (engineer|developer)|data center (technician|commissioning manager)|commissioning manager|prompt engineer|ai solutions consultant|ai consultant|ai strategist|semiconductor (engineer|design)|electronics design engineer|salesforce developer\b", re.I),)),
    ("product_sales_marketing_business", (re.compile(r"product manager|financial analyst|risk manager|sales (executive|manager|consultant)|business development (executive|manager)|performance marketing (specialist|manager)|digital marketing (specialist|manager)|new home sales (consultant|specialist)|commercial real estate (specialist|agent)|talent acquisition (specialist|partner)|hr operations (specialist|manager)|hr (business partner|generalist|executive|manager|director)|human resources (manager|director)|chief human resources officer|\bchro\b", re.I),)),
    ("customer_support_operations", (re.compile(r"customer support (specialist|representative|agent)|bpo (specialist|executive)|supply chain (operations )?(manager|specialist)|logistics (operations )?manager|delivery operations executive|fleet operations (executive|manager)|retail supervisor|food service supervisor|restaurant supervisor|restaurant manager", re.I),)),
    ("healthcare_pharmaceuticals", (re.compile(r"clinical research (associate|specialist)|pharma(ceutical)? qa|medical coder|health tech (specialist|analyst)|healthcare professional|nursing professional|registered nurse|aged care (worker|support)|disability support worker|pharmacy technician|medical laboratory (assistant|technician)|nurse practitioner|home health aide|mental health counselor|behavioral therapist", re.I),)),
    ("education", (re.compile(r"edtech academic counselor|academic counselor|academic trainer|secondary school teacher|early childhood (teacher|educator)|ece (educator|teacher)|educational assistant", re.I),)),
    ("construction_engineering_energy_trades", (re.compile(r"renewable energy technician|renewable energy (engineer|technician)|skilled trade technician|mining technician|fifo technician|geolog(y|ist)|heavy diesel mechanic|civil (site )?engineer|structural engineer|\b(carpenter|plumber|electrician|welder)\b|construction millwright|industrial mechanic|long[- ]haul (transport )?truck driver|truck driver", re.I),)),
)

def approved_job_title_category(title: Any) -> str | None:
    """Return the approved category for a title, never inspecting description."""
    if not isinstance(title, str) or not title.strip():
        return None
    for category, patterns in _TITLE_RULES:
        if any(pattern.search(title) for pattern in patterns):
            if re.search(r"\b(marketing|sales) intern\b", title, re.I):
                return None
            return category
    return None

def is_approved_job_title(title: Any) -> bool:
    return approved_job_title_category(title) is not None


class FantasticAPIError(RuntimeError):
    """A Fantastic response that should stop the current conservative sync."""


@dataclass(frozen=True)
class FantasticConfig:
    api_key: str
    time_frame: str = "24h"
    limit: int = FANTASTIC_PER_FEED_LIMIT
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
            limit=FANTASTIC_PER_FEED_LIMIT,
            # Retained for configuration compatibility; ingestion is always one page.
            max_pages=1,
            # Retained for configuration compatibility; the scheduler owns the
            # shared accepted-job budget and fixes it at 1,000 per run.
            max_jobs_per_run=1000,
            # Retained for compatibility; the approved daily budget is fixed.
            max_requests_per_run=2,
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
            # Exactly one initial request per feed using the combined country
            # filter. A bounded 429 retry below may repeat this same request,
            # but is not pagination.
            for page in range(min(1, available_requests)):
                remaining = self.config.max_jobs_per_run - len(jobs)
                if remaining <= 0:
                    break
                params = {
                    "time_frame": self.config.time_frame,
                    "limit": FANTASTIC_PER_FEED_LIMIT,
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
        return await self._fetch_feed("active-ats", country)

    async def fetch_active_job_boards(
        self, country: str | None = None
    ) -> list[dict[str, Any]]:
        return await self._fetch_feed("active-jb", country)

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

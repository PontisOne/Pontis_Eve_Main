import httpx
import pytest

from app.job_ingestion.connectors.theirstack import (
    IT_JOB_TITLE_PATTERNS,
    NON_TECHNICAL_JOB_TITLE_PATTERNS,
    TheirStackAPIError,
    TheirStackClient,
    TheirStackConfig,
    is_it_job_title,
)


class _MockClient:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.payloads = []
        self.headers = []

    async def post(self, url, *, json, headers):
        self.payloads.append(json)
        self.headers.append(headers)
        return next(self.responses)

    async def aclose(self):
        pass


def _response(data, status_code=200):
    return httpx.Response(
        status_code,
        json=data,
        request=httpx.Request("POST", "https://api.theirstack.com/v1/jobs/search"),
    )


def _client(mock):
    return TheirStackClient(
        TheirStackConfig(api_key="secret", limit=2, max_pages=2, max_jobs_per_run=3),
        client=mock,
    )


@pytest.mark.parametrize(
    "title",
    [
        "Python Developer",
        "Backend Developer",
        "Backend Engineer",
        "Senior Backend Engineer",
        "Backend Engineer - Remote",
        "Fullstack Developer",
        "Software Engineer",
        "Java Developer",
        "AI Engineer",
        "Machine Learning Engineer",
        "Data Engineer",
        "DevOps Engineer",
        "Cloud Engineer",
        "Windows & Linux Server Administrator",
        "QA Automation Engineer",
        "LLM Engineer",
        "RAG Engineer",
        "RAG Developer",
        "Senior RAG Developer",
        "RAG Developer - Remote",
        "Support Engineer",
        "Technical Support Engineer",
        "Service Delivery Engineer",
    ],
)
def test_is_it_job_title_accepts_technical_titles(title):
    assert is_it_job_title(title)


@pytest.mark.parametrize(
    "title",
    [
        "bAcKeNd EnGiNeEr",
        "rAg DeVeLoPeR",
    ],
)
def test_is_it_job_title_is_case_insensitive_for_added_patterns(title):
    assert is_it_job_title(title)


@pytest.mark.parametrize(
    "title",
    [
        "L1 Support",
        "Deputy Manager Marine Underwriting",
        "Advocate Lawyer",
        "Retail Sales Agent",
        "Procurement & Sourcing Engineer",
        "Customer Service / Sales Executive",
        "E-Commerce Manager",
        "Senior Interior Designer",
        "Marketing Manager",
        "HR Recruiter",
        "Engineer",
        "Procurement Engineer",
        "Sales Engineer",
    ],
)
def test_is_it_job_title_rejects_non_technical_titles(title):
    assert not is_it_job_title(title)


@pytest.mark.asyncio
async def test_search_payload_filters_indian_it_jobs_and_preserves_limits():
    mock = _MockClient(
        [
            _response(
                {
                    "data": [
                        {
                            "id": 1,
                            "job_title": "Python Developer",
                            "country_code": "IN",
                        },
                        {
                            "id": 2,
                            "job_title": "Data Engineer",
                            "country_code": "IN",
                        },
                    ]
                }
            ),
            _response(
                {
                    "data": [
                        {
                            "id": 3,
                            "job_title": "Software Engineer",
                            "country_code": "IN",
                        },
                    ]
                }
            ),
        ]
    )

    jobs = await _client(mock).fetch_jobs()

    assert [job["id"] for job in jobs] == [1, 2, 3]
    assert jobs[0]["job_title"] == "Python Developer"
    assert all(job["country_code"] == "IN" for job in jobs)
    assert len(mock.payloads) == 2
    for payload in mock.payloads:
        assert payload["job_country_code_or"] == ["IN"]
        assert payload["job_title_or"] == list(IT_JOB_TITLE_PATTERNS)
        assert payload["job_title_not"] == list(NON_TECHNICAL_JOB_TITLE_PATTERNS)
    assert mock.payloads[0]["limit"] == 2
    assert mock.payloads[1]["limit"] == 1
    assert all(header["Authorization"] == "Bearer secret" for header in mock.headers)


@pytest.mark.asyncio
async def test_fetch_jobs_by_ids_does_not_apply_search_filters():
    mock = _MockClient([_response({"data": [{"id": 42}]})])

    jobs = await _client(mock).fetch_jobs_by_ids(["42"])

    assert jobs == [{"id": 42}]
    assert mock.payloads == [{"job_id_or": [42], "limit": 1, "page": 0}]


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [401, 403, 429, 500])
async def test_existing_http_error_handling_is_preserved(status_code):
    mock = _MockClient([_response({}, status_code)])

    with pytest.raises(TheirStackAPIError):
        await _client(mock).fetch_jobs()

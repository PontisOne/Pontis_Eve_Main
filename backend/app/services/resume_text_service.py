from __future__ import annotations

import io
import subprocess
from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class ResumeTextDependencies:
    pdf_reader: Callable[[Any], Any]
    max_pages: int
    http_exception: Callable[..., Exception]
    logger: Any
    llm_client: Callable[[], Any] | None = None
    model: Callable[[], str] | None = None
    prompt: Callable[[], str] | None = None
    sanitize_profile: Callable[[dict], dict] | None = None
    uuid_factory: Callable[[], Any] | None = None
    log_exception: Callable[[Exception, str], Any] | None = None
    bad_request_error: type[Exception] | None = None
    rate_limit_errors: tuple[type[Exception], ...] = ()


def extract_pdf_text(file_bytes: bytes, dependencies: ResumeTextDependencies) -> tuple[str, bool]:
    reader = dependencies.pdf_reader(io.BytesIO(file_bytes))
    if len(reader.pages) > dependencies.max_pages:
        raise dependencies.http_exception(status_code=413, detail="Resume has too many pages.")
    text = "\n".join((page.extract_text() or "") for page in reader.pages).strip()
    if len(text) >= 100:
        return text, False
    try:
        import pytesseract
        from pdf2image import convert_from_bytes

        images = convert_from_bytes(file_bytes, dpi=200)
        return "\n".join(pytesseract.image_to_string(image) for image in images).strip(), True
    except Exception as exc:
        dependencies.logger.warning("OCR fallback failed: %s", exc)
        return text, False


def extract_word_text(file_bytes: bytes, extension: str) -> str:
    if extension == ".docx":
        from docx import Document

        document = Document(io.BytesIO(file_bytes))
        parts = [paragraph.text for paragraph in document.paragraphs]
        for table in document.tables:
            parts.extend(cell.text for row in table.rows for cell in row.cells)
        return "\n".join(parts).strip()
    result = subprocess.run(
        ["antiword", "-"], input=file_bytes, capture_output=True, check=False, timeout=30
    )
    if result.returncode != 0:
        raise ValueError("Unable to read the Word document")
    return result.stdout.decode("utf-8", errors="replace").strip()


def extract_resume_text(
    file_bytes: bytes, extension: str, dependencies: ResumeTextDependencies
) -> tuple[str, bool]:
    if extension == ".pdf":
        return extract_pdf_text(file_bytes, dependencies)
    try:
        return extract_word_text(file_bytes, extension), False
    except Exception as exc:
        dependencies.logger.warning("Word resume extraction failed: %s", exc)
        return "", False


async def parse_resume_with_llm(resume_text: str, *, candidate_id: str | None = None, endpoint: str = "/api/onboarding/parse-resume", request_id: str | None = None, dependencies: ResumeTextDependencies) -> dict:
    telemetry = {"workflow": "resume_parsing", "function_name": "_parse_resume_with_llm", "candidate_id": candidate_id, "endpoint": endpoint, "request_id": request_id or str(dependencies.uuid_factory())}
    request_kwargs = {"model": dependencies.model(), "messages": [{"role": "system", "content": dependencies.prompt()}, {"role": "user", "content": resume_text[:12000]}], "temperature": 0, "response_format": {"type": "json_object"}, "_telemetry": telemetry}
    try:
        response = await dependencies.llm_client().chat.completions.create(**request_kwargs)
        return dependencies.sanitize_profile(__import__("json").loads(response.choices[0].message.content or "{}"))
    except dependencies.bad_request_error:
        request_kwargs.pop("response_format", None)
        telemetry["is_fallback"] = True
        try:
            response = await dependencies.llm_client().chat.completions.create(**request_kwargs)
            raw = __import__("re").sub(r"^```(?:json)?\s*|\s*```$", "", (response.choices[0].message.content or "{}").strip(), flags=__import__("re").IGNORECASE)
            return dependencies.sanitize_profile(__import__("json").loads(raw))
        except Exception as exc:
            dependencies.log_exception(exc, str(dependencies.uuid_factory()))
            raise dependencies.http_exception(status_code=502, detail="Resume parsing provider rejected the request.") from exc
    except (ValueError, IndexError, AttributeError) as exc:
        dependencies.logger.warning("[parse-resume] malformed Groq response: %s", type(exc).__name__)
        raise dependencies.http_exception(status_code=502, detail="Resume parsing returned an invalid response. Please retry.") from exc
    except dependencies.rate_limit_errors as exc:
        dependencies.logger.warning("[parse-resume] Groq rate limit hit: %s", exc)
        raise dependencies.http_exception(status_code=429, detail="Resume parsing is temporarily unavailable due to high demand. Please try again in a moment.") from exc

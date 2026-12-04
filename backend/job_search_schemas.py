"""Validated inputs and outputs for conversational PostgreSQL job search."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field, field_validator


class JobSearchFilters(BaseModel):
    role: str | None = Field(default=None, max_length=160)
    location: str | None = Field(default=None, max_length=160)
    workplace: str | None = Field(default=None, max_length=40)
    employment_type: str | None = Field(default=None, max_length=60)
    skills: list[str] = Field(default_factory=list, max_length=20)
    experience_min: float | None = Field(default=None, ge=0, le=80)
    experience_max: float | None = Field(default=None, ge=0, le=80)
    page: int = Field(default=1, ge=1, le=1000)
    page_size: int = Field(default=10, ge=1, le=20)

    @field_validator("skills")
    @classmethod
    def clean_skills(cls, values: list[str]) -> list[str]:
        return [value.strip()[:80] for value in values if value.strip()][:20]


class JobSearchContext(BaseModel):
    role: str | None = Field(default=None, max_length=160)
    location: str | None = Field(default=None, max_length=160)
    workplace: str | None = Field(default=None, max_length=40)
    employment_type: str | None = Field(default=None, max_length=60)
    skills: list[str] = Field(default_factory=list, max_length=20)
    experience_min: float | None = Field(default=None, ge=0, le=80)
    experience_max: float | None = Field(default=None, ge=0, le=80)


class JobSearchResult(BaseModel):
    id: UUID
    title: str
    company: str
    location: str
    workplace: str
    employment_type: str
    skills: list[Any]
    experience: str
    salary: str
    description: str
    application_url: str

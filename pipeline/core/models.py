"""Pure domain declarations, data structures, and schema contracts."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

Category = Literal[
    "Backend",
    "Distributed Systems",
    "Cloud/Infra",
    "AI/ML",
    "Security",
    "Systems",
]

SourceType = Literal["rss", "scraper"]

SeenOutcome = Literal[
    "published",
    "dropped_triage",
    "dropped_regex",
    "dropped_short",
    "failed_llm_once",
    "dropped_llm_error",
]

_HTTP_URL_RE = re.compile(r"^https?://[^\s<>\"']+$", re.IGNORECASE)
_HEX16_RE = re.compile(r"^[0-9a-f]{16}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass(frozen=True)
class FeedSource:
    """Native RSS/Atom feed definition loaded from OPML."""

    name: str
    xml_url: str
    folder: str
    is_aggregator: bool = False


@dataclass(frozen=True)
class ScraperSource:
    """Non-RSS blog scraper definition loaded from scrapers.json."""

    id: str
    name: str
    folder: str
    index_url: str
    adapter: str
    requires_js: bool
    link_selector: str
    max_entries: int = 5


@dataclass(frozen=True)
class RawCandidate:
    """Normalized candidate article discovered by a collector."""

    url: str
    url_hash: str
    title: str
    source_name: str
    source_type: SourceType
    is_aggregator: bool = False
    published_at: datetime | None = None
    discussion_url: str | None = None


@dataclass(frozen=True)
class ExtractedArticle:
    """Article candidate enriched with extracted Markdown content."""

    candidate: RawCandidate
    markdown: str
    char_count: int
    extracted_published_at: datetime | None = None


class TriageLLMOutput(BaseModel):
    """Flat structured output schema for Pass 1 Gemini triage."""

    is_technical: bool = Field(
        description="True only if the article explains engineering architecture, systems, protocols, benchmarks, or technical internals."
    )
    signal_score: int = Field(
        description="Integer score from 1 to 10 measuring engineering depth and practical value."
    )
    category: Category = Field(
        description="Primary engineering category."
    )
    reason: str = Field(
        description="Concise one-sentence rationale for the score."
    )


class SynthesisLLMOutput(BaseModel):
    """Flat structured output schema for Pass 2 Gemini architecture synthesis."""

    title: str = Field(
        description="Clear, concise engineering headline in English."
    )
    core_problem: str = Field(
        description="One to two sentences describing the concrete engineering problem or bottleneck."
    )
    architecture_mechanism: list[str] = Field(
        description="Bullet points detailing concrete mechanisms, protocols, algorithms, or architectural changes."
    )
    tradeoffs_and_metrics: list[str] = Field(
        description="Quantitative metrics or explicit trade-offs; state 'No quantitative metrics reported' if omitted."
    )
    tags: list[str] = Field(
        description="Up to 6 lowercase technical tags."
    )
    worth_reading_full: bool = Field(
        description="True if the full post contains deep code, diagrams, or nuance worth reading in full."
    )


class EditionStats(BaseModel):
    """Pipeline execution counters persisted inside each daily edition."""

    sources_polled: int = Field(ge=0)
    sources_failed: int = Field(ge=0)
    candidates_extracted: int = Field(ge=0)
    passed_triage: int = Field(ge=0)
    published_count: int = Field(ge=0)


class DigestArticle(BaseModel):
    """Published article card persisted in YYYY-MM-DD.json and consumed by Astro."""

    id: str
    url: str
    discussion_url: str | None = None
    source_name: str
    source_type: SourceType
    category: Category
    signal_score: int = Field(ge=1, le=10)
    worth_reading_full: bool
    tags: list[str]
    title: str
    core_problem: str
    architecture_mechanism: list[str]
    tradeoffs_and_metrics: list[str]

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        if not _HEX16_RE.match(value):
            raise ValueError("id must be a 16-character lowercase hex hash")
        return value

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        if not _HTTP_URL_RE.match(value):
            raise ValueError("url must use http:// or https://")
        return value

    @field_validator("discussion_url")
    @classmethod
    def _validate_discussion_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not _HTTP_URL_RE.match(value):
            raise ValueError("discussion_url must use http:// or https://")
        return value

    @field_validator("title", "core_problem", "source_name")
    @classmethod
    def _validate_non_empty_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("text field must not be empty")
        return cleaned

    @field_validator("architecture_mechanism", "tradeoffs_and_metrics")
    @classmethod
    def _validate_non_empty_list(cls, value: list[str]) -> list[str]:
        cleaned = [item.strip() for item in value if item and item.strip()]
        if not cleaned:
            raise ValueError("list must contain at least one non-empty item")
        return cleaned


class DailyEdition(BaseModel):
    """Top-level daily edition JSON contract shared between Python and Astro."""

    schema_version: Literal[1] = 1
    edition_date: str
    generated_at_utc: str
    timezone: str
    stats: EditionStats
    articles: list[DigestArticle]

    @field_validator("edition_date")
    @classmethod
    def _validate_edition_date(cls, value: str) -> str:
        if not _DATE_RE.match(value):
            raise ValueError("edition_date must match YYYY-MM-DD")
        return value


class SeenEntry(BaseModel):
    """Single entry inside data/seen_urls.json."""

    seen_at: str
    outcome: SeenOutcome
    source: str


class ScraperHealthEntry(BaseModel):
    """Single entry inside data/scraper_health.json."""

    name: str
    zero_link_streak: int = Field(ge=0)
    last_checked_utc: str


@dataclass(frozen=True)
class PipelineRunSummary:
    """Structured summary returned by the end-to-end orchestrator."""

    edition_date: str
    edition_path: str | None
    has_new_edition: bool
    sources_polled: int
    sources_failed: int
    candidates_discovered: int
    candidates_extracted: int
    passed_triage: int
    published_count: int
    degraded_scrapers: list[str]
    quota_exhausted: bool
    dry_run: bool

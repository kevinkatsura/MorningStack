"""Two-stage paced Gemini Interactions API client with Pydantic validation."""

from __future__ import annotations

import json
import os
import random
import time
from collections.abc import Callable
from typing import Any, TypeVar

from google import genai
from pydantic import BaseModel, ValidationError

from pipeline.config import PipelineConfig
from pipeline.core.models import (
    ExtractedArticle,
    SynthesisLLMOutput,
    TriageLLMOutput,
)

TModel = TypeVar("TModel", bound=BaseModel)

_UNSUPPORTED_SCHEMA_KEYS = frozenset(
    {
        "title",
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "additionalProperties",
        "$schema",
    }
)

_RPD_MARKERS = (
    "perday",
    "per_day",
    "generaterequestsperday",
    "requests_per_day",
    "rpd",
    "daily",
    "limit: 0",
)

_TRANSIENT_BACKOFF_SEC = (15.0, 35.0, 75.0)

_TRIAGE_SYSTEM_PROMPT = (
    "You are a senior principal engineer curating a daily engineering digest. "
    "Evaluate the article strictly for technical depth: system architecture, "
    "distributed systems, databases, infrastructure, performance engineering, "
    "security internals, or applied AI/ML engineering. "
    "Reject marketing fluff, hiring posts, surface-level listicles, and product announcements "
    "without technical internals. Respond only with valid JSON matching the schema."
)

_SYNTHESIS_SYSTEM_PROMPT = (
    "You are a principal systems architect writing a concise technical brief in English. "
    "Preserve exact algorithm, protocol, database, and system names. "
    "Be concrete and grounded in the provided text: never invent benchmarks or numbers. "
    "If the article omits quantitative metrics or benchmarks, explicitly include "
    "'No quantitative metrics reported' in tradeoffs_and_metrics. "
    "Respond only with valid JSON matching the schema."
)


class LLMClientError(RuntimeError):
    """Base error for Gemini curation failures."""


class DailyQuotaExhaustedError(LLMClientError):
    """Raised when Gemini free-tier daily RPD quota is exhausted."""


class MalformedLLMOutputError(LLMClientError):
    """Raised when Gemini returns invalid JSON/schema after retry."""


def _inline_and_sanitize_schema(node: Any, defs: dict[str, Any]) -> Any:
    if isinstance(node, list):
        return [_inline_and_sanitize_schema(item, defs) for item in node]
    if not isinstance(node, dict):
        return node

    if "$ref" in node and isinstance(node["$ref"], str):
        ref_name = node["$ref"].rsplit("/", 1)[-1]
        if ref_name in defs:
            return _inline_and_sanitize_schema(defs[ref_name], defs)

    cleaned: dict[str, Any] = {}
    for key, val in node.items():
        if key == "$defs" or key in _UNSUPPORTED_SCHEMA_KEYS:
            continue
        cleaned[key] = _inline_and_sanitize_schema(val, defs)
    return cleaned


def build_flat_json_schema(model_cls: type[BaseModel]) -> dict[str, Any]:
    """Build a flat JSON Schema dict compatible with Gemini Interactions API."""
    raw = model_cls.model_json_schema()
    defs = raw.get("$defs", {}) if isinstance(raw, dict) else {}
    sanitized = _inline_and_sanitize_schema(raw, defs)
    if not isinstance(sanitized, dict):
        raise TypeError("Expected dict JSON schema")
    return sanitized


class RatePacer:
    """Per-model monotonic rate limiter preventing Gemini Free Tier RPM bursts."""

    def __init__(
        self,
        min_intervals_sec: dict[str, float],
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._min_intervals = dict(min_intervals_sec)
        self._clock = clock
        self._sleep = sleep_fn
        self._last_call: dict[str, float] = {}

    def wait(self, model: str) -> float:
        """Sleep if needed to satisfy minimum interval for model; returns slept seconds."""
        interval = self._min_intervals.get(model, 0.0)
        if interval <= 0.0:
            self._last_call[model] = self._clock()
            return 0.0

        now = self._clock()
        last = self._last_call.get(model)
        slept = 0.0
        if last is not None:
            elapsed = now - last
            remaining = interval - elapsed
            if remaining > 0.0:
                self._sleep(remaining)
                slept = remaining

        self._last_call[model] = self._clock()
        return slept


def _extract_status_code(exc: Exception) -> int | None:
    for attr in ("code", "status_code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int):
            return val
    return None


def is_rpd_exhausted_error(exc: Exception) -> bool:
    """Classify a 429 error as daily RPD exhaustion vs transient RPM/TPM limit."""
    status = _extract_status_code(exc)
    if status != 429 and "429" not in str(exc):
        return False
    text = f"{exc!r} {getattr(exc, 'details', '')}".lower()
    return any(marker in text for marker in _RPD_MARKERS)


def extract_interaction_text(interaction: Any) -> str:
    """Extract text payload from a google-genai Interactions API response."""
    output_text = getattr(interaction, "output_text", None)
    if isinstance(output_text, str) and output_text.strip():
        return output_text.strip()

    for container_attr in ("outputs", "steps"):
        items = getattr(interaction, container_attr, None)
        if not isinstance(items, list):
            continue
        parts: list[str] = []
        for item in items:
            text_val = getattr(item, "text", None)
            if isinstance(text_val, str) and text_val.strip():
                parts.append(text_val.strip())
                continue
            content = getattr(item, "content", None)
            if isinstance(content, list):
                for block in content:
                    block_text = getattr(block, "text", None)
                    if isinstance(block_text, str) and block_text.strip():
                        parts.append(block_text.strip())
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"].strip())
        if parts:
            return "\n".join(parts)

    raise MalformedLLMOutputError("Empty text response from Gemini Interactions API")


class GeminiCurator:
    """Two-stage Gemini triage and synthesis client with pacing and circuit breaking."""

    def __init__(
        self,
        config: PipelineConfig,
        client: Any | None = None,
        pacer: RatePacer | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        jitter_fn: Callable[[float, float], float] = random.uniform,
    ) -> None:
        if client is None:
            api_key = os.getenv("GEMINI_API_KEY", "").strip()
            if not api_key:
                raise LLMClientError("GEMINI_API_KEY environment variable is required")
            client = genai.Client(api_key=api_key)

        self._client = client
        self._config = config
        self._sleep = sleep_fn
        self._jitter = jitter_fn
        self._pacer = pacer or RatePacer(
            {
                config.triage_model: config.triage_min_interval_sec,
                config.synthesis_model: config.synthesis_min_interval_sec,
            },
            sleep_fn=sleep_fn,
        )

    def _call_with_backoff(
        self,
        model: str,
        system_instruction: str,
        user_prompt: str,
        schema: dict[str, Any],
        temperature: float,
    ) -> str:
        max_attempts = len(_TRANSIENT_BACKOFF_SEC) + 1
        for attempt in range(max_attempts):
            self._pacer.wait(model)
            try:
                interaction = self._client.interactions.create(
                    model=model,
                    input=user_prompt,
                    system_instruction=system_instruction,
                    generation_config={"temperature": temperature},
                    response_format={
                        "type": "text",
                        "mime_type": "application/json",
                        "schema": schema,
                    },
                )
                return extract_interaction_text(interaction)
            except MalformedLLMOutputError:
                raise
            except Exception as exc:
                status = _extract_status_code(exc)
                is_rate_limit = status == 429 or "429" in str(exc) or "resource_exhausted" in str(exc).lower()
                if not is_rate_limit:
                    raise LLMClientError(f"Gemini API call failed: {exc}") from exc

                if is_rpd_exhausted_error(exc):
                    raise DailyQuotaExhaustedError(
                        "Gemini free-tier daily quota (RPD) exhausted"
                    ) from exc

                if attempt >= len(_TRANSIENT_BACKOFF_SEC):
                    raise LLMClientError(
                        f"Gemini rate-limit retries exhausted for {model}: {exc}"
                    ) from exc

                delay = _TRANSIENT_BACKOFF_SEC[attempt] + self._jitter(0.0, 3.0)
                self._sleep(delay)

        raise LLMClientError(f"Unexpected retry termination for {model}")

    def _invoke_structured(
        self,
        model: str,
        system_instruction: str,
        prompt_builder: Callable[[int], str],
        response_model: type[TModel],
        primary_max_chars: int,
        retry_max_chars: int,
    ) -> TModel:
        schema = build_flat_json_schema(response_model)
        attempts = (
            (primary_max_chars, 0.2),
            (retry_max_chars, 0.0),
        )

        last_exc: Exception | None = None
        for max_chars, temperature in attempts:
            try:
                raw_text = self._call_with_backoff(
                    model=model,
                    system_instruction=system_instruction,
                    user_prompt=prompt_builder(max_chars),
                    schema=schema,
                    temperature=temperature,
                )
                return response_model.model_validate_json(raw_text)
            except (ValidationError, json.JSONDecodeError, MalformedLLMOutputError) as exc:
                last_exc = exc
                continue

        raise MalformedLLMOutputError(
            f"Malformed structured output for {response_model.__name__}: {last_exc}"
        ) from last_exc

    def triage_article(self, article: ExtractedArticle) -> TriageLLMOutput:
        """Run Pass 1 triage on title + truncated Markdown."""

        def build_prompt(max_chars: int) -> str:
            snippet = article.markdown[:max_chars]
            return (
                f"Title: {article.candidate.title}\n"
                f"Source: {article.candidate.source_name}\n"
                f"URL: {article.candidate.url}\n\n"
                f"Article Excerpt (Markdown):\n{snippet}"
            )

        result = self._invoke_structured(
            model=self._config.triage_model,
            system_instruction=_TRIAGE_SYSTEM_PROMPT,
            prompt_builder=build_prompt,
            response_model=TriageLLMOutput,
            primary_max_chars=self._config.triage_max_chars,
            retry_max_chars=min(1800, self._config.triage_max_chars),
        )

        if result.signal_score < 1 or result.signal_score > 10:
            raise MalformedLLMOutputError(
                f"signal_score out of range [1, 10]: {result.signal_score}"
            )
        return result

    def synthesize_article(
        self,
        article: ExtractedArticle,
        triage: TriageLLMOutput,
    ) -> SynthesisLLMOutput:
        """Run Pass 2 architecture synthesis on up to 28,000 chars of Markdown."""

        def build_prompt(max_chars: int) -> str:
            body = article.markdown[:max_chars]
            return (
                f"Original Title: {article.candidate.title}\n"
                f"Source: {article.candidate.source_name}\n"
                f"Category: {triage.category}\n"
                f"URL: {article.candidate.url}\n\n"
                f"Full Article (Markdown):\n{body}"
            )

        raw = self._invoke_structured(
            model=self._config.synthesis_model,
            system_instruction=_SYNTHESIS_SYSTEM_PROMPT,
            prompt_builder=build_prompt,
            response_model=SynthesisLLMOutput,
            primary_max_chars=self._config.synthesis_max_chars,
            retry_max_chars=self._config.retry_max_chars,
        )

        title = raw.title.strip() or article.candidate.title.strip()
        core_problem = raw.core_problem.strip()
        mechanisms = [item.strip() for item in raw.architecture_mechanism if item and item.strip()]
        metrics = [item.strip() for item in raw.tradeoffs_and_metrics if item and item.strip()]

        if not title or not core_problem or not mechanisms:
            raise MalformedLLMOutputError(
                "Synthesis output missing required title, core_problem, or architecture_mechanism"
            )

        if not metrics:
            metrics = ["No quantitative metrics reported"]

        seen_tags: list[str] = []
        for tag in raw.tags:
            cleaned = tag.strip().lower()
            if cleaned and cleaned not in seen_tags:
                seen_tags.append(cleaned)
            if len(seen_tags) >= 6:
                break

        return SynthesisLLMOutput(
            title=title,
            core_problem=core_problem,
            architecture_mechanism=mechanisms,
            tradeoffs_and_metrics=metrics,
            tags=seen_tags,
            worth_reading_full=raw.worth_reading_full,
        )

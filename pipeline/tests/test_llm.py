import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from pipeline.config import load_config
from pipeline.core.dedup import compute_url_hash
from pipeline.core.llm import (
    DailyQuotaExhaustedError,
    GeminiCurator,
    RatePacer,
    build_flat_json_schema,
)
from pipeline.core.models import ExtractedArticle, RawCandidate, TriageLLMOutput

REPO_ROOT = Path(__file__).resolve().parents[2]


class FakeAPIError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def _sample_article() -> ExtractedArticle:
    url = "https://blog.cloudflare.com/example-bgp-post"
    return ExtractedArticle(
        candidate=RawCandidate(
            url=url,
            url_hash=compute_url_hash(url),
            title="Eliminating Route Leak Propagation",
            source_name="Cloudflare",
            source_type="rss",
        ),
        markdown="BGP BMP Rust eBPF " * 120,
        char_count=2160,
    )


def test_flat_json_schema_excludes_unsupported_keywords() -> None:
    schema = build_flat_json_schema(TriageLLMOutput)
    dumped = json.dumps(schema)
    assert "$defs" not in dumped
    assert "minLength" not in dumped
    assert "maxItems" not in dumped
    assert "additionalProperties" not in dumped


def test_rate_pacer_enforces_per_model_intervals() -> None:
    now = [100.0]
    sleeps: list[float] = []

    def clock() -> float:
        return now[0]

    def sleep_fn(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    pacer = RatePacer(
        {"gemini-3.5-flash-lite": 4.5, "gemini-3.8-flash": 13.0},
        clock=clock,
        sleep_fn=sleep_fn,
    )

    assert pacer.wait("gemini-3.5-flash-lite") == 0.0
    now[0] += 1.5
    assert pacer.wait("gemini-3.5-flash-lite") == pytest.approx(3.0)
    assert pacer.wait("gemini-3.8-flash") == 0.0


def test_curator_retries_malformed_json_and_defaults_empty_metrics() -> None:
    calls: list[dict] = []

    class FakeInteractions:
        def create(self, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return SimpleNamespace(output_text="{bad json")
            if len(calls) == 2:
                return SimpleNamespace(
                    output_text=json.dumps(
                        {
                            "is_technical": True,
                            "signal_score": 9,
                            "category": "Cloud/Infra",
                            "reason": "Deep BGP + Rust architecture.",
                        }
                    )
                )
            return SimpleNamespace(
                output_text=json.dumps(
                    {
                        "title": "Eliminating Route Leak Propagation",
                        "core_problem": "BGP flaps caused suboptimal convergence.",
                        "architecture_mechanism": ["Event-driven Rust BMP daemon."],
                        "tradeoffs_and_metrics": [],
                        "tags": ["BGP", "Rust", "bgp"],
                        "worth_reading_full": True,
                    }
                )
            )

    fake_client = SimpleNamespace(interactions=FakeInteractions())
    config = load_config(REPO_ROOT)
    pacer = RatePacer({}, sleep_fn=lambda _: None)
    curator = GeminiCurator(
        config=config,
        client=fake_client,
        pacer=pacer,
        sleep_fn=lambda _: None,
        jitter_fn=lambda _a, _b: 0.0,
    )

    article = _sample_article()
    triage = curator.triage_article(article)
    assert triage.signal_score == 9
    assert calls[1]["generation_config"]["temperature"] == 0.0

    synthesis = curator.synthesize_article(article, triage)
    assert synthesis.tradeoffs_and_metrics == ["No quantitative metrics reported"]
    assert synthesis.tags == ["bgp", "rust"]


def test_curator_backs_off_transient_429_and_halts_on_rpd() -> None:
    sleeps: list[float] = []
    attempts = 0

    class TransientThenRPDInteractions:
        def create(self, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise FakeAPIError(429, "429 RESOURCE_EXHAUSTED: RPM limit exceeded")
            if attempts == 2:
                return SimpleNamespace(
                    output_text=json.dumps(
                        {
                            "is_technical": True,
                            "signal_score": 8,
                            "category": "Systems",
                            "reason": "Kernel networking details.",
                        }
                    )
                )
            raise FakeAPIError(429, "429 RESOURCE_EXHAUSTED: GenerateRequestsPerDay exceeded")

    config = load_config(REPO_ROOT)
    pacer = RatePacer({}, sleep_fn=lambda _: None)
    curator = GeminiCurator(
        config=config,
        client=SimpleNamespace(interactions=TransientThenRPDInteractions()),
        pacer=pacer,
        sleep_fn=sleeps.append,
        jitter_fn=lambda _a, _b: 0.5,
    )

    article = _sample_article()
    triage = curator.triage_article(article)
    assert triage.signal_score == 8
    assert sleeps == [15.5]

    with pytest.raises(DailyQuotaExhaustedError):
        curator.triage_article(article)


def test_interactions_payload_validates_against_google_genai_sdk() -> None:
    from google.genai import interactions

    captured: list[dict] = []

    class CapturingInteractions:
        def create(self, **kwargs):
            captured.append(kwargs)
            return SimpleNamespace(
                output_text=json.dumps(
                    {
                        "is_technical": True,
                        "signal_score": 9,
                        "category": "Cloud/Infra",
                        "reason": "Concrete BGP engineering post.",
                    }
                )
            )

    config = load_config(REPO_ROOT)
    curator = GeminiCurator(
        config=config,
        client=SimpleNamespace(interactions=CapturingInteractions()),
        pacer=RatePacer({}, sleep_fn=lambda _: None),
    )
    curator.triage_article(_sample_article())

    assert len(captured) == 1
    validated = interactions.CreateModelInteraction.model_validate(captured[0])
    dumped = validated.model_dump(by_alias=True, exclude_none=True)
    assert dumped["model"] == config.triage_model
    assert dumped["response_format"]["mime_type"] == "application/json"

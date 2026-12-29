"""End-to-end daily engineering digest orchestrator."""

from __future__ import annotations

import argparse
import json
import os
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from pipeline.collectors.rss import collect_rss_candidates, parse_opml
from pipeline.collectors.scrapers import (
    collect_scraper_candidates,
    load_scraper_sources,
)
from pipeline.config import PipelineConfig, load_config
from pipeline.core.dedup import (
    ScraperHealthStore,
    SeenStore,
    atomic_write_json,
    is_noise_title,
    merge_candidates,
)
from pipeline.core.extractor import extract_article
from pipeline.core.llm import (
    DailyQuotaExhaustedError,
    GeminiCurator,
    LLMClientError,
    MalformedLLMOutputError,
)
from pipeline.core.logging import (
    get_logger,
    log_event,
    set_candidate_trace_id,
    set_worker_trace_id,
)
from pipeline.core.models import (
    DailyEdition,
    DigestArticle,
    EditionStats,
    ExtractedArticle,
    PipelineRunSummary,
    RawCandidate,
    TriageLLMOutput,
)

_LOGGER = get_logger(__name__)


def _write_github_outputs(summary: PipelineRunSummary) -> None:
    output_path = os.getenv("GITHUB_OUTPUT")
    if not output_path:
        return
    lines = [
        f"has_new_edition={'true' if summary.has_new_edition else 'false'}",
        f"edition_date={summary.edition_date}",
        f"published_count={summary.published_count}",
        f"degraded_scrapers_json={json.dumps(summary.degraded_scrapers)}",
    ]
    with Path(output_path).open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def _print_dry_run_preview(edition: DailyEdition) -> None:
    print(f"\n=== DRY RUN PREVIEW ({edition.edition_date}) ===")
    print(
        f"Sources: {edition.stats.sources_polled} polled, "
        f"{edition.stats.sources_failed} failed | "
        f"Extracted: {edition.stats.candidates_extracted} | "
        f"Passed Triage: {edition.stats.passed_triage} | "
        f"Selected: {edition.stats.published_count}\n"
    )
    for idx, article in enumerate(edition.articles, start=1):
        print(
            f"{idx}. [{article.signal_score}/10 {article.category}] {article.title}\n"
            f"   URL: {article.url}\n"
            f"   Problem: {article.core_problem}"
        )


def run_pipeline(
    config: PipelineConfig,
    dry_run: bool = False,
    edition_date_override: str | None = None,
    now_utc: datetime | None = None,
    http_client: httpx.Client | None = None,
    curator: GeminiCurator | None = None,
    browser_fetcher: Callable[[str], str] | None = None,
) -> PipelineRunSummary:
    """Execute ingestion, deduplication, extraction, LLM curation, and persistence."""
    current_utc = (now_utc or datetime.now(UTC)).astimezone(UTC)
    worker_id = uuid.uuid4().hex[:12]
    set_worker_trace_id(worker_id)
    set_candidate_trace_id(None)

    seen_store = SeenStore.load(config.seen_urls_path)
    health_store = ScraperHealthStore.load(config.scraper_health_path)

    feeds = parse_opml(config.feeds_opml_path)
    scrapers = load_scraper_sources(config.scrapers_json_path)

    owns_client = http_client is None
    if http_client is None:
        timeout = httpx.Timeout(
            connect=config.http_connect_timeout_sec,
            read=config.http_read_timeout_sec,
            write=config.http_read_timeout_sec,
            pool=config.http_connect_timeout_sec,
        )
        http_client = httpx.Client(timeout=timeout)

    try:
        rss_candidates, rss_polled, rss_failed = collect_rss_candidates(
            feeds, http_client, config, current_utc
        )
        scraper_candidates, scr_polled, scr_failed = collect_scraper_candidates(
            scrapers,
            http_client,
            config,
            current_utc,
            health_store,
            browser_fetcher=browser_fetcher,
        )

        sources_polled = rss_polled + scr_polled
        sources_failed = rss_failed + scr_failed

        merged = merge_candidates(rss_candidates + scraper_candidates)
        unseen_candidates: list[RawCandidate] = []
        for candidate in merged:
            if seen_store.is_seen(candidate.url_hash):
                continue
            if is_noise_title(candidate.title):
                seen_store.record(
                    candidate.url_hash,
                    "dropped_regex",
                    candidate.source_name,
                    current_utc,
                )
                continue
            unseen_candidates.append(candidate)

        cutoff = current_utc - timedelta(hours=config.max_age_hours)
        extracted_articles: list[ExtractedArticle] = []
        for candidate in unseen_candidates:
            article, status = extract_article(
                candidate,
                http_client,
                min_chars=config.min_content_chars,
                max_bytes=config.max_response_bytes,
            )
            if article is None:
                if status == "dropped_short":
                    seen_store.record(
                        candidate.url_hash,
                        "dropped_short",
                        candidate.source_name,
                        current_utc,
                    )
                continue

            effective_pub = candidate.published_at or article.extracted_published_at
            if effective_pub is not None and effective_pub < cutoff:
                continue

            extracted_articles.append(article)
    finally:
        if owns_client:
            http_client.close()

    active_curator = curator or GeminiCurator(config=config)
    quota_exhausted = False

    # Pass 1: Triage
    triaged: list[tuple[ExtractedArticle, TriageLLMOutput]] = []
    for article in extracted_articles:
        set_candidate_trace_id(article.candidate.url_hash)
        try:
            triage = active_curator.triage_article(article)
        except DailyQuotaExhaustedError:
            quota_exhausted = True
            log_event(_LOGGER, "warning", "gemini_rpd_exhausted", stage="triage")
            break
        except MalformedLLMOutputError as exc:
            outcome = seen_store.record_llm_failure(
                article.candidate.url_hash,
                article.candidate.source_name,
                current_utc,
            )
            log_event(
                _LOGGER,
                "warning",
                "triage_malformed",
                outcome=outcome,
                error=str(exc),
            )
            continue
        except LLMClientError as exc:
            log_event(_LOGGER, "warning", "triage_client_error", error=str(exc))
            continue

        if not triage.is_technical or triage.signal_score < config.min_signal_score:
            seen_store.record(
                article.candidate.url_hash,
                "dropped_triage",
                article.candidate.source_name,
                current_utc,
            )
            continue

        triaged.append((article, triage))

    set_candidate_trace_id(None)

    # Sort descending by signal_score, then recency, and cap to MAX_DAILY_CARDS.
    triaged.sort(
        key=lambda pair: (
            pair[1].signal_score,
            pair[0].candidate.published_at
            or pair[0].extracted_published_at
            or datetime.min.replace(tzinfo=UTC),
        ),
        reverse=True,
    )
    selected = triaged[: config.max_daily_cards]

    # Pass 2: Synthesis
    published_articles: list[DigestArticle] = []
    for article, triage in selected:
        set_candidate_trace_id(article.candidate.url_hash)
        try:
            synthesis = active_curator.synthesize_article(article, triage)
        except DailyQuotaExhaustedError:
            quota_exhausted = True
            log_event(_LOGGER, "warning", "gemini_rpd_exhausted", stage="synthesis")
            break
        except MalformedLLMOutputError as exc:
            outcome = seen_store.record_llm_failure(
                article.candidate.url_hash,
                article.candidate.source_name,
                current_utc,
            )
            log_event(
                _LOGGER,
                "warning",
                "synthesis_malformed",
                outcome=outcome,
                error=str(exc),
            )
            continue
        except LLMClientError as exc:
            log_event(_LOGGER, "warning", "synthesis_client_error", error=str(exc))
            continue

        card = DigestArticle(
            id=article.candidate.url_hash,
            url=article.candidate.url,
            discussion_url=article.candidate.discussion_url,
            source_name=article.candidate.source_name,
            source_type=article.candidate.source_type,
            category=triage.category,
            signal_score=triage.signal_score,
            worth_reading_full=synthesis.worth_reading_full,
            tags=synthesis.tags,
            title=synthesis.title,
            core_problem=synthesis.core_problem,
            architecture_mechanism=synthesis.architecture_mechanism,
            tradeoffs_and_metrics=synthesis.tradeoffs_and_metrics,
        )
        published_articles.append(card)
        seen_store.record(
            article.candidate.url_hash,
            "published",
            article.candidate.source_name,
            current_utc,
        )

    set_candidate_trace_id(None)

    edition_date = edition_date_override or (
        current_utc.astimezone(ZoneInfo(config.edition_timezone)).strftime("%Y-%m-%d")
    )
    edition = DailyEdition(
        schema_version=1,
        edition_date=edition_date,
        generated_at_utc=current_utc.isoformat(timespec="seconds").replace("+00:00", "Z"),
        timezone=config.edition_timezone,
        stats=EditionStats(
            sources_polled=sources_polled,
            sources_failed=sources_failed,
            candidates_extracted=len(extracted_articles),
            passed_triage=len(triaged),
            published_count=len(published_articles),
        ),
        articles=published_articles,
    )

    has_new_edition = len(published_articles) > 0
    edition_path: Path | None = None

    if dry_run:
        _print_dry_run_preview(edition)
    else:
        seen_store.prune(current_utc, ttl_days=config.seen_ttl_days)
        seen_store.save(config.seen_urls_path)
        health_store.save(config.scraper_health_path)
        if has_new_edition:
            edition_path = config.editions_dir / f"{edition_date}.json"
            atomic_write_json(edition_path, edition.model_dump())

    degraded = health_store.degraded_sources(config.degraded_streak_threshold)
    summary = PipelineRunSummary(
        edition_date=edition_date,
        edition_path=str(edition_path) if edition_path else None,
        has_new_edition=has_new_edition,
        sources_polled=sources_polled,
        sources_failed=sources_failed,
        candidates_discovered=len(merged),
        candidates_extracted=len(extracted_articles),
        passed_triage=len(triaged),
        published_count=len(published_articles),
        degraded_scrapers=degraded,
        quota_exhausted=quota_exhausted,
        dry_run=dry_run,
    )

    if not dry_run:
        _write_github_outputs(summary)

    log_event(
        _LOGGER,
        "info",
        "pipeline_completed",
        edition_date=summary.edition_date,
        has_new_edition=summary.has_new_edition,
        sources_polled=summary.sources_polled,
        sources_failed=summary.sources_failed,
        candidates_discovered=summary.candidates_discovered,
        candidates_extracted=summary.candidates_extracted,
        passed_triage=summary.passed_triage,
        published_count=summary.published_count,
        quota_exhausted=summary.quota_exhausted,
        dry_run=summary.dry_run,
    )
    set_worker_trace_id(None)
    return summary


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for MorningStack daily digest pipeline."""
    parser = argparse.ArgumentParser(description="Run MorningStack daily digest pipeline.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Collect and curate without modifying Git-backed state or edition files.",
    )
    parser.add_argument(
        "--date",
        dest="edition_date",
        default=None,
        help="Override edition date (YYYY-MM-DD).",
    )
    args = parser.parse_args(argv)
    config = load_config()
    run_pipeline(
        config=config,
        dry_run=args.dry_run,
        edition_date_override=args.edition_date,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Centralized configuration loader for the MorningStack pipeline."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return int(raw.strip())


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return float(raw.strip())


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class PipelineConfig:
    """Immutable runtime configuration for pipeline execution."""

    repo_root: Path
    feeds_opml_path: Path
    scrapers_json_path: Path
    seen_urls_path: Path
    scraper_health_path: Path
    editions_dir: Path

    max_age_hours: int = 48
    max_entries_per_feed: int = 6
    max_daily_cards: int = 6
    min_signal_score: int = 7
    min_content_chars: int = 900

    triage_model: str = "gemini-3.5-flash-lite"
    synthesis_model: str = "gemini-3.8-flash"
    triage_min_interval_sec: float = 4.5
    synthesis_min_interval_sec: float = 13.0
    triage_max_chars: int = 2500
    synthesis_max_chars: int = 28000
    retry_max_chars: int = 18000

    seen_ttl_days: int = 90
    edition_timezone: str = "Asia/Jakarta"
    site_title: str = "MorningStack"
    notify_on_empty: bool = False
    degraded_streak_threshold: int = 3

    http_connect_timeout_sec: float = 10.0
    http_read_timeout_sec: float = 20.0
    max_response_bytes: int = 5_000_000


def load_config(repo_root: Path | None = None) -> PipelineConfig:
    """Load pipeline configuration from environment variables and repository paths."""
    resolved_root = (
        repo_root.resolve()
        if repo_root is not None
        else Path(__file__).resolve().parent.parent
    )

    return PipelineConfig(
        repo_root=resolved_root,
        feeds_opml_path=resolved_root / "config" / "feeds.opml",
        scrapers_json_path=resolved_root / "config" / "scrapers.json",
        seen_urls_path=resolved_root / "data" / "seen_urls.json",
        scraper_health_path=resolved_root / "data" / "scraper_health.json",
        editions_dir=resolved_root / "site" / "src" / "content" / "editions",
        max_age_hours=_env_int("MAX_AGE_HOURS", 48),
        max_entries_per_feed=_env_int("MAX_ENTRIES_PER_FEED", 6),
        max_daily_cards=_env_int("MAX_DAILY_CARDS", 6),
        min_signal_score=_env_int("MIN_SIGNAL_SCORE", 7),
        min_content_chars=_env_int("MIN_CONTENT_CHARS", 900),
        triage_model=os.getenv("TRIAGE_MODEL", "gemini-3.5-flash-lite").strip()
        or "gemini-3.5-flash-lite",
        synthesis_model=os.getenv("SYNTHESIS_MODEL", "gemini-3.8-flash").strip()
        or "gemini-3.8-flash",
        triage_min_interval_sec=_env_float("TRIAGE_MIN_INTERVAL_SEC", 4.5),
        synthesis_min_interval_sec=_env_float("SYNTHESIS_MIN_INTERVAL_SEC", 13.0),
        triage_max_chars=_env_int("TRIAGE_MAX_CHARS", 2500),
        synthesis_max_chars=_env_int("SYNTHESIS_MAX_CHARS", 28000),
        retry_max_chars=_env_int("RETRY_MAX_CHARS", 18000),
        seen_ttl_days=_env_int("SEEN_TTL_DAYS", 90),
        edition_timezone=os.getenv("EDITION_TIMEZONE", "Asia/Jakarta").strip()
        or "Asia/Jakarta",
        site_title=os.getenv("SITE_TITLE", "MorningStack").strip() or "MorningStack",
        notify_on_empty=_env_bool("NOTIFY_ON_EMPTY", False),
        degraded_streak_threshold=_env_int("DEGRADED_STREAK_THRESHOLD", 3),
        http_connect_timeout_sec=_env_float("HTTP_CONNECT_TIMEOUT_SEC", 10.0),
        http_read_timeout_sec=_env_float("HTTP_READ_TIMEOUT_SEC", 20.0),
        max_response_bytes=_env_int("MAX_RESPONSE_BYTES", 5_000_000),
    )

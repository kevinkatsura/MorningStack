"""OPML feed registry parser and RSS/Atom collector."""

from __future__ import annotations

import calendar
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import feedparser
import httpx

from pipeline.config import PipelineConfig
from pipeline.core.dedup import canonicalize_url, compute_url_hash, is_safe_http_url
from pipeline.core.extractor import fetch_url_bytes
from pipeline.core.logging import get_logger, log_event
from pipeline.core.models import FeedSource, RawCandidate

_LOGGER = get_logger(__name__)


def parse_opml(path: Path) -> list[FeedSource]:
    """Parse OPML 2.0 XML into a flat list of FeedSource definitions."""
    tree = ET.parse(path)
    root = tree.getroot()
    body = root.find("body")
    if body is None:
        return []

    sources: list[FeedSource] = []

    def walk(node: ET.Element, folder_name: str) -> None:
        for child in node.findall("outline"):
            xml_url = (child.attrib.get("xmlUrl") or "").strip()
            title = (child.attrib.get("title") or child.attrib.get("text") or "").strip()
            if xml_url:
                is_agg = (
                    child.attrib.get("aggregator", "").lower() == "true"
                    or folder_name == "Daily Pulse"
                )
                sources.append(
                    FeedSource(
                        name=title or xml_url,
                        xml_url=xml_url,
                        folder=folder_name,
                        is_aggregator=is_agg,
                    )
                )
                continue

            next_folder = title or folder_name
            walk(child, next_folder)

    walk(body, "General")
    return sources


def _parse_entry_datetime(entry: Any) -> datetime | None:
    for key in ("published_parsed", "updated_parsed"):
        parsed_struct = entry.get(key)
        if parsed_struct is not None:
            try:
                timestamp = calendar.timegm(parsed_struct)
                return datetime.fromtimestamp(timestamp, tz=UTC)
            except (TypeError, ValueError, OverflowError):
                continue
    return None


def _extract_discussion_url(entry: Any, article_url: str, is_aggregator: bool) -> str | None:
    if not is_aggregator:
        return None
    comments_raw = (entry.get("comments") or "").strip()
    if not comments_raw or not is_safe_http_url(comments_raw):
        return None
    canonical_comments = canonicalize_url(comments_raw)
    if canonical_comments == article_url:
        return None
    return canonical_comments


def parse_feed_entries(
    raw_xml: bytes | str,
    source: FeedSource,
    now_utc: datetime,
    max_age_hours: int = 48,
    max_entries: int = 6,
) -> list[RawCandidate]:
    """Parse feed payload into deduplicated, age-filtered RawCandidates."""
    parsed = feedparser.parse(raw_xml)
    cutoff = now_utc.astimezone(UTC) - timedelta(hours=max_age_hours)

    discovered: list[RawCandidate] = []
    seen_hashes: set[str] = set()

    for entry in getattr(parsed, "entries", []):
        raw_link = (entry.get("link") or "").strip()
        if not is_safe_http_url(raw_link):
            continue

        published_at = _parse_entry_datetime(entry)
        if published_at is not None and published_at < cutoff:
            continue

        canonical = canonicalize_url(raw_link)
        url_hash = compute_url_hash(canonical)
        if url_hash in seen_hashes:
            continue
        seen_hashes.add(url_hash)

        title = " ".join(str(entry.get("title") or "").split()) or canonical
        discussion_url = _extract_discussion_url(entry, canonical, source.is_aggregator)

        discovered.append(
            RawCandidate(
                url=canonical,
                url_hash=url_hash,
                title=title,
                source_name=source.name,
                source_type="rss",
                is_aggregator=source.is_aggregator,
                published_at=published_at,
                discussion_url=discussion_url,
            )
        )

    discovered.sort(
        key=lambda item: item.published_at or datetime.min.replace(tzinfo=UTC),
        reverse=True,
    )
    return discovered[:max_entries]


def collect_rss_candidates(
    feeds: list[FeedSource],
    client: httpx.Client,
    config: PipelineConfig,
    now_utc: datetime,
) -> tuple[list[RawCandidate], int, int]:
    """Poll all configured RSS/Atom feeds with per-feed failure isolation."""
    all_candidates: list[RawCandidate] = []
    polled = 0
    failed = 0

    for feed in feeds:
        polled += 1
        try:
            payload = fetch_url_bytes(
                feed.xml_url,
                client,
                max_bytes=config.max_response_bytes,
            )
            entries = parse_feed_entries(
                payload,
                source=feed,
                now_utc=now_utc,
                max_age_hours=config.max_age_hours,
                max_entries=config.max_entries_per_feed,
            )
            all_candidates.extend(entries)
        except Exception as exc:  # noqa: BLE001 — isolate per-feed failures
            failed += 1
            log_event(
                _LOGGER,
                "warning",
                "rss_source_failed",
                source=feed.name,
                xml_url=feed.xml_url,
                error=str(exc),
            )

    return all_candidates, polled, failed

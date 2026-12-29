"""URL validation, canonicalization, cross-source merging, and atomic state stores."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pipeline.core.models import (
    RawCandidate,
    ScraperHealthEntry,
    SeenEntry,
    SeenOutcome,
)

_TRACKING_PARAM_EXACT = frozenset(
    {
        "fbclid",
        "gclid",
        "dclid",
        "msclkid",
        "mc_cid",
        "mc_eid",
        "ref",
        "ref_src",
        "ref_url",
        "yclid",
        "igshid",
    }
)

_BLOCKED_HOSTNAMES = frozenset({"localhost", "localhost.localdomain"})
_BLOCKED_HOST_SUFFIXES = (".local", ".internal", ".localhost", ".arpa")

_NOISE_TITLE_PATTERNS = (
    re.compile(r"\b(we['’]?re hiring|is hiring|join our team|open roles|careers at)\b", re.IGNORECASE),
    re.compile(r"\b(webinar|register now|save your spot|virtual event|join us live)\b", re.IGNORECASE),
    re.compile(r"\b(podcast episode|listen now|new episode of)\b", re.IGNORECASE),
    re.compile(r"\b(press release|announces \$?\d+[mb]|series [a-f] funding|named a leader in)\b", re.IGNORECASE),
    re.compile(r"\b(gartner magic quadrant|forrester wave)\b", re.IGNORECASE),
    re.compile(r"\b(customer spotlight|how [a-z0-9 ]+ uses our)\b", re.IGNORECASE),
)


def is_safe_http_url(url: str) -> bool:
    """Return True if URL uses http/https with a valid non-empty host."""
    if not url or not isinstance(url, str):
        return False
    stripped = url.strip()
    if any(ch.isspace() for ch in stripped):
        return False

    try:
        parsed = urlsplit(stripped)
    except ValueError:
        return False

    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    return bool(parsed.hostname)


def is_public_http_url(url: str) -> bool:
    """Return True if URL is a safe http/https URL targeting a public host."""
    if not is_safe_http_url(url):
        return False

    hostname = (urlsplit(url.strip()).hostname or "").lower().rstrip(".")
    if not hostname:
        return False
    if hostname in _BLOCKED_HOSTNAMES or hostname.endswith(_BLOCKED_HOST_SUFFIXES):
        return False

    try:
        ip_obj = ipaddress.ip_address(hostname)
    except ValueError:
        return True

    return not (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def canonicalize_url(url: str) -> str:
    """Normalize scheme/host, remove tracking params and fragments, and trim trailing slash."""
    if not is_safe_http_url(url):
        raise ValueError(f"Unsafe or invalid HTTP URL: {url!r}")

    parsed = urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    hostname = (parsed.hostname or "").lower()

    port = parsed.port
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None

    netloc = f"[{hostname}]" if ":" in hostname else hostname
    if port is not None:
        netloc = f"{netloc}:{port}"

    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")

    filtered_params: list[tuple[str, str]] = []
    for key, val in parse_qsl(parsed.query, keep_blank_values=True):
        lower_key = key.lower()
        if lower_key.startswith("utm_") or lower_key in _TRACKING_PARAM_EXACT:
            continue
        filtered_params.append((key, val))

    filtered_params.sort(key=lambda pair: (pair[0].lower(), pair[1]))
    query = urlencode(filtered_params, doseq=True)

    return urlunsplit((scheme, netloc, path, query, ""))


def compute_url_hash(url: str) -> str:
    """Compute deterministic 16-char SHA-256 hash over the canonicalized HTTPS URL."""
    canonical = canonicalize_url(url)
    parsed = urlsplit(canonical)
    normalized = urlunsplit(("https", parsed.netloc, parsed.path, parsed.query, ""))
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def merge_candidates(candidates: list[RawCandidate]) -> list[RawCandidate]:
    """Merge duplicate candidates by url_hash, attaching aggregator discussion_url to direct posts."""
    merged: dict[str, RawCandidate] = {}

    for candidate in candidates:
        existing = merged.get(candidate.url_hash)
        if existing is None:
            merged[candidate.url_hash] = candidate
            continue

        # Prefer direct blog post metadata over aggregator entries, preserving discussion link.
        if existing.is_aggregator and not candidate.is_aggregator:
            discussion_url = existing.discussion_url or candidate.discussion_url
            merged[candidate.url_hash] = RawCandidate(
                url=candidate.url,
                url_hash=candidate.url_hash,
                title=candidate.title,
                source_name=candidate.source_name,
                source_type=candidate.source_type,
                is_aggregator=False,
                published_at=candidate.published_at or existing.published_at,
                discussion_url=discussion_url,
            )
            continue

        if not existing.is_aggregator and candidate.is_aggregator:
            discussion_url = existing.discussion_url or candidate.discussion_url
            if discussion_url != existing.discussion_url:
                merged[candidate.url_hash] = RawCandidate(
                    url=existing.url,
                    url_hash=existing.url_hash,
                    title=existing.title,
                    source_name=existing.source_name,
                    source_type=existing.source_type,
                    is_aggregator=False,
                    published_at=existing.published_at or candidate.published_at,
                    discussion_url=discussion_url,
                )
            continue

        # Both are same kind: fill missing discussion_url or published_at if available.
        if existing.discussion_url is None and candidate.discussion_url is not None:
            merged[candidate.url_hash] = RawCandidate(
                url=existing.url,
                url_hash=existing.url_hash,
                title=existing.title,
                source_name=existing.source_name,
                source_type=existing.source_type,
                is_aggregator=existing.is_aggregator,
                published_at=existing.published_at or candidate.published_at,
                discussion_url=candidate.discussion_url,
            )

    return list(merged.values())


def is_noise_title(title: str) -> bool:
    """Return True if title matches obvious non-technical marketing/hiring patterns."""
    cleaned = title.strip()
    if not cleaned:
        return True
    return any(pattern.search(cleaned) for pattern in _NOISE_TITLE_PATTERNS)


def atomic_write_json(path: Path, payload: object) -> None:
    """Write JSON atomically via temp file in the target directory + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"

    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _format_utc_iso(dt: datetime) -> str:
    return (
        dt.astimezone(UTC)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _parse_utc_iso(raw: str) -> datetime | None:
    try:
        normalized = raw.replace("Z", "+00:00")
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except ValueError:
        return None


class SeenStore:
    """Persistent 90-day rolling store of processed url_hashes."""

    def __init__(self, entries: dict[str, SeenEntry] | None = None) -> None:
        self._entries: dict[str, SeenEntry] = dict(entries or {})

    @classmethod
    def load(cls, path: Path) -> SeenStore:
        """Load seen_urls.json; return empty store if file does not exist."""
        if not path.exists():
            return cls()
        raw_data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw_data, dict):
            raise TypeError(f"Expected JSON object in {path}")
        entries = {
            str(key): SeenEntry.model_validate(val)
            for key, val in raw_data.items()
        }
        return cls(entries)

    def is_seen(self, url_hash: str) -> bool:
        """Return True if url_hash is permanently or decisively processed.

        A single malformed LLM failure ('failed_llm_once') remains eligible for retry.
        """
        entry = self._entries.get(url_hash)
        if entry is None:
            return False
        return entry.outcome != "failed_llm_once"

    def record(
        self,
        url_hash: str,
        outcome: SeenOutcome,
        source: str,
        now_utc: datetime,
    ) -> None:
        """Record a terminal or retryable outcome for url_hash."""
        self._entries[url_hash] = SeenEntry(
            seen_at=_format_utc_iso(now_utc),
            outcome=outcome,
            source=source,
        )

    def record_llm_failure(
        self,
        url_hash: str,
        source: str,
        now_utc: datetime,
    ) -> SeenOutcome:
        """Implement 2-strike policy for malformed LLM responses."""
        existing = self._entries.get(url_hash)
        outcome: SeenOutcome = (
            "dropped_llm_error"
            if existing is not None and existing.outcome == "failed_llm_once"
            else "failed_llm_once"
        )
        self.record(url_hash, outcome, source, now_utc)
        return outcome

    def prune(self, now_utc: datetime, ttl_days: int = 90) -> int:
        """Remove entries older than ttl_days and return count of pruned entries."""
        cutoff = now_utc.astimezone(UTC) - timedelta(days=ttl_days)
        kept: dict[str, SeenEntry] = {}
        removed = 0

        for url_hash, entry in self._entries.items():
            seen_dt = _parse_utc_iso(entry.seen_at)
            if seen_dt is None or seen_dt < cutoff:
                removed += 1
                continue
            kept[url_hash] = entry

        self._entries = kept
        return removed

    def save(self, path: Path) -> None:
        """Atomically persist seen entries sorted by key."""
        payload = {
            key: self._entries[key].model_dump()
            for key in sorted(self._entries)
        }
        atomic_write_json(path, payload)

    def __len__(self) -> int:
        return len(self._entries)


class ScraperHealthStore:
    """Bounded per-scraper streak tracker for multi-day degradation alerts."""

    def __init__(self, entries: dict[str, ScraperHealthEntry] | None = None) -> None:
        self._entries: dict[str, ScraperHealthEntry] = dict(entries or {})

    @classmethod
    def load(cls, path: Path) -> ScraperHealthStore:
        """Load scraper_health.json; return empty store if absent."""
        if not path.exists():
            return cls()
        raw_data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw_data, dict):
            raise TypeError(f"Expected JSON object in {path}")
        entries = {
            str(key): ScraperHealthEntry.model_validate(val)
            for key, val in raw_data.items()
        }
        return cls(entries)

    def record_result(
        self,
        source_id: str,
        name: str,
        links_found: int,
        now_utc: datetime,
    ) -> int:
        """Update consecutive zero-link streak for a scraper and return new streak."""
        previous = self._entries.get(source_id)
        streak = 0 if links_found > 0 else (previous.zero_link_streak + 1 if previous else 1)

        self._entries[source_id] = ScraperHealthEntry(
            name=name,
            zero_link_streak=streak,
            last_checked_utc=_format_utc_iso(now_utc),
        )
        return streak

    def degraded_sources(self, threshold: int = 3) -> list[str]:
        """Return display names of scrapers whose zero-link streak >= threshold."""
        return [
            entry.name
            for key in sorted(self._entries)
            if (entry := self._entries[key]).zero_link_streak >= threshold
        ]

    def save(self, path: Path) -> None:
        """Atomically persist scraper health entries."""
        payload = {
            key: self._entries[key].model_dump()
            for key in sorted(self._entries)
        }
        atomic_write_json(path, payload)

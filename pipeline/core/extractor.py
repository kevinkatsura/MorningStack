"""Article HTML fetching and Trafilatura Markdown extraction."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import trafilatura

from pipeline.core.dedup import is_public_http_url
from pipeline.core.models import ExtractedArticle, RawCandidate

DEFAULT_HEADERS = {
    "User-Agent": "MorningStackBot/1.0 (+https://github.com/morningstack)",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


class BoundedFetchError(RuntimeError):
    """Raised when an HTTP fetch fails validation, network, or size limits."""


def fetch_url_bytes(
    url: str,
    client: httpx.Client,
    max_bytes: int = 5_000_000,
    retries: int = 1,
) -> bytes:
    """Fetch URL content safely with public-host SSRF check and byte ceiling."""
    if not is_public_http_url(url):
        raise BoundedFetchError(f"Blocked unsafe or non-public URL: {url}")

    last_error: Exception | None = None
    for attempt in range(retries + 1):
        try:
            with client.stream(
                "GET",
                url,
                headers=DEFAULT_HEADERS,
                follow_redirects=True,
            ) as response:
                final_url = str(response.url)
                if not is_public_http_url(final_url):
                    raise BoundedFetchError(f"Blocked redirect to non-public URL: {final_url}")

                if response.status_code >= 500 and attempt < retries:
                    continue
                response.raise_for_status()

                chunks: list[bytes] = []
                total = 0
                for chunk in response.iter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise BoundedFetchError(
                            f"Response exceeded {max_bytes} bytes for {url}"
                        )
                    chunks.append(chunk)
                return b"".join(chunks)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last_error = exc
            if attempt < retries:
                continue
            raise BoundedFetchError(f"Transport failure fetching {url}: {exc}") from exc
        except httpx.HTTPStatusError as exc:
            raise BoundedFetchError(
                f"HTTP {exc.response.status_code} fetching {url}"
            ) from exc

    raise BoundedFetchError(f"Failed fetching {url}: {last_error}")


def _parse_metadata_date(raw_date: str | None) -> datetime | None:
    if not raw_date:
        return None
    cleaned = raw_date.strip()
    if not cleaned:
        return None
    try:
        parsed = datetime.fromisoformat(cleaned)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except ValueError:
        return None


def extract_markdown(html: str, url: str) -> tuple[str | None, datetime | None]:
    """Extract clean Markdown (preserving code/tables) and optional publication date."""
    if not html or not html.strip():
        return None, None

    markdown = trafilatura.extract(
        html,
        url=url,
        output_format="markdown",
        include_tables=True,
        include_formatting=True,
        include_comments=False,
    )
    metadata = trafilatura.extract_metadata(html, default_url=url)
    published_dt = _parse_metadata_date(getattr(metadata, "date", None))

    if not markdown:
        return None, published_dt
    return markdown.strip(), published_dt


def extract_article(
    candidate: RawCandidate,
    client: httpx.Client,
    min_chars: int = 900,
    max_bytes: int = 5_000_000,
) -> tuple[ExtractedArticle | None, str]:
    """Fetch candidate HTML and extract Markdown, enforcing min_chars threshold."""
    try:
        raw_bytes = fetch_url_bytes(candidate.url, client, max_bytes=max_bytes)
    except BoundedFetchError:
        return None, "fetch_error"

    html = raw_bytes.decode("utf-8", errors="replace")
    markdown, extracted_dt = extract_markdown(html, candidate.url)
    if not markdown:
        return None, "dropped_short"

    char_count = len(markdown)
    if char_count < min_chars:
        return None, "dropped_short"

    return (
        ExtractedArticle(
            candidate=candidate,
            markdown=markdown,
            char_count=char_count,
            extracted_published_at=extracted_dt,
        ),
        "ok",
    )

"""Non-RSS engineering blog adapters with static-first + lazy Playwright fallback."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import Any, Self
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from pipeline.config import PipelineConfig
from pipeline.core.dedup import (
    ScraperHealthStore,
    canonicalize_url,
    compute_url_hash,
    is_public_http_url,
    is_safe_http_url,
)
from pipeline.core.extractor import fetch_url_bytes
from pipeline.core.logging import get_logger, log_event
from pipeline.core.models import RawCandidate, ScraperSource

_LOGGER = get_logger(__name__)

_SKIP_SLUGS = frozenset(
    {
        "blog",
        "engineering",
        "builders-library",
        "category",
        "categories",
        "tag",
        "tags",
        "page",
        "author",
        "authors",
        "rss",
        "feed",
    }
)


@dataclass(frozen=True)
class ScrapedLink:
    """Intermediate article link extracted from an index page."""

    url: str
    title: str
    published_at: datetime | None = None


def load_scraper_sources(path: Path) -> list[ScraperSource]:
    """Load non-RSS scraper source definitions from config/scrapers.json."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    sources = raw.get("sources", [])
    return [
        ScraperSource(
            id=item["id"],
            name=item["name"],
            folder=item["folder"],
            index_url=item["index_url"],
            adapter=item["adapter"],
            requires_js=bool(item.get("requires_js", False)),
            link_selector=item["link_selector"],
            max_entries=int(item.get("max_entries", 5)),
        )
        for item in sources
    ]


def _parse_iso_date(raw: str | None) -> datetime | None:
    if not raw:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2}$", cleaned):
        return datetime.strptime(cleaned, "%Y-%m-%d").replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(cleaned)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except ValueError:
        return None


def _extract_json_ld_links(soup: BeautifulSoup, base_url: str) -> dict[str, ScrapedLink]:
    results: dict[str, ScrapedLink] = {}
    for script in soup.select("script[type='application/ld+json']"):
        raw_text = script.string or script.get_text()
        if not raw_text:
            continue
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError:
            continue

        nodes: list[dict[str, Any]] = []
        stack: list[Any] = [data]
        while stack:
            curr = stack.pop()
            if isinstance(curr, list):
                stack.extend(curr)
            elif isinstance(curr, dict):
                nodes.append(curr)
                for nested_key in ("@graph", "itemListElement", "blogPost", "mainEntity"):
                    if nested_key in curr:
                        stack.append(curr[nested_key])

        for node in nodes:
            node_type = str(node.get("@type", "")).lower()
            if node_type not in {"blogposting", "article", "techarticle", "listitem"}:
                continue
            item_obj = node.get("item") if isinstance(node.get("item"), dict) else node
            raw_url = item_obj.get("url") or item_obj.get("@id")
            if not isinstance(raw_url, str):
                continue
            resolved = urljoin(base_url, raw_url.strip())
            if not is_safe_http_url(resolved):
                continue
            canonical = canonicalize_url(resolved)
            title = " ".join(
                str(item_obj.get("headline") or item_obj.get("name") or "").split()
            )
            pub_dt = _parse_iso_date(
                item_obj.get("datePublished") or item_obj.get("dateModified")
            )
            if title:
                results[canonical] = ScrapedLink(
                    url=canonical,
                    title=title,
                    published_at=pub_dt,
                )
    return results


def _is_article_subpath(url: str, index_url: str, required_prefix: str) -> bool:
    parsed = urlsplit(url)
    index_parsed = urlsplit(index_url)
    if parsed.netloc != index_parsed.netloc:
        return False

    path = parsed.path.rstrip("/")
    if not path or path == index_parsed.path.rstrip("/"):
        return False
    if required_prefix not in path:
        return False

    segments = [seg for seg in path.split("/") if seg]
    if not segments:
        return False
    last_seg = segments[-1].lower()
    if last_seg in _SKIP_SLUGS:
        return False
    return not any(
        seg in {"category", "categories", "tag", "tags", "page"}
        for seg in segments[:-1]
    )


def _extract_title_near_anchor(anchor: Any) -> str:
    heading = anchor.find(["h1", "h2", "h3", "h4"])
    if heading:
        text = " ".join(heading.get_text(" ", strip=True).split())
        if text:
            return text

    parent = anchor.parent
    if parent is not None:
        parent_heading = parent.find(["h1", "h2", "h3", "h4"])
        if parent_heading:
            text = " ".join(parent_heading.get_text(" ", strip=True).split())
            if text:
                return text

    aria = (anchor.get("aria-label") or anchor.get("title") or "").strip()
    if aria:
        return " ".join(aria.split())

    return " ".join(anchor.get_text(" ", strip=True).split())


def _extract_time_near_anchor(anchor: Any) -> datetime | None:
    time_tag = anchor.find("time")
    if time_tag is None and anchor.parent is not None:
        time_tag = anchor.parent.find("time")
    if time_tag is None and anchor.parent is not None and anchor.parent.parent is not None:
        time_tag = anchor.parent.parent.find("time")
    if time_tag is None:
        return None
    return _parse_iso_date(time_tag.get("datetime") or time_tag.get_text(strip=True))


def _extract_links_with_metadata(
    html: str,
    base_url: str,
    selector: str,
    required_prefix: str,
    max_entries: int,
) -> list[ScrapedLink]:
    if not html or not html.strip():
        return []

    soup = BeautifulSoup(html, "html.parser")
    json_ld_map = _extract_json_ld_links(soup, base_url)

    ordered: list[ScrapedLink] = []
    seen_urls: set[str] = set()

    for anchor in soup.select(selector):
        href = (anchor.get("href") or "").strip()
        if not href:
            continue
        resolved = urljoin(base_url, href)
        if not is_safe_http_url(resolved):
            continue
        canonical = canonicalize_url(resolved)
        if canonical in seen_urls:
            continue
        if not _is_article_subpath(canonical, base_url, required_prefix):
            continue

        ld_item = json_ld_map.get(canonical)
        title = ld_item.title if ld_item else _extract_title_near_anchor(anchor)
        if not title or len(title) < 4:
            continue

        pub_at = (
            ld_item.published_at
            if ld_item and ld_item.published_at
            else _extract_time_near_anchor(anchor)
        )
        seen_urls.add(canonical)
        ordered.append(ScrapedLink(url=canonical, title=title, published_at=pub_at))
        if len(ordered) >= max_entries:
            return ordered

    for canonical, ld_item in json_ld_map.items():
        if canonical in seen_urls:
            continue
        if not _is_article_subpath(canonical, base_url, required_prefix):
            continue
        seen_urls.add(canonical)
        ordered.append(ld_item)
        if len(ordered) >= max_entries:
            break

    return ordered


def parse_stripe_index(
    html: str,
    base_url: str = "https://stripe.dev/blog",
    max_entries: int = 5,
) -> list[ScrapedLink]:
    """Extract latest article links from Stripe Engineering index HTML."""
    return _extract_links_with_metadata(
        html=html,
        base_url=base_url,
        selector="a[href^='/blog/'], a[href*='stripe.dev/blog/']",
        required_prefix="/blog/",
        max_entries=max_entries,
    )


def parse_discord_index(
    html: str,
    base_url: str = "https://discord.com/category/engineering",
    max_entries: int = 5,
) -> list[ScrapedLink]:
    """Extract latest article links from Discord Engineering index HTML."""
    return _extract_links_with_metadata(
        html=html,
        base_url=base_url,
        selector="a[href*='/blog/']",
        required_prefix="/blog/",
        max_entries=max_entries,
    )


def parse_builders_library_index(
    html: str,
    base_url: str = "https://aws.amazon.com/builders-library/",
    max_entries: int = 5,
) -> list[ScrapedLink]:
    """Extract latest article links from Amazon Builders' Library index HTML."""
    return _extract_links_with_metadata(
        html=html,
        base_url=base_url,
        selector="a[href*='/builders-library/']",
        required_prefix="/builders-library/",
        max_entries=max_entries,
    )


def parse_anthropic_index(
    html: str,
    base_url: str = "https://www.anthropic.com/engineering",
    max_entries: int = 5,
) -> list[ScrapedLink]:
    """Extract latest article links from Anthropic Engineering index HTML."""
    return _extract_links_with_metadata(
        html=html,
        base_url=base_url,
        selector="a[href^='/engineering/'], a[href*='anthropic.com/engineering/']",
        required_prefix="/engineering/",
        max_entries=max_entries,
    )


_ADAPTERS: dict[str, Callable[[str, str, int], list[ScrapedLink]]] = {
    "stripe": parse_stripe_index,
    "discord": parse_discord_index,
    "builders_library": parse_builders_library_index,
    "anthropic": parse_anthropic_index,
}


class PlaywrightBrowserSession:
    """Lazy headless Chromium session launched only when JS fallback is triggered."""

    def __init__(self, timeout_ms: int = 20_000) -> None:
        self._timeout_ms = timeout_ms
        self._playwright: Any = None
        self._browser: Any = None

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._browser is not None:
            self._browser.close()
            self._browser = None
        if self._playwright is not None:
            self._playwright.stop()
            self._playwright = None

    def fetch_rendered_html(self, url: str) -> str:
        """Render url with headless Chromium and return post-hydration HTML."""
        if not is_public_http_url(url):
            raise ValueError(f"Blocked unsafe or non-public URL for Playwright: {url}")

        if self._browser is None:
            from playwright.sync_api import sync_playwright

            self._playwright = sync_playwright().start()
            self._browser = self._playwright.chromium.launch(headless=True)

        context = self._browser.new_context(
            user_agent="MorningStackBot/1.0 (+https://github.com/morningstack)"
        )
        try:
            page = context.new_page()
            page.route(
                "**/*",
                lambda route: (
                    route.abort()
                    if route.request.resource_type in {"image", "media", "font"}
                    else route.continue_()
                ),
            )
            page.goto(url, wait_until="domcontentloaded", timeout=self._timeout_ms)
            try:
                page.wait_for_load_state("networkidle", timeout=5_000)
            except Exception as exc:  # noqa: BLE001 — best-effort idle wait after domcontentloaded
                log_event(
                    _LOGGER,
                    "info",
                    "playwright_networkidle_timeout",
                    url=url,
                    error=str(exc),
                )
            return str(page.content())
        finally:
            context.close()


def _scrape_single_source(
    source: ScraperSource,
    client: httpx.Client,
    config: PipelineConfig,
    browser_fetcher: Callable[[str], str],
) -> list[ScrapedLink]:
    adapter_fn = _ADAPTERS.get(source.adapter)
    if adapter_fn is None:
        raise ValueError(f"Unsupported scraper adapter: {source.adapter}")

    limit = min(source.max_entries, config.max_entries_per_feed)
    static_links: list[ScrapedLink] = []

    try:
        raw_bytes = fetch_url_bytes(
            source.index_url,
            client,
            max_bytes=config.max_response_bytes,
        )
        static_html = raw_bytes.decode("utf-8", errors="replace")
        static_links = adapter_fn(static_html, source.index_url, limit)
    except Exception as exc:
        if not source.requires_js:
            raise
        log_event(
            _LOGGER,
            "info",
            "scraper_static_fetch_fallback",
            source=source.name,
            error=str(exc),
        )

    needs_browser = not static_links or (
        source.requires_js and all(link.published_at is None for link in static_links)
    )
    if not needs_browser:
        return static_links

    rendered_html = browser_fetcher(source.index_url)
    rendered_links = adapter_fn(rendered_html, source.index_url, limit)
    return rendered_links or static_links


def collect_scraper_candidates(
    sources: list[ScraperSource],
    client: httpx.Client,
    config: PipelineConfig,
    now_utc: datetime,
    health_store: ScraperHealthStore,
    browser_fetcher: Callable[[str], str] | None = None,
) -> tuple[list[RawCandidate], int, int]:
    """Collect candidates from non-RSS sources with static-first and Playwright fallback."""
    all_candidates: list[RawCandidate] = []
    polled = 0
    failed = 0
    cutoff = now_utc.astimezone(UTC) - timedelta(hours=config.max_age_hours)

    def run_with_fetcher(fetcher: Callable[[str], str]) -> None:
        nonlocal polled, failed
        for source in sources:
            polled += 1
            try:
                links = _scrape_single_source(source, client, config, fetcher)
                health_store.record_result(source.id, source.name, len(links), now_utc)
                if not links:
                    log_event(
                        _LOGGER,
                        "warning",
                        "scraper_zero_links",
                        source=source.name,
                        adapter=source.adapter,
                    )
                    continue

                for link in links:
                    if link.published_at is not None and link.published_at < cutoff:
                        continue
                    all_candidates.append(
                        RawCandidate(
                            url=link.url,
                            url_hash=compute_url_hash(link.url),
                            title=link.title,
                            source_name=source.name,
                            source_type="scraper",
                            is_aggregator=False,
                            published_at=link.published_at,
                            discussion_url=None,
                        )
                    )
            except Exception as exc:  # noqa: BLE001 — isolate per-scraper failures
                failed += 1
                health_store.record_result(source.id, source.name, 0, now_utc)
                log_event(
                    _LOGGER,
                    "warning",
                    "scraper_source_failed",
                    source=source.name,
                    adapter=source.adapter,
                    error=str(exc),
                )

    if browser_fetcher is not None:
        run_with_fetcher(browser_fetcher)
    else:
        with PlaywrightBrowserSession() as session:
            run_with_fetcher(session.fetch_rendered_html)

    return all_candidates, polled, failed

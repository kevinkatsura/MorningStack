from datetime import UTC, datetime
from pathlib import Path

import httpx

from pipeline.collectors.rss import parse_feed_entries, parse_opml
from pipeline.collectors.scrapers import (
    collect_scraper_candidates,
    load_scraper_sources,
    parse_anthropic_index,
    parse_builders_library_index,
    parse_discord_index,
    parse_stripe_index,
)
from pipeline.config import load_config
from pipeline.core.dedup import ScraperHealthStore, is_safe_http_url
from pipeline.core.models import FeedSource, ScraperSource

FIXTURES = Path(__file__).parent / "fixtures"
REPO_ROOT = Path(__file__).resolve().parents[2]


def test_opml_and_scrapers_configs_match_spec_counts() -> None:
    feeds = parse_opml(REPO_ROOT / "config" / "feeds.opml")
    assert len(feeds) == 21
    assert all(is_safe_http_url(feed.xml_url) for feed in feeds)
    assert sum(1 for feed in feeds if feed.is_aggregator) == 2

    scrapers = load_scraper_sources(REPO_ROOT / "config" / "scrapers.json")
    assert len(scrapers) == 4
    assert {s.adapter for s in scrapers} == {
        "stripe",
        "discord",
        "builders_library",
        "anthropic",
    }


def test_rss_parser_enforces_lookback_and_aggregator_discussion_url() -> None:
    now = datetime(2026, 12, 28, 23, 30, tzinfo=UTC)
    hn_source = FeedSource(
        name="Hacker News",
        xml_url="https://news.ycombinator.com/rss",
        folder="Daily Pulse",
        is_aggregator=True,
    )
    entries = parse_feed_entries(
        (FIXTURES / "hn_rss.xml").read_bytes(),
        source=hn_source,
        now_utc=now,
        max_age_hours=48,
        max_entries=6,
    )
    assert len(entries) == 2
    assert entries[0].url == "https://blog.cloudflare.com/example-bgp-post"
    assert entries[0].discussion_url == "https://news.ycombinator.com/item?id=12345678"


def test_all_four_scraper_adapters_parse_frozen_fixtures() -> None:
    stripe = parse_stripe_index((FIXTURES / "stripe_index.html").read_text(encoding="utf-8"))
    discord = parse_discord_index((FIXTURES / "discord_index.html").read_text(encoding="utf-8"))
    builders = parse_builders_library_index(
        (FIXTURES / "builders_library_index.html").read_text(encoding="utf-8")
    )
    anthropic = parse_anthropic_index(
        (FIXTURES / "anthropic_index.html").read_text(encoding="utf-8")
    )

    assert len(stripe) == 1
    assert stripe[0].url == "https://stripe.dev/blog/atomic-idempotency-ledger"
    assert len(discord) == 1
    assert discord[0].url == "https://discord.com/blog/how-discord-stores-trillions-of-messages"
    assert len(builders) == 1
    assert "timeouts-retries-and-backoff-with-jitter" in builders[0].url
    assert len(anthropic) == 1
    assert anthropic[0].url == "https://www.anthropic.com/engineering/building-effective-agents"


def test_scraper_playwright_fallback_triggers_only_when_needed() -> None:
    now = datetime(2026, 12, 28, 23, 30, tzinfo=UTC)
    config = load_config(REPO_ROOT)
    health = ScraperHealthStore()

    stripe_html = (FIXTURES / "stripe_index.html").read_text(encoding="utf-8")
    anthropic_html = (FIXTURES / "anthropic_index.html").read_text(encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        if "stripe.dev" in str(request.url):
            return httpx.Response(200, text=stripe_html)
        return httpx.Response(200, text="<html><body></body></html>")

    browser_calls: list[str] = []

    def fake_browser(url: str) -> str:
        browser_calls.append(url)
        return anthropic_html

    sources = [
        ScraperSource(
            id="stripe-engineering",
            name="Stripe Engineering",
            folder="Backend",
            index_url="https://stripe.dev/blog",
            adapter="stripe",
            requires_js=False,
            link_selector="a[href^='/blog/']",
            max_entries=5,
        ),
        ScraperSource(
            id="anthropic-engineering",
            name="Anthropic Engineering",
            folder="AI",
            index_url="https://www.anthropic.com/engineering",
            adapter="anthropic",
            requires_js=True,
            link_selector="a[href^='/engineering/']",
            max_entries=5,
        ),
    ]

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        candidates, polled, failed = collect_scraper_candidates(
            sources,
            client,
            config,
            now,
            health,
            browser_fetcher=fake_browser,
        )

    assert polled == 2
    assert failed == 0
    assert len(candidates) == 2
    assert browser_calls == ["https://www.anthropic.com/engineering"]

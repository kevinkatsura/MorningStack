from datetime import UTC, datetime, timedelta
from pathlib import Path

from pipeline.core.dedup import (
    ScraperHealthStore,
    SeenStore,
    canonicalize_url,
    compute_url_hash,
    is_noise_title,
    is_public_http_url,
    is_safe_http_url,
    merge_candidates,
)
from pipeline.core.models import RawCandidate


def test_canonicalize_and_hash_strip_tracking_and_trailing_slash() -> None:
    url_a = "http://blog.cloudflare.com/example-bgp-post/?utm_source=hn&ref=front#section"
    url_b = "https://BLOG.CLOUDFLARE.COM/example-bgp-post"

    assert canonicalize_url(url_a) == "http://blog.cloudflare.com/example-bgp-post"
    assert canonicalize_url(url_b) == "https://blog.cloudflare.com/example-bgp-post"
    assert compute_url_hash(url_a) == compute_url_hash(url_b)
    assert len(compute_url_hash(url_a)) == 16


def test_url_safety_blocks_xss_and_private_ssrf_targets() -> None:
    assert not is_safe_http_url("javascript:alert(1)")
    assert not is_safe_http_url("data:text/html,<script>alert(1)</script>")
    assert is_safe_http_url("https://blog.cloudflare.com/post")

    assert not is_public_http_url("http://127.0.0.1:8080/admin")
    assert not is_public_http_url("http://169.254.169.254/latest/meta-data/")
    assert not is_public_http_url("http://localhost:3000/")
    assert not is_public_http_url("https://service.internal/health")
    assert is_public_http_url("https://stripe.dev/blog")


def test_merge_candidates_attaches_discussion_url_to_direct_blog() -> None:
    shared_url = "https://blog.cloudflare.com/example-bgp-post"
    shared_hash = compute_url_hash(shared_url)
    now = datetime(2026, 12, 28, 22, 0, tzinfo=UTC)

    hn_item = RawCandidate(
        url=shared_url,
        url_hash=shared_hash,
        title="BGP Post on HN",
        source_name="Hacker News",
        source_type="rss",
        is_aggregator=True,
        published_at=now,
        discussion_url="https://news.ycombinator.com/item?id=12345678",
    )
    direct_item = RawCandidate(
        url=shared_url,
        url_hash=shared_hash,
        title="Eliminating Route Leak Propagation Across Global Anycast Edges",
        source_name="Cloudflare",
        source_type="rss",
        is_aggregator=False,
        published_at=now,
        discussion_url=None,
    )

    merged = merge_candidates([hn_item, direct_item])
    assert len(merged) == 1
    assert merged[0].source_name == "Cloudflare"
    assert merged[0].is_aggregator is False
    assert merged[0].discussion_url == "https://news.ycombinator.com/item?id=12345678"


def test_noise_title_filter() -> None:
    assert is_noise_title("We're hiring Staff Engineers!")
    assert is_noise_title("Join our live webinar on cloud observability")
    assert not is_noise_title("How ClickHouse Compresses Columnar Blocks with ZSTD")


def test_seen_store_ttl_and_two_strike_llm_retry(tmp_path: Path) -> None:
    now = datetime(2026, 12, 28, 23, 30, tzinfo=UTC)
    store = SeenStore()

    assert store.record_llm_failure("aaaa1111bbbb2222", "Cloudflare", now) == "failed_llm_once"
    assert not store.is_seen("aaaa1111bbbb2222")

    assert store.record_llm_failure("aaaa1111bbbb2222", "Cloudflare", now) == "dropped_llm_error"
    assert store.is_seen("aaaa1111bbbb2222")

    store.record("0000111122223333", "published", "Stripe", now - timedelta(days=95))
    pruned = store.prune(now, ttl_days=90)
    assert pruned == 1
    assert not store.is_seen("0000111122223333")

    path = tmp_path / "seen_urls.json"
    store.save(path)
    reloaded = SeenStore.load(path)
    assert len(reloaded) == 1
    assert reloaded.is_seen("aaaa1111bbbb2222")


def test_scraper_health_store_streak(tmp_path: Path) -> None:
    now = datetime(2026, 12, 28, 23, 30, tzinfo=UTC)
    store = ScraperHealthStore()

    for _ in range(3):
        store.record_result("discord-engineering", "Discord Engineering", 0, now)
    assert store.degraded_sources(threshold=3) == ["Discord Engineering"]

    store.record_result("discord-engineering", "Discord Engineering", 4, now)
    assert store.degraded_sources(threshold=3) == []

    path = tmp_path / "scraper_health.json"
    store.save(path)
    assert ScraperHealthStore.load(path).degraded_sources(3) == []

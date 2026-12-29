from datetime import UTC, datetime
from pathlib import Path

import httpx

from pipeline.config import PipelineConfig
from pipeline.core.dedup import SeenStore
from pipeline.core.llm import DailyQuotaExhaustedError
from pipeline.core.models import (
    DailyEdition,
    SynthesisLLMOutput,
    TriageLLMOutput,
)
from pipeline.main import run_pipeline

FIXTURES = Path(__file__).parent / "fixtures"
REPO_ROOT = Path(__file__).resolve().parents[2]


class FakeCurator:
    def __init__(self, fail_rpd_on_second: bool = False) -> None:
        self.fail_rpd_on_second = fail_rpd_on_second
        self.triage_calls = 0

    def triage_article(self, article) -> TriageLLMOutput:
        self.triage_calls += 1
        if self.fail_rpd_on_second and self.triage_calls == 2:
            raise DailyQuotaExhaustedError("RPD exhausted")
        return TriageLLMOutput(
            is_technical=True,
            signal_score=9,
            category="Cloud/Infra",
            reason="Deep systems engineering.",
        )

    def synthesize_article(self, article, triage) -> SynthesisLLMOutput:
        return SynthesisLLMOutput(
            title=article.candidate.title,
            core_problem="Transient BGP flaps degraded convergence.",
            architecture_mechanism=["Event-driven Rust BMP daemon."],
            tradeoffs_and_metrics=["Cut p99 convergence from 14.2s to 1.8s."],
            tags=["bgp", "rust"],
            worth_reading_full=True,
        )


def _isolated_config(tmp_path: Path) -> PipelineConfig:
    opml = tmp_path / "feeds.opml"
    opml.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<opml version="2.0">
  <body>
    <outline text="Daily Pulse">
      <outline type="rss" text="Hacker News" xmlUrl="https://news.ycombinator.com/rss" aggregator="true" />
    </outline>
    <outline text="Cloud">
      <outline type="rss" text="Cloudflare" xmlUrl="https://blog.cloudflare.com/rss/" />
    </outline>
  </body>
</opml>
""",
        encoding="utf-8",
    )
    scrapers = tmp_path / "scrapers.json"
    scrapers.write_text('{"version": 1, "sources": []}', encoding="utf-8")

    return PipelineConfig(
        repo_root=tmp_path,
        feeds_opml_path=opml,
        scrapers_json_path=scrapers,
        seen_urls_path=tmp_path / "data" / "seen_urls.json",
        scraper_health_path=tmp_path / "data" / "scraper_health.json",
        editions_dir=tmp_path / "editions",
    )


def test_e2e_dry_run_and_normal_run_with_wib_timezone(tmp_path: Path) -> None:
    config = _isolated_config(tmp_path)
    hn_xml = (FIXTURES / "hn_rss.xml").read_bytes()
    cf_xml = (FIXTURES / "cloudflare_rss.xml").read_bytes()
    article_html = (FIXTURES / "sample_article.html").read_text(encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "news.ycombinator.com" in url:
            return httpx.Response(200, content=hn_xml)
        if "blog.cloudflare.com/rss" in url:
            return httpx.Response(200, content=cf_xml)
        return httpx.Response(200, text=article_html)

    # 2026-12-28 23:30 UTC == 2026-12-29 06:30 WIB
    now_utc = datetime(2026, 12, 28, 23, 30, tzinfo=UTC)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        dry_summary = run_pipeline(
            config=config,
            dry_run=True,
            now_utc=now_utc,
            http_client=client,
            curator=FakeCurator(),
            browser_fetcher=lambda _: "",
        )
        assert dry_summary.edition_date == "2026-12-29"
        assert dry_summary.published_count == 1
        assert not config.seen_urls_path.exists()
        assert not (config.editions_dir / "2026-12-29.json").exists()

        live_summary = run_pipeline(
            config=config,
            dry_run=False,
            now_utc=now_utc,
            http_client=client,
            curator=FakeCurator(),
            browser_fetcher=lambda _: "",
        )

    assert live_summary.has_new_edition is True
    assert live_summary.edition_date == "2026-12-29"
    edition_file = config.editions_dir / "2026-12-29.json"
    assert edition_file.exists()

    edition = DailyEdition.model_validate_json(edition_file.read_text(encoding="utf-8"))
    assert len(edition.articles) == 1
    assert edition.articles[0].source_name == "Cloudflare"
    assert edition.articles[0].discussion_url == "https://news.ycombinator.com/item?id=12345678"

    seen = SeenStore.load(config.seen_urls_path)
    assert seen.is_seen(edition.articles[0].id)


def test_e2e_rpd_exhaustion_preserves_unprocessed_and_isolates_failed_sources(
    tmp_path: Path,
) -> None:
    config = _isolated_config(tmp_path)
    article_html = (FIXTURES / "sample_article.html").read_text(encoding="utf-8")
    two_item_rss = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Cloudflare</title>
    <item>
      <title>First Deep Technical Post</title>
      <link>https://blog.cloudflare.com/first-post</link>
      <pubDate>Mon, 28 Dec 2026 21:00:00 +0000</pubDate>
    </item>
    <item>
      <title>Second Deep Technical Post</title>
      <link>https://blog.cloudflare.com/second-post</link>
      <pubDate>Mon, 28 Dec 2026 20:00:00 +0000</pubDate>
    </item>
  </channel>
</rss>"""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "news.ycombinator.com" in url:
            return httpx.Response(500, text="upstream error")
        if "blog.cloudflare.com/rss" in url:
            return httpx.Response(200, content=two_item_rss)
        return httpx.Response(200, text=article_html)

    now_utc = datetime(2026, 12, 28, 23, 30, tzinfo=UTC)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        summary = run_pipeline(
            config=config,
            dry_run=False,
            now_utc=now_utc,
            http_client=client,
            curator=FakeCurator(fail_rpd_on_second=True),
            browser_fetcher=lambda _: "",
        )

    assert summary.sources_polled == 2
    assert summary.sources_failed == 1
    assert summary.quota_exhausted is True
    assert summary.published_count == 1

    seen = SeenStore.load(config.seen_urls_path)
    from pipeline.core.dedup import compute_url_hash

    assert seen.is_seen(compute_url_hash("https://blog.cloudflare.com/first-post"))
    assert not seen.is_seen(compute_url_hash("https://blog.cloudflare.com/second-post"))

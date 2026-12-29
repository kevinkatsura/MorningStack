from pathlib import Path

import httpx

from pipeline.core.dedup import compute_url_hash
from pipeline.core.extractor import extract_article
from pipeline.core.models import RawCandidate

FIXTURES = Path(__file__).parent / "fixtures"


def test_extractor_preserves_markdown_and_rejects_short_articles() -> None:
    sample_html = (FIXTURES / "sample_article.html").read_text(encoding="utf-8")
    short_html = (FIXTURES / "short_article.html").read_text(encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        if "short" in str(request.url):
            return httpx.Response(200, text=short_html)
        return httpx.Response(200, text=sample_html)

    long_cand = RawCandidate(
        url="https://blog.cloudflare.com/example-bgp-post",
        url_hash=compute_url_hash("https://blog.cloudflare.com/example-bgp-post"),
        title="Eliminating Route Leak Propagation",
        source_name="Cloudflare",
        source_type="rss",
    )
    short_cand = RawCandidate(
        url="https://blog.cloudflare.com/short-update",
        url_hash=compute_url_hash("https://blog.cloudflare.com/short-update"),
        title="Short Update",
        source_name="Cloudflare",
        source_type="rss",
    )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        extracted, status_long = extract_article(long_cand, client, min_chars=900)
        dropped, status_short = extract_article(short_cand, client, min_chars=900)

    assert status_long == "ok"
    assert extracted is not None
    assert "validate_prefix" in extracted.markdown
    assert "14.2s" in extracted.markdown
    assert status_short == "dropped_short"
    assert dropped is None

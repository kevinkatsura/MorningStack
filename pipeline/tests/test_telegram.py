from pathlib import Path

from pipeline.core.models import DailyEdition
from pipeline.notify.telegram import (
    format_build_failure_message,
    format_edition_message,
    format_quiet_day_message,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_telegram_formatter_escapes_html_and_respects_limit() -> None:
    edition = DailyEdition.model_validate_json(
        (REPO_ROOT / "site" / "src" / "content" / "editions" / "2026-12-29.json").read_text(
            encoding="utf-8"
        )
    )
    edition.articles[0].title = '<script>alert("xss")</script> & BGP < RPKI'

    msg = format_edition_message(
        edition=edition,
        site_base_url="https://user.github.io/MorningStack/",
        site_title="MorningStack",
        degraded_scrapers=["Discord Engineering"],
    )

    assert len(msg) <= 4096
    assert "<script>" not in msg
    assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt; &amp; BGP &lt; RPKI" in msg
    assert "https://user.github.io/MorningStack/editions/2026-12-29/" in msg
    assert "Scraper degraded (3d): Discord Engineering" in msg


def test_telegram_quiet_and_failure_formatters() -> None:
    quiet = format_quiet_day_message("2026-12-29", "MorningStack", ["Anthropic Engineering"])
    assert "No articles met the signal threshold today." in quiet
    assert "Anthropic Engineering" in quiet

    failure = format_build_failure_message(
        "2026-12-29",
        "MorningStack",
        "https://github.com/user/repo/actions/runs/123",
    )
    assert "GitHub Pages deployment failed" in failure
    assert "https://github.com/user/repo/actions/runs/123" in failure

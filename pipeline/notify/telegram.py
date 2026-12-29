"""Telegram Bot API HTML summary formatter and sender."""

from __future__ import annotations

import argparse
import html
import json
import os

import httpx

from pipeline.config import load_config
from pipeline.core.dedup import is_safe_http_url
from pipeline.core.logging import get_logger, log_event
from pipeline.core.models import DailyEdition

_LOGGER = get_logger(__name__)
_MAX_TELEGRAM_CHARS = 4096


def _build_edition_url(site_base_url: str, edition_date: str) -> str:
    cleaned = site_base_url.strip().rstrip("/")
    return f"{cleaned}/editions/{edition_date}/"


def _format_degraded_footer(degraded_scrapers: list[str] | None) -> str:
    if not degraded_scrapers:
        return ""
    joined = ", ".join(html.escape(name, quote=True) for name in degraded_scrapers)
    return f"\n\n<i>Scraper degraded (3d): {joined}</i>"


def format_edition_message(
    edition: DailyEdition,
    site_base_url: str,
    site_title: str = "MorningStack",
    degraded_scrapers: list[str] | None = None,
) -> str:
    """Format one compact HTML Telegram message under 4,096 chars."""
    safe_title = html.escape(site_title, quote=True)
    safe_date = html.escape(edition.edition_date, quote=True)
    count = len(edition.articles)

    edition_url = _build_edition_url(site_base_url, edition.edition_date)
    safe_url = html.escape(edition_url, quote=True)

    header = (
        f"<b>{safe_title} — {safe_date}</b>\n"
        f"<i>{count} technical brief{'s' if count != 1 else ''}</i>\n\n"
    )
    link_footer = f'\n\n<a href="{safe_url}">Read full edition →</a>'
    degraded_footer = _format_degraded_footer(degraded_scrapers)
    footer = f"{link_footer}{degraded_footer}"

    bullets: list[str] = []
    for article in edition.articles:
        safe_cat = html.escape(article.category, quote=True)
        safe_headline = html.escape(article.title, quote=True)
        bullets.append(
            f"• <b>[{article.signal_score}/10 {safe_cat}]</b> {safe_headline}"
        )

    body = "\n".join(bullets)
    full_message = f"{header}{body}{footer}"
    if len(full_message) <= _MAX_TELEGRAM_CHARS:
        return full_message

    # Trim bullets cleanly to stay under Telegram's 4,096-char ceiling.
    available = _MAX_TELEGRAM_CHARS - len(header) - len(footer) - 24
    trimmed_lines: list[str] = []
    used = 0
    for line in bullets:
        addition = len(line) + (1 if trimmed_lines else 0)
        if used + addition > max(0, available):
            break
        trimmed_lines.append(line)
        used += addition

    if not trimmed_lines and available > 20:
        trimmed_lines.append(bullets[0][: available - 3] + "...")

    omitted = len(bullets) - len(trimmed_lines)
    more_note = f"\n<i>+{omitted} more in edition</i>" if omitted > 0 else ""
    return f"{header}{chr(10).join(trimmed_lines)}{more_note}{footer}"[:_MAX_TELEGRAM_CHARS]


def format_quiet_day_message(
    edition_date: str,
    site_title: str = "MorningStack",
    degraded_scrapers: list[str] | None = None,
) -> str:
    """Format an optional 1-line status message when zero articles pass triage."""
    safe_title = html.escape(site_title, quote=True)
    safe_date = html.escape(edition_date, quote=True)
    footer = _format_degraded_footer(degraded_scrapers)
    return (
        f"<b>{safe_title} — {safe_date}</b>\n"
        f"No articles met the signal threshold today.{footer}"
    )[:_MAX_TELEGRAM_CHARS]


def format_build_failure_message(
    edition_date: str,
    site_title: str = "MorningStack",
    run_url: str | None = None,
) -> str:
    """Format an alert when GitHub Pages deployment fails."""
    safe_title = html.escape(site_title, quote=True)
    safe_date = html.escape(edition_date, quote=True)
    base = (
        f"<b>{safe_title} — {safe_date}</b>\n"
        f"GitHub Pages deployment failed; morning digest link was not sent."
    )
    if run_url and is_safe_http_url(run_url):
        safe_run_url = html.escape(run_url, quote=True)
        base += f'\n\n<a href="{safe_run_url}">Inspect workflow run →</a>'
    return base[:_MAX_TELEGRAM_CHARS]


def send_telegram_message(
    bot_token: str,
    chat_id: str,
    html_text: str,
    client: httpx.Client | None = None,
) -> None:
    """Send an HTML message via Telegram Bot API without logging secrets."""
    if not bot_token.strip() or not chat_id.strip():
        raise ValueError("TG_BOT_TOKEN and TG_CHAT_ID are required")

    endpoint = f"https://api.telegram.org/bot{bot_token.strip()}/sendMessage"
    payload = {
        "chat_id": chat_id.strip(),
        "text": html_text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }

    owns_client = client is None
    active_client = client or httpx.Client(timeout=15.0)
    try:
        response = active_client.post(endpoint, json=payload)
        response.raise_for_status()
        data = response.json()
        if not data.get("ok"):
            raise RuntimeError(
                f"Telegram API error: {data.get('description', 'unknown error')}"
            )
    finally:
        if owns_client:
            active_client.close()


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for Telegram notification delivery."""
    parser = argparse.ArgumentParser(description="Send MorningStack Telegram ping.")
    parser.add_argument("--edition-date", required=True, help="Edition date (YYYY-MM-DD).")
    parser.add_argument("--site-url", default="", help="Published GitHub Pages base URL.")
    parser.add_argument("--quiet-check", action="store_true", help="Handle zero-article day.")
    parser.add_argument(
        "--notify-failure",
        action="store_true",
        help="Send failure alert when Pages deployment failed.",
    )
    parser.add_argument("--run-url", default=None, help="GitHub Actions run URL.")
    parser.add_argument(
        "--degraded-json",
        default=os.getenv("DEGRADED_SCRAPERS_JSON", "[]"),
        help="JSON list of degraded scraper names.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print message without sending.")
    args = parser.parse_args(argv)

    config = load_config()
    try:
        degraded = json.loads(args.degraded_json or "[]")
        if not isinstance(degraded, list):
            degraded = []
    except json.JSONDecodeError:
        degraded = []

    message: str | None = None
    if args.notify_failure:
        message = format_build_failure_message(
            edition_date=args.edition_date,
            site_title=config.site_title,
            run_url=args.run_url,
        )
    elif args.quiet_check:
        if config.notify_on_empty:
            message = format_quiet_day_message(
                edition_date=args.edition_date,
                site_title=config.site_title,
                degraded_scrapers=[str(item) for item in degraded],
            )
        else:
            log_event(_LOGGER, "info", "telegram_quiet_day_skipped", edition_date=args.edition_date)
            return 0
    else:
        edition_path = config.editions_dir / f"{args.edition_date}.json"
        if not edition_path.exists():
            raise FileNotFoundError(f"Edition file not found: {edition_path}")
        edition = DailyEdition.model_validate_json(
            edition_path.read_text(encoding="utf-8")
        )
        site_url = args.site_url.strip() or os.getenv("SITE_URL", "https://example.github.io")
        message = format_edition_message(
            edition=edition,
            site_base_url=site_url,
            site_title=config.site_title,
            degraded_scrapers=[str(item) for item in degraded],
        )

    if args.dry_run:
        print(message)
        return 0

    bot_token = os.getenv("TG_BOT_TOKEN", "")
    chat_id = os.getenv("TG_CHAT_ID", "")
    send_telegram_message(bot_token=bot_token, chat_id=chat_id, html_text=message)
    log_event(_LOGGER, "info", "telegram_notification_sent", edition_date=args.edition_date)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

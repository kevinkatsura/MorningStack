# MorningStack

A zero-budget (`$0/mo`), Git-backed daily engineering digest platform powered by Python, Gemini Interactions API, Astro, Pagefind, GitHub Actions, GitHub Pages, and Telegram.

## Architecture

1. **Collect (`pipeline/collectors/`)**: Polls 21 RSS/Atom feeds (`config/feeds.opml`) and 4 non-RSS engineering blogs (`config/scrapers.json`, with lazy Playwright Chromium fallback).
2. **Filter & Extract (`pipeline/core/`)**: Canonicalizes URLs, merges Hacker News / Lobste.rs discussion links onto canonical blog posts, deduplicates against a 90-day rolling store (`data/seen_urls.json`), drops non-technical noise via regex, and extracts Markdown via Trafilatura (`>= 900` chars).
3. **Two-Stage Gemini Funnel (`pipeline/core/llm.py`)**:
   - Pass 1 (`gemini-3.5-flash-lite`, paced at `4.5s`): Scores signal (`1–10`) and filters `is_technical && signal_score >= 7`.
   - Pass 2 (`gemini-3.8-flash`, paced at `13.0s`): Synthesizes up to `MAX_DAILY_CARDS` (`6`) structured architecture briefs.
4. **Publish & Notify (`site/`, `pipeline/notify/telegram.py`)**: Commits `site/src/content/editions/YYYY-MM-DD.json`, builds the static Astro + Pagefind site, deploys to GitHub Pages, and sends one HTML summary message to Telegram.

## Local Development

### Python Pipeline

```bash
python3 -m venv .venv
.venv/bin/pip install -r pipeline/requirements-dev.txt

# Run linter and unit tests
.venv/bin/ruff check pipeline
.venv/bin/pytest pipeline/tests -v

# Dry-run pipeline (requires GEMINI_API_KEY)
GEMINI_API_KEY="..." .venv/bin/python -m pipeline.main --dry-run
```

If you need Playwright fallback locally:

```bash
.venv/bin/playwright install chromium
```

### Static Site (Astro + Pagefind)

```bash
cd site
npm ci
npm run check
npm run build
npm run preview
```

## GitHub Setup & Deployment

1. **Initialize a public GitHub repository** (required for unmetered GitHub Actions & free GitHub Pages):
   ```bash
   git init -b main
   git add .
   git commit -m "feat: initialize MorningStack daily engineering digest platform"
   git remote add origin https://github.com/<your-user>/<your-repo>.git
   git push -u origin main
   ```
2. **Enable GitHub Pages**:
   - Go to **Settings -> Pages -> Build and deployment -> Source** and select **GitHub Actions**.
3. **Configure Repository Secrets** (**Settings -> Secrets and variables -> Actions -> Secrets**):
   - `GEMINI_API_KEY` — Google AI Studio free-tier API key (no billing attached).
   - `TG_BOT_TOKEN` — Telegram Bot token from `@BotFather`.
   - `TG_CHAT_ID` — Target Telegram chat or channel ID.
4. **Optional Repository Variables**:
   - `SITE_TITLE` (default: `MorningStack`)
   - `MIN_SIGNAL_SCORE` (default: `7`)
   - `MAX_DAILY_CARDS` (default: `6`)
   - `NOTIFY_ON_EMPTY` (default: `false`)
5. **Run Smoke Test**:
   - Open **Actions -> Daily Digest -> Run workflow** with `dry_run: true` to verify live RSS/scraper collection and paced Gemini triage in logs without committing or sending Telegram alerts.

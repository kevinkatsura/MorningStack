# Technical Specification: Daily Engineering Digest Platform (`v1.0`)

- **Project Name:** `[TBD]`
- **Deployment Target:** Public GitHub Pages (`Astro` + `Pagefind`) + Telegram Morning Ping
- **Budget Envelope:** `$0 / month` (100% Free-Tier Stack)
- **Schedule:** Daily at **06:30 WIB** (`23:30 UTC`)
- **Language:** English

---

## 1. System Architecture & Data Flow

The platform is a **zero-server, Git-backed static publishing pipeline**. A scheduled GitHub Actions workflow executes ingestion, scraping, two-stage LLM curation, static site compilation, Pagefind indexing, GitHub Pages deployment, and a single Telegram notification—requiring no database server, VPS, or paid API.

### End-to-End Pipeline Stages

1. **Source Collection (`pipeline/collectors/`):**
   - **RSS/Atom Adapter (21 sources):** Parses `config/feeds.opml` and fetches XML via `httpx` with strict timeouts before passing raw payloads to `feedparser`.
   - **Scraper Adapter (4 non-RSS sources):** Runs dedicated index extractors for **Stripe Engineering**, **Discord Engineering**, **Amazon Builders' Library**, and **Anthropic Engineering**. Uses lightweight `httpx` + `BeautifulSoup4` / JSON-LD parsing first, falling back to **headless Playwright Chromium** only when static HTML yields zero article links or fails readability checks.
2. **Normalization, Deduplication & Pre-Filtering (`pipeline/core/dedup.py`):**
   - Strips tracking query parameters (`utm_*`, `fbclid`, `ref`), normalizes scheme/trailing slashes, and computes a 16-char SHA-256 hash (`url_hash`).
   - Filters against `data/seen_urls.json` (90-day rolling TTL) and drops regex-matched marketing/hiring titles at zero LLM cost.
   - Extracts clean article Markdown (preserving code blocks and tables) via **Trafilatura** and discards articles under 900 characters.
3. **Two-Stage Gemini LLM Funnel (`pipeline/core/llm.py`):**
   - **Pass 1 — Triage (`gemini-3.5-flash-lite`):** Evaluates title + first 2,500 chars of Markdown with a strict JSON schema, assigning `is_technical`, `signal_score` (1–10), `category`, and `reason`. Drops anything scoring below `7`.
   - **Pass 2 — Architecture Synthesis (`gemini-3.8-flash`):** Processes the top `MAX_DAILY_CARDS` (default `6`) surviving articles (up to 28,000 chars each), outputting structured problem statements, mechanisms, quantitative metrics/trade-offs, and key tags.
   - **Cross-Source Merging:** If a Hacker News / Lobste.rs entry shares the same canonical URL as a direct blog post, both merge into one card and attach the community discussion link.
4. **Git-Backed Content Persistence (`site/src/content/editions/`):**
   - Writes the day's validated edition to `site/src/content/editions/YYYY-MM-DD.json`.
   - Updates `data/seen_urls.json` and commits both files back to `main` (`[skip ci]`), preserving full historical archives in Git and keeping GitHub's 60-day cron inactivity timer permanently reset.
5. **Static Site Build & Search Indexing (`site/`):**
   - **Astro** compiles the edition JSON collection into static HTML routes (Home, Daily Editions, Category Views, Bookmarks).
   - **Pagefind** (`npx pagefind --site dist`) scans the compiled HTML post-build and emits a chunked static full-text search index into `dist/pagefind/`.
6. **Deploy & Notify:**
   - `actions/deploy-pages` publishes `site/dist` to GitHub Pages.
   - After deployment succeeds (so links are guaranteed live), `pipeline/notify/telegram.py` sends **one compact HTML summary message** to your Telegram chat with today's top headlines and a direct link to the published edition URL.

### Zero-Budget Free-Tier Stack & Quota Matrix

| Component | Service / Tool | Free-Tier Ceiling | Projected Daily Usage | Headroom |
| :--- | :--- | :--- | :--- | :--- |
| **CI/CD Compute** | GitHub Actions (Public Repo) | **Unlimited** standard Linux runner minutes; 10 GB cache per repo | ~4–6 mins/day | Unlimited |
| **Static Hosting** | GitHub Pages (Public Repo) | **1 GB** published site hard cap; **100 GB/mo** soft bandwidth; **10-min** deploy timeout | ~5–15 MB/year (text + index) | > 98% |
| **Pass 1 LLM (Triage)** | Gemini API Free Tier (`gemini-3.5-flash-lite`) | Free tier supported; **~15 RPM** rate limit; no billing fallback | 15–35 calls/day (paced at 4.5s/call) | High |
| **Pass 2 LLM (Digest)** | Gemini API Free Tier (`gemini-3.8-flash`) | Free tier supported; **~5 RPM** rate limit; 1M context window | 4–6 calls/day (paced at 13s/call) | High |
| **Full-Text Search** | Pagefind (Static WASM Index) | Open-source, zero server cost | Static chunks in `dist/pagefind/` | Unlimited |
| **Push Notification** | Telegram Bot API | Free, unlimited personal messages | 1 message/day | Unlimited |
| **Bookmarks State** | Browser `localStorage` + JSON Export/Import | Client-side, zero backend cost | ~10–100 KB per browser | Unlimited |

---

## 2. Functional & Non-Functional Requirements

### Functional Requirements

#### A. Ingestion & Scraping (`FR-ING`)
- **FR-ING-01 (25-Source Scope):** The collector shall ingest all **21 native RSS/Atom feeds** defined in `config/feeds.opml` and all **4 non-RSS blogs** via `config/scrapers.json` (Stripe Engineering, Discord Engineering, Amazon Builders' Library, Anthropic Engineering).
- **FR-ING-02 (Lookback Window):** Only articles published within the last `48 hours` (configurable via `MAX_AGE_HOURS`) and absent from `data/seen_urls.json` shall enter extraction.
- **FR-ING-03 (Per-Feed Cap):** Each source shall be capped at `6` newest entries per run (`MAX_ENTRIES_PER_FEED`) to prevent newly added or noisy feeds from exhausting free-tier Gemini RPM/RPD quotas.
- **FR-ING-04 (Playwright Fallback):** Scraper adapters shall attempt static HTML parsing first and launch Playwright Chromium only for sources flagged `requires_js: true` or when static link extraction returns zero items.

#### B. Curation & Summarization (`FR-LLM`)
- **FR-LLM-01 (Strict Structured Output):** Both Pass 1 and Pass 2 shall enforce Pydantic-generated JSON Schemas via the `google-genai` Interactions API (`response_format`), keeping schemas flat (no unsupported `minLength`/`maxItems` constraints).
- **FR-LLM-02 (Deterministic Signal Gate):** Articles require `is_technical == true` AND `signal_score >= 7` to reach Pass 2.
- **FR-LLM-03 (Grounded Metrics):** Summaries must be written in English, preserve exact algorithm/protocol names, and explicitly state `"No quantitative metrics reported"` if the article omits benchmarks.
- **FR-LLM-04 (Daily Volume Cap):** Daily editions shall sort surviving candidates descending by `signal_score` and cap publication at `MAX_DAILY_CARDS = 6`.

#### C. Astro Static Website (`FR-WEB`)
- **FR-WEB-01 (Minimal Static Reader):** Clean dark/light monochrome typography, responsive mobile-first layout, zero unnecessary client JS frameworks—shipping vanilla island scripts only for filtering, search, and bookmarks.
- **FR-WEB-02 (Daily Edition Archive):**
  - `/` — Latest edition with quick links to recent dates.
  - `/editions/` — Chronological calendar/list index of all published editions.
  - `/editions/YYYY-MM-DD/` — Permalinked daily edition view (target URL for Telegram pings).
- **FR-WEB-03 (Category & Signal-Score Filters):** Client-side controls on the home and archive views to filter cards by `category` (`Backend`, `Distributed Systems`, `Cloud/Infra`, `AI/ML`, `Security`, `Systems`) and minimum `signal_score` (`7+`, `8+`, `9+`) plus `worth_reading_full` toggle.
- **FR-WEB-04 (Pagefind Full-Text Search):** Dedicated `/search/` page and top-bar modal querying the static Pagefind index across all historical titles, core problems, mechanisms, metrics, and tags, with `data-pagefind-filter="category"` facet support.
- **FR-WEB-05 (Read-Later / Bookmarking State):**
  - One-tap **Save / Mark Read** toggle on every card persisted in `localStorage` under a versioned key (`techdigest:bookmarks:v1`).
  - Dedicated `/bookmarks/` view showing saved cards (hydrated against a lightweight `/api/cards-index.json` static manifest built at compile time).
  - **Zero-Backend Cross-Device Sync:** Export/Import buttons (copy/paste JSON or download `.json` file) so bookmarks can be moved between phone and laptop without a database.

#### D. Notification (`FR-NOT`)
- **FR-NOT-01 (Single Morning Ping):** After GitHub Pages deployment succeeds, send **one** HTML-formatted Telegram message containing the edition date, article count, bulleted `[Score/10 Category] Title` list, and a direct link to `https://<user>.github.io/<repo>/editions/YYYY-MM-DD/`.
- **FR-NOT-02 (Quiet-Day Behavior):** If zero articles pass `signal_score >= 7` on a given day, skip site rebuild and either stay silent (`NOTIFY_ON_EMPTY=false`, default) or send a 1-line status ping.

### Non-Functional Requirements

| Category | Requirement | Target / Implementation |
| :--- | :--- | :--- |
| **Cost** | Hard `$0.00/mo` budget | No billing account linked to Gemini API (hard-fail on quota exhaustion rather than charging); public GitHub repo for unmetered Actions & free Pages. |
| **Rate-Limit Safety** | Never trigger Gemini Free Tier RPM bursts | Proactive pacing: `4.5s` minimum delay between `gemini-3.5-flash-lite` calls (~13 RPM ceiling vs ~15 RPM cap) and `13.0s` between `gemini-3.8-flash` calls (~4.6 RPM ceiling vs ~5 RPM cap). |
| **Performance (CI)** | Total pipeline runtime under 10 minutes | Typical run: 3–5 min (scraping + paced LLM + Astro + Pagefind). Hard job timeout set to `15 min`; Pages deploy step under GitHub's `10 min` hard limit. |
| **Performance (Web)** | Instant mobile loading on cellular | Target Lighthouse Performance >= `95`, First Contentful Paint < `1.0s`, zero external runtime API dependencies. |
| **Storage Hygiene** | Keep repo well below 1 GB recommended limit | Store JSON digests only (no raw scraped HTML/Markdown committed); prune `seen_urls.json` past 90 days. At ~15 KB/edition, 10 years of archive is ~55 MB. |
| **Reliability** | Partial failure isolation | Failure in 1 RSS feed, 1 scraper, or 1 article never aborts the entire daily digest. |

---

## 3. Data Schemas, OPML & Storage Contracts

### A. Repository Layout

```text
tech-digest/
├── .github/workflows/
│   ├── daily-digest.yml            # Scheduled ingest + build + deploy + Telegram ping
│   └── ci-test.yml                 # PR / push unit tests, schema checks, Astro build check
├── config/
│   ├── feeds.opml                  # 21 native RSS/Atom feeds
│   └── scrapers.json               # 4 non-RSS source scraper configs
├── data/
│   └── seen_urls.json              # 90-day rolling hash store
├── pipeline/
│   ├── requirements.txt
│   ├── collectors/
│   │   ├── rss.py                  # OPML parser + httpx/feedparser collector
│   │   └── scrapers.py             # Static HTML + Playwright fallback adapters
│   ├── core/
│   │   ├── dedup.py                # URL canonicalizer + SeenStore
│   │   ├── extractor.py            # Trafilatura Markdown extractor
│   │   ├── llm.py                  # Paced Gemini Interactions API client + Pydantic models
│   │   └── models.py               # Shared domain dataclasses & JSON schemas
│   ├── notify/
│   │   └── telegram.py             # Single morning ping HTML formatter & sender
│   ├── tests/                      # Pytest unit & fixture tests
│   └── main.py                     # End-to-end orchestrator
└── site/                           # Astro + Pagefind static frontend
    ├── astro.config.mjs
    ├── package.json
    └── src/
        ├── content/
        │   ├── config.ts           # Astro Content Collection Zod schema
        │   └── editions/
        │       └── 2026-12-29.json # Generated daily edition files
        ├── components/             # DigestCard.astro, FilterBar.astro, BookmarkBtn.astro
        └── pages/
            ├── index.astro
            ├── search.astro
            ├── bookmarks.astro
            ├── api/cards-index.json.ts
            └── editions/
                ├── index.astro
                └── [date].astro
```

### B. Source Registry Contracts

#### 1. `config/feeds.opml` (All 21 Native RSS/Atom Sources)

- **Daily Pulse:** Hacker News (`https://news.ycombinator.com/rss`), Lobste.rs (`https://lobste.rs/rss`)
- **Backend & Distributed Systems:** PlanetScale (`https://planetscale.com/blog/feed.atom`), GitHub Engineering (`https://githubengineering.com/atom.xml`), Netflix TechBlog (`https://netflixtechblog.com/feed`), Uber Engineering (`https://www.uber.com/blog/engineering/rss/`), Engineering at Meta (`https://engineering.fb.com/feed/`), Dropbox Tech (`https://dropbox.tech/feed`), ClickHouse Blog (`https://clickhouse.com/blog/rss.xml`)
- **Cloud & Infrastructure:** Cloudflare (`https://blog.cloudflare.com/rss/`), Fly.io (`https://fly.io/blog/feed.xml`), Tailscale (`https://tailscale.com/blog/index.xml`), AWS Architecture (`https://aws.amazon.com/blogs/architecture/feed/`), Datadog Engineering (`https://www.datadoghq.com/blog/engineering/index.xml`)
- **AI & ML Engineering:** Hugging Face (`https://huggingface.co/blog/feed.xml`), Ahead of AI (`https://magazine.sebastianraschka.com/feed`), Interconnects (`https://www.interconnects.ai/feed`), Lil'Log (`https://lilianweng.github.io/lil-log/feed.xml`), NVIDIA Technical Blog (`https://developer.nvidia.com/blog/feed/`), Chip Huyen (`https://huyenchip.com/feed.xml`), Eugene Yan (`https://eugeneyan.com/rss/`)

#### 2. `config/scrapers.json` (4 Non-RSS Sources)

```json
{
  "version": 1,
  "sources": [
    {
      "id": "stripe-engineering",
      "name": "Stripe Engineering",
      "folder": "Backend & Distributed Systems",
      "index_url": "https://stripe.dev/blog",
      "adapter": "stripe",
      "requires_js": false,
      "link_selector": "a[href^='/blog/']",
      "max_entries": 5
    },
    {
      "id": "discord-engineering",
      "name": "Discord Engineering",
      "folder": "Backend & Distributed Systems",
      "index_url": "https://discord.com/category/engineering",
      "adapter": "discord",
      "requires_js": true,
      "link_selector": "a[href*='/blog/']",
      "max_entries": 5
    },
    {
      "id": "amazon-builders-library",
      "name": "Amazon Builders' Library",
      "folder": "Backend & Distributed Systems",
      "index_url": "https://aws.amazon.com/builders-library/",
      "adapter": "builders_library",
      "requires_js": true,
      "link_selector": "a[href*='/builders-library/']",
      "max_entries": 5
    },
    {
      "id": "anthropic-engineering",
      "name": "Anthropic Engineering",
      "folder": "AI & ML Engineering",
      "index_url": "https://www.anthropic.com/engineering",
      "adapter": "anthropic",
      "requires_js": true,
      "link_selector": "a[href^='/engineering/']",
      "max_entries": 5
    }
  ]
}
```

### C. Edition Data Contract (`site/src/content/editions/YYYY-MM-DD.json`)

Shared between Python (`Pydantic` writer) and Astro (`Zod` Content Collections reader). Any contract drift fails the Astro build before deployment.

```json
{
  "schema_version": 1,
  "edition_date": "2026-12-29",
  "generated_at_utc": "2026-12-28T23:34:12Z",
  "timezone": "Asia/Jakarta",
  "stats": {
    "sources_polled": 25,
    "sources_failed": 0,
    "candidates_extracted": 28,
    "passed_triage": 5,
    "published_count": 5
  },
  "articles": [
    {
      "id": "9f82a1c4d7e30b12",
      "url": "https://blog.cloudflare.com/example-bgp-post",
      "discussion_url": "https://news.ycombinator.com/item?id=12345678",
      "source_name": "The Cloudflare Blog",
      "source_type": "rss",
      "category": "Cloud/Infra",
      "signal_score": 9,
      "worth_reading_full": true,
      "tags": ["bgp", "rust", "networking", "post-mortem"],
      "title": "Eliminating Route Leak Propagation Across Global Anycast Edges",
      "core_problem": "Transient BGP session flaps caused suboptimal route convergence across regional transit providers under peak load.",
      "architecture_mechanism": [
        "Replaced periodic route-table polling with an event-driven Rust daemon consuming BGP BMP streams.",
        "Added deterministic prefix-origin RPKI validation before advertising changes to upstream peers.",
        "Isolated control-plane recalculation from the eBPF data-plane forwarding path."
      ],
      "tradeoffs_and_metrics": [
        "Cut median global convergence time from 14.2s to 1.8s at p99.",
        "Increased control-plane memory footprint by ~180 MB per edge node to retain shadow RIB snapshots."
      ]
    }
  ]
}
```

### D. State & Client Storage Contracts

1. **`data/seen_urls.json`** (Git-persisted, pruned at 90 days):
   ```json
   {
     "9f82a1c4d7e30b12": {
       "seen_at": "2026-12-28T23:33:10Z",
       "outcome": "published",
       "source": "The Cloudflare Blog"
     }
   }
   ```
   *(Storing `outcome` as `"published" | "dropped_triage" | "dropped_regex" | "dropped_short"` lets you inspect filter precision without committing a separate unbounded audit log to a public repo.)*

2. **Browser Bookmarks (`localStorage["techdigest:bookmarks:v1"]`):**
   ```json
   {
     "version": 1,
     "updated_at": "2026-12-29T00:15:00Z",
     "items": {
       "9f82a1c4d7e30b12": {
         "edition_date": "2026-12-29",
         "saved_at": "2026-12-29T00:15:00Z",
         "read": false
       }
     }
   }
   ```

3. **Astro Content Collection Schema (`site/src/content/config.ts`):**
   Validates `schema_version`, `edition_date` (`^\d{4}-\d{2}-\d{2}$`), `category` enum, `signal_score` (`z.number().int().min(1).max(10)`), and non-empty `architecture_mechanism` arrays at build time.

---

## 4. CI/CD, Deployment & Security Specification

### A. GitHub Actions Workflow Topology (`daily-digest.yml`)

Split into **three explicit jobs** with least-privilege permissions so scraping/LLM code never holds Pages deployment tokens, and Telegram only fires after the site is live:

| Job | Permissions | Key Steps |
| :--- | :--- | :--- |
| **`1. ingest_and_curate`** | `contents: write` | Checkout -> Setup Python 3.12 (cached `pip`) -> Restore cached Playwright Chromium binary (`~/.cache/ms-playwright`) -> Run `python -m pipeline.main` -> Commit `data/seen_urls.json` + `site/src/content/editions/YYYY-MM-DD.json` (`[skip ci]`) -> Export job outputs (`has_new_edition`, `edition_date`, `summary_json`). |
| **`2. build_and_deploy_pages`** | `pages: write`, `id-token: write`, `contents: read` | Runs only if `has_new_edition == 'true'` or manual `force_rebuild` -> Checkout latest `main` -> Setup Node 22 (`npm ci`) -> `npm run build` (Astro build + `npx pagefind --site dist`) -> `actions/upload-pages-artifact@v3` -> `actions/deploy-pages@v4`. |
| **`3. notify_telegram`** | `contents: read` | `needs: [ingest_and_curate, build_and_deploy_pages]` -> Runs only after Pages deploy succeeds -> Calls `python -m pipeline.notify.telegram` with the verified live edition URL. |

**Playwright Caching:** Cache `~/.cache/ms-playwright` keyed on the `playwright` version in `requirements.txt` and run `playwright install --with-deps chromium` only on cache miss (plus `playwright install-deps chromium` for OS libs), cutting scraper setup from ~90s down to ~15s.

### B. Security & Public-Repository Hygiene

Because GitHub Pages on the Free plan requires a **public repository**, enforce these controls:

1. **Secrets Isolation:**
   - Store `GEMINI_API_KEY`, `TG_BOT_TOKEN`, and `TG_CHAT_ID` strictly in **GitHub Repository Secrets**—never commit them, never echo them in logs, and never pass `TG_CHAT_ID` into Astro build artifacts.
   - Keep `TG_CHAT_ID` out of `git` history entirely; the public website exposes zero personal Telegram identifiers.
2. **Public Data Boundary:**
   - Only public engineering articles, LLM summaries, and opaque URL hashes (`seen_urls.json`) are committed to Git.
   - Do **not** commit private notes, full raw scraped articles (publish concise analytical briefs + canonical attribution links), or personal reading logs.
   - Gemini Free Tier prompts/responses may be used by Google to improve models, which is safe here because 100% of inputs are publicly published blog posts.
3. **Supply-Chain & Action Hardening:**
   - Pin third-party GitHub Actions to full 40-char commit SHAs (or official verified major versions like `actions/checkout@v7`, `actions/setup-python@v7`, `actions/setup-node@v6`, `actions/deploy-pages@v4`) with `permissions: {}` at workflow top level and minimal per-job grants.
   - Enable `concurrency: { group: daily-digest, cancel-in-progress: false }` to prevent race conditions on `git push` or overlapping Pages deployments.
   - Enable GitHub **Dependabot** security alerts for `pip` and `npm`.
4. **Frontend XSS Defense:**
   - Never inject LLM-generated text via Astro's `set:html`; render all JSON fields through Astro's default auto-escaped templates.
   - Validate all external URLs (`url`, `discussion_url`) strictly against `^https?://` in both Python and Astro Zod schemas so a compromised feed cannot inject `javascript:` links.
   - Escape all dynamic strings with `html.escape()` in the Telegram HTML sender.

---

## 5. Failure Handling, Testing & Rollout Plan

### A. Failure Modes & Mitigations

| Failure Scenario | Detection | Automated Recovery / Degradation |
| :--- | :--- | :--- |
| **Non-RSS site changes DOM layout** | Scraper returns `0` links for a configured source | Log structured warning + increment `stats.sources_failed`; isolate failure so the other 24 sources still publish. Optionally append a 1-line `"Scraper degraded: <source>"` footer to Telegram if a scraper returns 0 links for 3 consecutive days. |
| **Gemini Free Tier `429` (RPM/TPM)** | HTTP `429` from Interactions API | Proactive pacing (`4.5s` Flash-Lite / `13s` Flash) prevents routine 429s. On transient 429, run exponential backoff with jitter (`15s -> 35s -> 75s`). |
| **Gemini Free Tier `429` (RPD exhausted)** | Daily quota exhausted error payload | Immediately halt Pass 1/Pass 2 loop, **do not mark unprocessed candidates as seen**, publish whatever cards already succeeded in Pass 2, and pick up remaining articles on the next run. |
| **Malformed JSON / Truncated Schema** | `pydantic.ValidationError` | Retry once with `temperature=0.0` and trimmed article input (`18,000` chars). If still invalid, skip article without marking it permanently seen until 2 consecutive failures. |
| **Git `push` conflict** | `git push` non-zero exit | Run `git pull --rebase origin main` before pushing inside `ingest_and_curate` (up to 2 retries). |
| **GitHub Pages deploy fails/times out** | `build_and_deploy_pages` job failure | `notify_telegram` job is skipped (no broken links sent); trigger optional `if: failure()` Telegram alert so you know the morning build broke. |
| **Zero qualifying articles on a slow day** | `len(selected) == 0` | Commit updated `seen_urls.json` only, skip Astro rebuild/deploy, and skip Telegram ping (configurable). |

### B. Testing Strategy

1. **Unit Tests (`pipeline/tests/`, run via `pytest` on every PR):**
   - **URL Canonicalization:** Verify tracking param removal, trailing slash normalization, and HN-to-blog cross-source hash collision merging.
   - **OPML & Scraper Parsers:** Run against frozen HTML/XML fixtures stored in `pipeline/tests/fixtures/` so CI tests never depend on live external sites.
   - **LLM Contract & Pacer:** Mock `genai.Client` to verify Pydantic validation, retry backoff on `429`, RPD circuit breaker, and safe fallback when `tradeoffs_and_metrics` is empty.
   - **Telegram Escaper:** Fuzz titles containing `<`, `>`, `&`, `"`, and long UTF-8 strings to guarantee valid HTML payloads under 4,096 chars.
2. **Build & Schema Gate (`site/`):**
   - Run `npm run build` + `npx pagefind --site dist` in `ci-test.yml` against sample fixture editions to catch Zod schema mismatches, broken routes, or Pagefind indexing errors before merge.
3. **Live Smoke Test (`workflow_dispatch` with `dry_run: true`):**
   - Runs live RSS + scraper collection and Gemini triage, prints formatted summaries to GitHub Actions logs, and skips Git commits, Pages deploy, and Telegram delivery.

### C. Phased Rollout Plan

| Phase | Duration | Milestone & Exit Criteria |
| :--- | :--- | :--- |
| **Phase 1: Core Pipeline & RSS (21 Feeds)** | Days 1–2 | Initialize public repo, add secrets (`GEMINI_API_KEY`, `TG_BOT_TOKEN`, `TG_CHAT_ID`), verify `dry_run=true` on 21 RSS feeds with zero `429` errors under free-tier pacing. |
| **Phase 2: Astro + Pagefind + GitHub Pages** | Days 3–4 | Enable GitHub Pages (Source: GitHub Actions), deploy static Astro reader with category/score filters, `/editions/[date]/`, Pagefind `/search/`, and `localStorage` `/bookmarks/` with JSON export/import. |
| **Phase 3: 4 Scraper Adapters (Playwright)** | Days 5–6 | Implement and fixture-test adapters for Stripe, Discord, Amazon Builders' Library, and Anthropic; validate Playwright cache hit rate in Actions logs. |
| **Phase 4: Calibration Week & Guardrails** | Days 7–14 | Run unattended at `06:30 WIB` daily. Inspect `seen_urls.json` `dropped_triage` entries once mid-week to tune `MIN_SIGNAL_SCORE` (7 vs 8) and regex noise rules, confirm Telegram ping lands cleanly after Pages goes live. |
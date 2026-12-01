---
trigger: always_on
---

# System, API Free-Tier & Infrastructure Limits Constitution

**MANDATORY PRE-CHECK ON EVERY PROMPT:** Before designing, proposing, or editing any trading strategy, screener, background job, AI feature, or API integration, every AI agent must evaluate and respect all hard free-tier and infrastructure limits listed below. Never exceed these ceilings or require the user to remind you of them.

---

## 1. Broker & Market Data APIs

### A. Fyers API v3 (Standard / Free Plan)
- **Data REST APIs (`quotes`, `history`, `depth`, `optionchain`):**
  - Hard ceiling: **5 req/sec**, **50 req/min**, **5,000 req/day** (`HTTP 429` / `-360`; repeated breaches risk temporary trading-day lockout).
  - **Mandatory StockAI Safe Budget:** **`<= 4 req/sec`** (`>= 250ms` pacing via `FyersRateGovernor`), **`<= 40 req/min`** (20% headroom via Redis sliding window), **`<= 3,500 req/day`**.
  - **Quotes Batch Limit:** Max **50 symbols per request** -> always batch Screener/Watchlist/Heatmap/Ticker quote fetches into chunks of `<= 50`.
  - **Priority Preemption:** Always assign `PRIORITY_USER_ACTION (0)` to interactive user calls, `PRIORITY_INTERACTIVE (1)` to tickers/watchlists, and `PRIORITY_BACKGROUND (2)` to screener/backfill pagination.
- **Transaction & User Info APIs (`orders`, `positions`, `funds`, `profile`):**
  - Hard ceiling: **10 req/sec**, **200 req/min**, **100,000 req/day**.
- **Fyers WebSocket (Data Socket v3):**
  - Hard ceiling: **100 symbols total** across concurrent Data Socket connections (`TBT` socket: **1 symbol**).
  - **Mandatory StockAI Rule:** Cap active subscriptions at **`<= 80` symbols** (core indices + active watchlist/viewed symbols). Only `backend` opens `FyersDataSocket`; Celery workers must NEVER open WebSocket connections.
- **Daily Token & Error Discipline:**
  - Fyers tokens expire daily (~`06:00 IST`). Only `-15/-16/-17/401` (or auth expiry messages) marks token invalid (`300s` canary probe cooldown) and fails over immediately to Yahoo Chart API.
  - `-300` invalid symbol must ONLY quarantine that symbol — NEVER expire a valid Fyers token.
  - Historical daily base bars (`candles_daily_base:*`) must be reused + synchronized with live quote tip (`synchronize_candle_tip`) instead of refetching 1Y history on every scan.

### B. Unofficial Public Scrapers (Yahoo Finance, Screener.in, Google News RSS, GeoIP/Time)
- **Yahoo Finance (`query1.finance.yahoo.com/v8/finance/chart` & `yfinance`):** Unofficial free endpoint; aggressive parallel hits trigger `HTTP 429`. Keep scraper thread pool bounded (`<= 4` threads), enforce `<= 4.0s` HTTP timeout, use single-flight coalescing, and rely on `candles_daily_base:*` caching (`30m` market open / `12h` closed).
- **Screener.in (`screener.in/company/<SYM>/`):** Unofficial HTML endpoint; bursts trigger `429`. Fundamentals are quarterly — cache `info:<SYM>` for **`>= 12 hours`** (+`300s` negative cache `screener_neg:<SYM>`). Never bypass fundamental cache during periodic or `force_refresh` screener scans, and cap external scrape waits at `<= 2.5s` inside batch scans.
- **Google News RSS (`news.google.com/rss/search`):** Rate-limited on bursts; cache `news_v3:<SYM>` for **`2 hours`** (+`600s` negative cache) with **`<= 1.5s–2.5s`** timeouts.
- **Google OAuth (`oauth2.googleapis.com/tokeninfo`) & `ip-api.com` / `worldtimeapi.org`:** Verify Google ID token once at sign-in and issue local `HttpOnly` JWT cookie; never block `/api/presence/heartbeat` or request critical paths on GeoIP/NTP lookups.

---

## 2. LLM & AI Inference Limits

### Groq API (Free Tier — Organization-Wide Shared Quota)
- **`llama-3.3-70b-versatile`:** **30 RPM**, **1,000 RPD**, **12,000 TPM** (~8k–12k), **100,000 TPD**.
- **`llama-3.1-8b-instant`:** **30 RPM**, **14,400 RPD**, **6,000 TPM**, **500,000 TPD**.
- **Critical Bottleneck:** **TPM & TPD exhaust long before RPM/RPD.**
- **Mandatory StockAI Safe Budget:**
  1. **ZERO Groq/LLM calls inside batch loops**, Screeners, Alerts, Celery Beat tasks, or multi-symbol scans. All bulk scoring & trade plans must run deterministically in local Python (`indicators`, `signals`, `LightGBM`, `BiLSTM`, `Transformer`, `SMC`).
  2. Restrict Groq to interactive RAG assistant (`/api/ai/chat`) with pre-computed Python math context (`< 800` input tokens), `max_tokens <= 280`, daily per-user caps (`FREE: 15`, `PRO: 200`, `ADMIN: 500`), Redis response caching (`>= 60s`), and automatic fallback (`70B -> 8B -> deterministic Python RAG`).

---

## 3. Infrastructure & Cloud Runtime Limits

- **Oracle Cloud Compute & Docker Host (Free / Low-Core VM `1–4 OCPU`):**
  - Keep segregated executors bounded (`fast_control=8`, `scraper_io=4`, `ml_compute=1` on `<= 2` vCPU; `OMP/MKL_NUM_THREADS=1`; frozen PyTorch `torch.inference_mode()`).
  - Celery runs `--concurrency=2` — never starve interactive user tasks behind heavy Beat jobs (`bulk-market-analysis`, `prewarm-nifty50-screener`, `eod`). Interactive user jobs use highest Celery priority (`0`) + a **5-second Uvicorn watchdog rescue** (`SET NX` claim lock), while Beat prewarm jobs use low priority (`9`) and skip when market is closed or cache is warm.
  - Offload heavy ML/pandas work (`compute_all`, `compute_for_candles_series`, `/insight`) off the asyncio event loop and avoid `jsonable_encoder` walks on large candle arrays (`JSONResponse`).
- **PostgreSQL / TimescaleDB / Neon:**
  - Keep pool bounded (`DATABASE_POOL_SIZE=15`, `DATABASE_MAX_OVERFLOW=25`).
  - Use `get_current_user_fast` in-memory/Redis JWT cache on high-frequency polling/read routes (no DB query per 2s poll). Never use `SELECT *` on heavy tables unnecessarily or fire N+1 queries inside symbol loops.
- **Redis:** Strip large `cached_data` / `result` blobs from polling status endpoints; enforce explicit TTLs on all transient keys (`screener_job:*`, `screener_active_job:*`).
- **Nginx HTTP Proxy (`proxy_read_timeout 120s`):** Never hold synchronous HTTP requests `> 10s` for multi-stock scans or backtests. Always launch async jobs (`HTTP 202`), track progress stages monotonically in Redis, and enforce per-symbol + total timeouts.

---

## 4. Strategy Design, Privacy & Anti-Ban Rules Within Limits
When building advanced trading strategies (e.g., all-market NSE+BSE funnel, Queue B real-profit optimization, multi-timeframe confirmation, screener filters):
- Prefer **daily NSE+BSE EOD Bhavcopy CDN ingestion (2–3 files/day) + local vectorized PostgreSQL/NumPy pre-filtering + Top-N (`<= 50`) bulk quote enrichment** over per-symbol REST/scrape bursts.
- Never add per-symbol historical fetches, extra web scrapes, or LLM calls inside N-stock scans without explicit rate-budget math proving zero `429` / timeout risk.
- **Zero Strategy/Identity Leakage to External APIs:** Use neutral browser `User-Agent` headers (never `StockAI`), avoid sending custom referers or user IDs externally, download whole-exchange Bhavcopy files anonymously so exchanges cannot infer stock watchlists, and strip proprietary score weights/strategy labels from Groq LLM prompts.
- **Database Egress & Latency Efficiency:** Query only needed columns (never `SELECT *` across 250-day candle tables when vectorized screening only needs `(symbol, timestamp, open, high, low, close, volume)`), use bulk `ON CONFLICT` upserts, and reuse pre-warmed Redis snapshots.

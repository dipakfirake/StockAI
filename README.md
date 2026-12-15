---
title: StockAI Backend
emoji: 📈
colorFrom: blue
colorTo: green
sdk: gradio
sdk_version: 4.44.0
app_file: app.py
pinned: false
---

# StockAI: Advanced Market Intelligence & Paper Trading Platform 📈🤖

![StockAI Dashboard](https://img.shields.io/badge/Status-Active-success) ![License](https://img.shields.io/badge/License-MIT-blue) ![Python](https://img.shields.io/badge/Python-3.12-blue) ![React](https://img.shields.io/badge/React-18-blue) ![Docker](https://img.shields.io/badge/Docker-Ready-blue)

StockAI is a comprehensive, full-stack AI-driven stock research and paper trading platform built for the Indian stock market (NSE/BSE). It combines real-time technical analysis, proprietary machine learning models for predictive scoring, an interactive AI Chat Assistant, and a robust walk-forward backtesting engine.

---

## ✨ Key Features & Functional Modules

### 🧠 Multi-Model AI, Machine Learning & Self-Learning
- **Cap-Specific LightGBM + Deep Learning Ensemble (`ai_engine.py`, `ml/`):** Combines 4 market-cap-specific LightGBM models (`largecap`, `midcap`, `smallcap`, `microcap`), **BiLSTM** (`lstm_model.py`), **Transformer** (`transformer_model.py`), and an out-of-fold **Meta-Calibrator** (`meta_calibrator.pkl`) across **48 causal features** (price/return lags, oscillator Z-norms, live `^NSEI` regime, `^INDIAVIX`, 60D beta, 20D relative strength, and idiosyncratic alpha).
- **Execution & Fill Probability Models:** Uses `hgb_prebuy_fill.pkl` and `hgb_t2_given_entry.pkl` to estimate limit-order fill probability and target-reach probability before issuing `BUY`/`SELL`/`HOLD` plans.
- **Intraday & Futures ML Engines (`intraday_engine.py`, `futures_engine.py`):** Causal Opening Range Breakout (ORB), VWAP/momentum features, dedicated intraday trend/reversion models (`lgb_intraday_trend`, `lgb_intraday_reversion`), and index/stock futures LightGBM models (`lgb_futures_index`, `lgb_futures_stock`).
- **Closed-Loop Auto-Learning & Hot-Reload (`auto_learning_service.py`, `queue_b_optimizer.py`):** Automatically tunes sector multipliers, consecutive-SL symbol cooldowns, and ATR stop bounds from matured Swing Audit trades with cross-container `mtime` hot-reload.

### 📐 Automated Pro Chartist Engine (`chartist_engine.py`, `DrawingEngine.ts`, `ChartPage.tsx`)
- **Auto-Trendlines & Parallel Channels:** Automatically fits pivot resistance/support trendlines (with `5D`/`10D` forward projections) and 60-bar linear-regression parallel channels (`ASCENDING`, `DESCENDING`, `HORIZONTAL`), projected `+8` bars past the last trading day on the interactive chart.
- **Classical Multi-Bar & Candlestick Patterns:** Detects `DOUBLE_BOTTOM`, `DOUBLE_TOP`, `HEAD_AND_SHOULDERS`, `INVERSE_HEAD_AND_SHOULDERS`, `ASCENDING_TRIANGLE`, `DESCENDING_TRIANGLE`, `SYMMETRICAL_TRIANGLE`, `BULL_FLAG`, and `BEAR_FLAG` with measured targets and invalidation stop-losses, alongside candlestick pattern recognition.
- **Auto-Fibonacci & Divergences:** Computes 90-bar swing retracements (`0.236`, `0.382`, `0.500`, `0.618`, `0.786`, `1.272_ext`, `1.618_ext`, Golden Pocket detection) and RSI(14)/MACD bullish and bearish divergences.
- **Shaded Buying & Selling Zones + Structural Vetoes:** Draws shaded **BUY ZONE** (demand/support + chart SL) and **SELL ZONE** (supply/resistance/target) bands directly on the chart, and enforces `chartist_veto_reason` hard `BUY` blocks in the Swing Screener against descending-channel resistance and bearish divergence traps.

### 🔍 Profit-First Multi-Category Swing Screener & 11-Day Swing Audit (`screener.py`, `swing_audit_service.py`)
- **14 Screener Universes (Including Full 50-Stock Nifty 50):** Scans Nifty 50 (all 50 constituents), Banking & Finance, IT & Tech, Auto, Pharma, FMCG, Metals, Energy, Midcap, Smallcap, Microcap, and Multi-Exchange universes.
- **4-State Macro, Breadth & Regime Engine (`regime_engine.py`, `india_intelligence.py`):** Classifies `NORMAL`, `STRESSED`, `CHOP_RANGE`, `BEAR_DISTRIBUTION`, and `SEVERE_CRASH` using Nifty EMAs, `^INDIAVIX`, Choppiness Index, Advance/Decline breadth (`% > 200-EMA`), PCR, and FII/DII flows.
- **4-Desk Fundamental & Risk Advisory Panel (`advisory_panel.py`, `corporate_actions_service.py`):** Runs CA Forensic accounting checks, CFA Valuation checks, Risk/Security liquidity gates, automatic split/bonus/dividend candle adjustments, and earnings-date blackout protection.
- **Strict Qualification & Anti-Overbought Guardrails (`quant_committee.py`, `market_funnel.py`):** Enforces `EV >= 2.5%` (`3.2%` in `CHOP_RANGE`), `WinProb >= 0.54`, `R:R >= 2.2`, `RSI <= 65`, `<= 1.8x ATR` above `21-EMA`, and honest `0`-stock outputs (`zero_stock_reason`) when setups fail quality gates.
- **11-Trading-Day Swing Audit (`swing_audit_service.py`):** Tracks every cataloged setup across `Day 1..Day 11` with per-trade maturity, carry-forward across cycles, 50% T1 partial profit booking, Coupled Ratchet trailing stops, and formatted Excel (`.xlsx`) audit exports.

### 🎯 F&O Intelligence, Options Chain & Strategy Engine (`options_engine.py`, `options_intelligence.py`)
- **Options Analytics:** Computes Black-Scholes Greeks (`Delta`, `Gamma`, `Theta`, `Vega`), IV Rank/Percentile, Max Pain, Gamma Flip, Put-Call Ratio (PCR), and OI support/resistance walls.
- **Chartist-Aligned Strategy Recommender:** Recommends Bull Call / Bear Put / Credit Spreads, Long ATM Straddles (on TTM Squeeze), and Iron Condors with strike selection aligned to Chartist channel bounds, plus realistic F&O margin and statutory charges estimation.

### 📊 Advanced Charting & Market Microstructure
- **TradingView-Style Charts (`lightweight-charts`):** Candlestick & Heikin Ashi views with `Auto-Chartist`, `MaxPain/GEX`, `Volume Profile` (`POC`, `VAH`, `VAL`, `HVN`/`LVN`), `SMC` order blocks/FVGs, `Anchored VWAP`, `Ichimoku Cloud`, `TTM Squeeze`, `Donchian-20`, `NR7`, `EMAs (9/21/50/200)`, `SuperTrend`, `RSI`, `MACD`, and `Bollinger Bands`.
- **Heatmap & Market Depth:** Market-cap-weighted sector/index heatmap (`HeatmapPage`) and interactive Level-2 order book depth widget (`market_depth_service.py`).

### 🤖 Directional AI RAG Chat Assistant (`rag_service.py`, `groq_service.py`)
- **Mathematically Grounded Forecasts:** Automatic cascade (`llama-3.3-70b-versatile` -> `llama-3.1-8b-instant` -> deterministic Python RAG) grounded in pre-computed indicators, fundamentals, news sentiment, and Chartist levels.
- **Explicit Directional Verdicts:** Outputs `BEARISH_FALL` (`expected_fall_pct` / `downside_target`), `BULLISH_RISE` (`expected_rise_pct` / `upside_target`), or `SIDEWAYS_NO_SWING`, plus F&O Call/Put strike queries.

### 💼 Paper Trading, Autonomous Auto-Trader & Backtesting (`paper_trading.py`, `auto_trader.py`, `backtesting.py`)
- **Delivery, Intraday & F&O Paper Trading:** Supports Market, Limit, SL, SL-Limit, and GTT orders with 3-stage Coupled Ratchet trailing stops, proportional Indian equity brokerage/STT simulation, and automated 15:20 IST intraday square-off.
- **Autonomous Intraday Auto-Trader:** Scans liquid leaders with 5m confirmation, minimum notional/spread guards, 1% risk sizing, sector caps, and daily loss / MTM drawdown circuit breakers.
- **Walk-Forward Backtesting Engine:** Simulates strategies with configurable slippage/commission, Sharpe/Sortino ratios, Max Drawdown, Win Rate, and Profit Factor.

### 🔔 Real-Time Data, Alerts, Sentinel & Evaluation Harness (`fyers_stream.py`, `alert_tasks.py`, `eval_harness.py`)
- **Live Market Data & Bhavcopy Ingestion:** Fyers v3 WebSocket + priority-queued Rate Governor (`<= 4 req/s`, `<= 40 req/min`, `<= 3,500 req/day`), Yahoo Finance failover, NSE/BSE EOD Bhavcopy ingestion, and Google News RSS sentiment caching.
- **Smart Alerts & Risk Guard:** Proximity Radar (`BUY_PROXIMITY`, `TARGET_PROXIMITY`), Holdings Guard, GTT Triggers, deduplicated notifications, and HIGH-priority SMTP email alerts.
- **Sentinel Health & 66-Check Eval Harness:** Automated system health monitoring (`sentinel.py`, `system_validator.py`) and deterministic evaluation suite (`EVAL-01`..`EVAL-66`).

### 🔐 Security & Role-Based Access Control
- **Authentication & Hardening:** `HttpOnly` JWT + Google OAuth sign-in, CSRF protection, Admin step-up verification, Token Bucket rate limiting, disposable email blocking, and strict outbound API privacy.

---

## 🛠️ Technology Stack

**Backend:**
- **Framework:** FastAPI (Python 3.12)
- **Database:** PostgreSQL (with SQLAlchemy ORM & Alembic)
- **Caching & Queues:** Redis & Celery
- **Data Ingestion:** Fyers v3 REST & WebSocket, NSE/BSE Bhavcopy, `yfinance`, Screener.in, Google News RSS
- **Machine Learning:** `scikit-learn`, `LightGBM`, `PyTorch` (BiLSTM/Transformer), `shap`, `ta`, Groq LLM (`llama-3.3-70b-versatile` / `8b-instant`)

**Frontend:**
- **Framework:** React 18 + Vite (TypeScript)
- **Styling:** Custom CSS + Lucide Icons
- **Charting:** `lightweight-charts`
- **Routing:** React Router v6

**Infrastructure:**
- **Containerization:** Docker & Docker Compose (Multi-stage builds)

---

## 🚀 Quick Start (Docker)

The absolute easiest way to get StockAI running locally is via Docker Compose.

### Prerequisites
- Docker Engine & Docker Compose installed.

### Setup Instructions

1. **Clone the repository:**
   ```bash
   git clone https://github.com/dipakfirake/StockAI.git
   cd StockAI
   ```

2. **Set up environment variables:**
   ```bash
   cp .env.example .env
   # Edit .env if necessary, though defaults work out of the box for local dev
   ```

3. **Start the application:**
   ```bash
   docker compose up --build -d
   ```

4. **Initialize the Database & Seed Data:**
   *(Run this once the backend container is fully up and running)*
   ```bash
   # Create tables via Alembic
   docker compose exec backend alembic upgrade head
   
   # Seed default admin user (admin@stockai.com / admin)
   docker compose exec backend python -m backend.seed_admin
   
   # Seed popular Nifty50/Midcap stocks for the search autocomplete
   docker compose exec backend python -m backend.seed_stocks
   ```

5. **Access the Application:**
   - **Frontend:** http://localhost:5173
   - **Backend API Docs (Swagger):** http://localhost:8000/docs
   
   *Login with:* `admin@stockai.com` / `admin`

## 🧪 Frontend E2E Testing

The frontend includes Playwright end-to-end tests in `frontend/e2e`. On Windows, the Playwright config uses `npm.cmd` to start the Vite dev server correctly.

1. Open a terminal in the `frontend/` folder.
2. Install dependencies if needed:
   ```bash
   npm.cmd install
   ```
3. Start the backend server in a separate terminal if it is not already running:
   ```bash
   cd ..\backend
   python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000 --reload
   ```
4. Run the Playwright suite:
   ```bash
   cd ..\frontend
   npm.cmd run test:e2e
   ```
5. View the report after tests complete:
   ```bash
   frontend\playwright-report\index.html
   ```

> The E2E tests require the backend API to be available at `http://127.0.0.1:8000` and the frontend dev server at `http://localhost:5173`.

---

## 📂 Project Architecture

```text
StockAI/
├── backend/                  # FastAPI Application
│   ├── api/                  # REST & WebSocket Route Handlers
│   ├── core/                 # Database config, Auth, Settings
│   ├── data/                 # Market data ingestion & scrapers
│   ├── models/               # SQLAlchemy ORM Models
│   ├── services/             # Core business logic (AI, Indicators, Backtesting)
│   ├── tasks/                # Celery background tasks (Alerts, Auto-square-off)
│   └── tests/                # Pytest suites
├── frontend/                 # React Application
│   ├── src/
│   │   ├── components/       # Reusable UI components (NavBar, SearchBox, Chat Widget)
│   │   ├── pages/            # Main views (Dashboard, Charts, Portfolio, Settings)
│   │   └── services/         # Axios API clients & WebSocket handlers
├── docker-compose.yml        # Orchestration
└── .env                      # Environment Variables
```

---

## ⚙️ Configuration & Customization

StockAI uses a **Dynamic Configuration System**. Instead of editing code to change trading fees or backtester slippage, simply log in as an Admin, navigate to the **Settings** page in the UI, and modify global parameters (like `default_slippage` and `default_commission`). These values are instantly fetched from the database by the backend engines.

---

## 📝 License

This project is licensed under the MIT License. See the [LICENSE](LICENSE) file for details.

*Disclaimer: StockAI is built for educational, research, and paper trading purposes only. It is not designed to connect to real brokerages or handle real money. Always do your own research before making financial decisions.*

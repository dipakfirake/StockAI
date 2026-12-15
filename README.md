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

### 🧠 Multi-Horizon AI & Adaptive Scoring
- **Unified Conviction & Direction Engine:** Evaluates multi-timeframe price action, volatility, relative strength, and market-cap context through a proprietary multi-model ensemble and calibration pipeline to produce actionable `BUY`, `HOLD`, and `SELL` signals with confidence bands.
- **Intraday & Derivatives Intelligence:** Dedicated intraday trend/reversion and derivatives models score opening-range breakouts, VWAP pullbacks, and index/stock futures setups with execution-probability filtering.
- **Closed-Loop Self-Calibration:** Continuously learns from historical realized trade outcomes to adapt sector weights, cool down underperforming symbols, and refine stop-loss/target geometry automatically.

### 📐 Automated Pro Chartist & Price Action Overlays
- **Auto-Trendlines & Parallel Channels:** Automatically detects key pivot trendlines and regression channels (`Ascending`, `Descending`, `Horizontal`) with forward projections extending past the latest trading session.
- **Classical Chart & Candlestick Patterns:** Identifies multi-bar formations (Double Bottom/Top, Head & Shoulders, Triangles, Flags) with measured targets and invalidation levels, alongside real-time candlestick pattern detection.
- **Auto-Fibonacci & Divergences:** Plots swing Fibonacci retracements, Golden Pocket zones, extensions, and RSI/MACD momentum divergences directly on the chart.
- **Buying & Selling Zones:** Renders shaded **Buy Zones** (demand/support with invalidation stop) and **Sell Zones** (supply/resistance/targets) on charts and blocks entries trapped under overhead structural resistance.

### 🔍 Multi-Category Swing Screener & 11-Day Performance Audit
- **14 Market & Sector Universes:** Scans the full Nifty 50 benchmark, Banking & Finance, IT & Tech, Auto, Pharma, FMCG, Metals, Energy, Midcap, Smallcap, Microcap, and Multi-Exchange stock lists.
- **Macro, Breadth & Regime Awareness:** Dynamically adapts qualification strictness to broader market conditions (`Normal`, `Stressed`, `Chop/Range`, `Bear Distribution`, `Crash`) using index trend, India VIX, market breadth, and institutional flow signals.
- **Fundamental, Forensic & Corporate-Event Gating:** Screens financial health, valuation, liquidity, corporate actions (splits/bonuses/dividends), and earnings blackout windows before qualifying a setup.
- **Quality-First Filtering & 11-Day Swing Audit:** Enforces strict risk-reward, anti-overbought, and no-chase rules—returning zero picks honestly when market conditions are unfavorable—and tracks every qualified setup across an 11-trading-day lifecycle with Excel (`.xlsx`) audit exports.

### 🎯 F&O Analytics, Options Chain & Strategy Builder
- **Live Options Chain & Greeks:** Computes Option Greeks (`Delta`, `Gamma`, `Theta`, `Vega`), IV Rank/Percentile, Max Pain, Gamma Flip, Put-Call Ratio (PCR), and Open Interest support/resistance walls.
- **Automated Strategy Recommendations:** Suggests defined-risk Call/Put spreads, volatility-breakout straddles, and neutral condors aligned with chart channel levels, complete with margin and statutory charge estimates.

### 📊 Interactive Charting & Market Microstructure
- **TradingView-Style Charting:** High-performance Candlestick and Heikin Ashi charts with toggles for `Auto-Chartist`, `MaxPain/GEX`, `Volume Profile` (`POC`, `VAH`, `VAL`), `Smart-Money Zones`, `Anchored VWAP`, `Ichimoku Cloud`, `Volatility Squeeze`, `Donchian`, `EMAs`, `SuperTrend`, `RSI`, `MACD`, and `Bollinger Bands`.
- **Market Heatmap & Order Book Depth:** Market-cap-weighted sector/index heatmap and interactive Level-2 depth visualization.

### 🤖 Directional AI Research Assistant
- **Conversational Stock & F&O Analysis:** Extracts ticker and derivatives intent from natural-language questions and delivers structured, math-grounded responses covering **expected upside %, expected downside/fall %, sideways/no-swing warnings, support/resistance, and trade levels**.

### 💼 Paper Trading, Autonomous Auto-Trader & Backtesting
- **Delivery, Intraday & F&O Paper Trading:** Supports Market, Limit, Stop-Loss, SL-Limit, and GTT orders with dynamic trailing profit locks, realistic brokerage/STT/tax simulation, and automated 15:20 IST intraday square-off.
- **Autonomous Intraday Auto-Trader:** Scans liquid leaders with multi-timeframe confirmation, minimum notional/spread safeguards, risk-normalized sizing, and daily loss/drawdown circuit breakers.
- **Walk-Forward Backtesting Engine:** Tests strategies against historical OHLCV data with configurable slippage/commission and outputs Total Return, Sharpe/Sortino ratios, Max Drawdown, Win Rate, and Profit Factor.

### 🔔 Smart Alerts, Risk Guard & System Health Monitor
- **Proximity Radar & Holdings Guard:** Monitors approaching entry zones, target proximity, stop-loss breaches, GTT triggers, and automated exits with deduplicated in-app notifications and HIGH-priority SMTP email alerts.
- **System Health & Validation:** Built-in telemetry, rate-limit governance, and automated end-to-end validation checks.

### 🔐 Security & Role-Based Access Control
- **Hardened Authentication & Privacy:** `HttpOnly` JWT + Google OAuth sign-in, CSRF protection, admin step-up verification, token-bucket rate limiting, disposable-email blocking, and outbound API privacy controls.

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
   
   # Seed initial admin user & stock universe (configured via .env)
   docker compose exec backend python -m backend.seed_admin
   docker compose exec backend python -m backend.seed_stocks
   ```

5. **Access the Application:**
   - **Frontend:** http://localhost:5173
   - **Backend API Docs (Swagger):** http://localhost:8000/docs
   
   *Log in with the admin credentials configured in your environment.*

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

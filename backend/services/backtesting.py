"""
Backtesting engine — walk-forward strategy simulation.

Applies realistic slippage, commission, and position sizing.
Computes: total return, Sharpe ratio, max drawdown, win rate, profit factor.
"""

from __future__ import annotations

from typing import Optional
import pandas as pd
import numpy as np

from backend.services.market_data import market_data_service
from backend.services.indicators import indicator_service, candles_to_df
from backend.core.config import settings
from backend.core.logging_config import get_logger

logger = get_logger(__name__)

SUPPORTED_STRATEGIES = {
    "rsi_mean_reversion",
    "ema_crossover",
    "macd_signal",
    "ai_machine_learning",
    "supertrend_trend_rider",
    "smc_liquidity_fvg",
}


class BacktestEngine:
    """
    Simulates a trading strategy on historical OHLCV data.
    Every backtest includes: entry/exit logic, slippage, commission, metrics.
    """

    @staticmethod
    async def run(
        symbol: str,
        strategy: str,
        params: dict,
        start_date: str,
        end_date: str,
        initial_capital: float = 100000.0,
        timeframe: str = "1d",
    ) -> dict:
        """Run a backtest for a given strategy and symbol across `1d`, `15m`, or `5m` (`U-140`)."""
        if strategy not in SUPPORTED_STRATEGIES:
            raise ValueError(f"Unsupported strategy '{strategy}'. Choose from: {SUPPORTED_STRATEGIES}")
        tf = str(timeframe or "1d").lower().strip()
        if tf not in ("1d", "15m", "5m"):
            tf = "1d"

        # Fetch dynamic settings
        from backend.core.database import AsyncSessionLocal
        from backend.models.settings import SystemSettings
        from sqlalchemy import select
        
        dynamic_settings = {}
        try:
            async with AsyncSessionLocal() as db:
                db_settings = (await db.execute(select(SystemSettings))).scalars().all()
                for s in db_settings:
                    dynamic_settings[s.key] = s.get_typed_value()
        except Exception:
            dynamic_settings = {}
                
        slippage_pct = dynamic_settings.get("default_slippage", 0.001) # 0.1%
        commission = dynamic_settings.get("default_commission", 20.0)

        # Fetch historical candles
        candles = await market_data_service.fetch_candles(
            symbol=symbol,
            timeframe=tf,
            start_date=start_date,
            end_date=end_date,
            limit=2000,
        )

        if len(candles) < 50:
            raise ValueError(f"Insufficient historical data for {symbol} (got {len(candles)} candles, need ≥ 50)")

        if tf in ("15m", "5m"):
            res = BacktestEngine._run_intraday_replay(
                candles=candles,
                strategy=strategy,
                params=params,
                initial_capital=initial_capital,
                symbol=symbol,
                slippage_pct=slippage_pct,
                commission=commission,
                timeframe=tf,
            )
            res["benchmark"] = {"total_return_pct": 0.0, "max_drawdown_pct": 0.0}
            return res

        df = candles_to_df(candles)

        # Calculate Benchmark (NIFTY 50)
        benchmark_metrics = {"total_return_pct": 0.0, "max_drawdown_pct": 0.0}
        try:
            nifty_candles = await market_data_service.fetch_candles(
                symbol="^NSEI", timeframe="1d", start_date=start_date, end_date=end_date, limit=2000
            )
            if len(nifty_candles) > 1:
                closes = [c["close"] for c in nifty_candles if c.get("close")]
                if closes:
                    b_ret = (closes[-1] - closes[0]) / closes[0] * 100
                    b_peak = closes[0]
                    b_max_dd = 0.0
                    for c in closes:
                        if c > b_peak: b_peak = c
                        dd = (c - b_peak) / b_peak * 100
                        if dd < b_max_dd: b_max_dd = dd
                    benchmark_metrics = {"total_return_pct": round(b_ret, 2), "max_drawdown_pct": round(b_max_dd, 2)}
        except Exception as e:
            logger.warning(f"Failed to fetch NIFTY50 benchmark: {e}")

        res = {}
        if strategy == "rsi_mean_reversion":
            res = BacktestEngine._rsi_mean_reversion(df, params, initial_capital, symbol, slippage_pct, commission)
        elif strategy == "ema_crossover":
            res = BacktestEngine._ema_crossover(df, params, initial_capital, symbol, slippage_pct, commission)
        elif strategy == "macd_signal":
            res = BacktestEngine._macd_signal(df, params, initial_capital, symbol, slippage_pct, commission)
        elif strategy == "ai_machine_learning":
            res = BacktestEngine._ai_machine_learning(df, params, initial_capital, symbol, slippage_pct, commission)
        elif strategy == "supertrend_trend_rider":
            res = BacktestEngine._supertrend_trend_rider(df, params, initial_capital, symbol, slippage_pct, commission)
        elif strategy == "smc_liquidity_fvg":
            res = BacktestEngine._smc_liquidity_fvg(df, params, initial_capital, symbol, slippage_pct, commission)
        elif strategy == "options_iron_condor":
            res = BacktestEngine._options_iron_condor(df, params, initial_capital, symbol, slippage_pct, commission)
        
        res["timeframe"] = tf
        res["benchmark"] = benchmark_metrics
        return res

    @staticmethod
    def _run_intraday_replay(
        *,
        candles: list[dict],
        strategy: str,
        params: dict,
        initial_capital: float,
        symbol: str,
        slippage_pct: float,
        commission: float,
        timeframe: str = "15m",
    ) -> dict:
        """
        Dedicated Intraday Replay Simulator (`U-140`):
        - Enforces IST window (`09:30–14:40` fresh entries, mandatory `15:20 IST` square-off)
        - Applies intraday statutory fees (`0.025%` sell STT + `0.003%` exch/GST + `₹20` per leg)
        - Uses daily-resampled equity returns for unbiased annualized Sharpe & Sortino.
        """
        from backend.core.market_hours import IST_TZ
        from backend.services.ml.intraday_engine import extract_intraday_feature_frame

        fdf = extract_intraday_feature_frame(pd.DataFrame(candles))
        if fdf.empty or len(fdf) < 25:
            return {"symbol": symbol, "strategy": strategy, "timeframe": timeframe, "metrics": BacktestEngine._compute_metrics([], [], initial_capital), "trades": [], "equity_curve": []}

        equity = float(initial_capital)
        position: Optional[dict] = None
        trades: list[dict] = []
        equity_curve: list[dict] = []
        slip = min(0.0025, max(0.0003, float(slippage_pct or 0.0008)))
        comm = float(commission or 20.0)

        for i in range(20, len(fdf)):
            row = fdf.iloc[i]
            ts = fdf.index[i]
            ts_str = ts.isoformat() if hasattr(ts, "isoformat") else str(ts)
            ist_m = int(row.get("ist_mins", 600))
            px = float(row["close"])
            hi = float(row["high"])
            lo = float(row["low"])
            cur_day = row["date_ist"]

            if position is not None:
                # 1. Forced EOD square-off at >= 15:20 IST (or new trading day open)
                eod_force = (ist_m >= 15 * 60 + 20) or (position["day"] != cur_day)
                sl_hit = lo <= position["sl"] if position["dir"] == "BUY" else hi >= position["sl"]
                tp_hit = hi >= position["tp"] if position["dir"] == "BUY" else lo <= position["tp"]

                exit_p = None
                outcome = None
                if sl_hit:
                    exit_p = position["sl"] * (1.0 - slip if position["dir"] == "BUY" else 1.0 + slip)
                    outcome = "STOP_LOSS"
                elif tp_hit:
                    exit_p = position["tp"] * (1.0 - slip if position["dir"] == "BUY" else 1.0 + slip)
                    outcome = "TARGET_HIT"
                elif eod_force:
                    exit_p = px * (1.0 - slip if position["dir"] == "BUY" else 1.0 + slip)
                    outcome = "EOD_SQUARE_OFF_1520"

                if exit_p is not None:
                    mult = 1.0 if position["dir"] == "BUY" else -1.0
                    qty = position["qty"]
                    sell_val = (exit_p * qty) if position["dir"] == "BUY" else (position["entry"] * qty)
                    intraday_stt = sell_val * 0.00025 + (exit_p * qty + position["entry"] * qty) * 0.00004
                    pnl = mult * (exit_p - position["entry"]) * qty - (comm * 2.0) - intraday_stt
                    equity += pnl
                    trades.append({
                        "entry": round(position["entry"], 2),
                        "exit": round(exit_p, 2),
                        "direction": position["dir"],
                        "pnl": round(pnl, 2),
                        "entry_date": position["entry_date"],
                        "exit_date": ts_str,
                        "outcome": outcome,
                    })
                    position = None

            # Fresh entries only inside 09:30–14:40 IST (excluding 11:45–13:15 extreme chop unless high TOD-RVOL)
            in_entry_win = (9 * 60 + 30) <= ist_m <= (14 * 60 + 40)
            in_lunch = (11 * 60 + 45) <= ist_m <= (13 * 60 + 15)
            tod_rvol = float(row.get("tod_rvol", row.get("rvol_20", 1.0)))
            if position is None and in_entry_win and (not in_lunch or tod_rvol >= 1.5) and px > 0:
                atr = max(float(row["atr14"]), px * 0.003)
                sig_dir = None
                if strategy == "rsi_mean_reversion":
                    if row["rsi_14"] <= float(params.get("oversold", 35)) and row["vwap_zscore"] < -0.5:
                        sig_dir = "BUY"
                    elif row["rsi_14"] >= float(params.get("overbought", 68)) and row["vwap_zscore"] > 0.5:
                        sig_dir = "SELL"
                else:
                    if row["ema9_dist"] > row["ema21_dist"] and row["vwap_zscore"] > 0 and row["orb_pos"] > 0.15 and 40 <= row["rsi_14"] <= 72:
                        sig_dir = "BUY"
                    elif row["ema9_dist"] < row["ema21_dist"] and row["vwap_zscore"] < 0 and row["orb_pos"] < -0.15 and 28 <= row["rsi_14"] <= 60:
                        sig_dir = "SELL"

                if sig_dir:
                    entry_p = px * (1.0 + slip if sig_dir == "BUY" else 1.0 - slip)
                    sl_dist = min(1.5 * atr, entry_p * 0.012)
                    sl_p = entry_p - sl_dist if sig_dir == "BUY" else entry_p + sl_dist
                    tp_p = entry_p + 2.0 * sl_dist if sig_dir == "BUY" else entry_p - 2.0 * sl_dist
                    qty = max(1, min(int((equity * 0.01) / max(0.25, sl_dist)), int(equity / entry_p)))
                    position = {
                        "dir": sig_dir,
                        "entry": entry_p,
                        "qty": qty,
                        "sl": sl_p,
                        "tp": tp_p,
                        "day": cur_day,
                        "entry_date": ts_str,
                    }

            mtm = ((px - position["entry"]) * position["qty"] * (1.0 if position["dir"] == "BUY" else -1.0)) if position else 0.0
            equity_curve.append({"date": ts_str, "day": str(cur_day), "equity": round(equity + mtm, 2)})

        # Daily-resampled equity curve avoids inflated bar-count Sharpe (`U-140`)
        daily_curve: list[dict] = []
        by_day: dict[str, float] = {}
        for pt in equity_curve:
            by_day[pt["day"]] = pt["equity"]
        for d_k, eq_v in by_day.items():
            daily_curve.append({"date": d_k, "equity": eq_v})

        metrics = BacktestEngine._compute_metrics(trades, daily_curve or equity_curve, initial_capital)
        return {
            "symbol": symbol,
            "strategy": strategy,
            "timeframe": timeframe,
            "params": params,
            "metrics": metrics,
            "trades": trades[-25:],
            "equity_curve": [{"date": x["date"], "equity": x["equity"]} for x in equity_curve[-300:]],
        }

    @staticmethod
    def _compute_metrics(trades: list[dict], equity_curve: list[dict], initial_capital: float) -> dict:
        if not trades:
            return {
                "total_return_pct": 0.0,
                "sharpe_ratio": 0.0,
                "sortino_ratio": 0.0,
                "calmar_ratio": 0.0,
                "max_drawdown_pct": 0.0,
                "win_rate": 0.0,
                "total_trades": 0,
                "profit_factor": 0.0,
                "avg_win": 0.0,
                "avg_loss": 0.0,
                "final_equity": initial_capital,
            }

        pnls = [t["pnl"] for t in trades]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]

        final_equity = equity_curve[-1]["equity"] if equity_curve else initial_capital
        total_return_pct = (final_equity - initial_capital) / initial_capital * 100

        # Sharpe ratio (annualised, assuming 252 trading days)
        if len(equity_curve) > 1:
            eq_vals = [e["equity"] for e in equity_curve]
            returns = pd.Series(eq_vals).pct_change().dropna()
            sharpe = float(returns.mean() / returns.std() * np.sqrt(252)) if returns.std() > 0 else 0.0
            
            # Sortino ratio
            downside_returns = returns[returns < 0]
            downside_std = downside_returns.std()
            sortino = float(returns.mean() / downside_std * np.sqrt(252)) if pd.notna(downside_std) and downside_std > 0 else 0.0
        else:
            sharpe = 0.0
            sortino = 0.0

        # Max drawdown
        if equity_curve:
            eq_series = pd.Series([e["equity"] for e in equity_curve])
            rolling_max = eq_series.cummax()
            drawdown = (eq_series - rolling_max) / rolling_max * 100
            max_drawdown_pct = float(drawdown.min())
        else:
            max_drawdown_pct = 0.0

        # Calmar ratio (Annualized return / Max Drawdown)
        if len(equity_curve) > 0 and max_drawdown_pct < 0:
            years = max(1.0 / 252.0, len(equity_curve) / 252.0)
            if total_return_pct > -100:
                ann_ret = ((1.0 + (total_return_pct / 100.0)) ** (1.0 / years)) - 1.0
            else:
                ann_ret = -1.0
            calmar = float(ann_ret / abs(max_drawdown_pct / 100.0))
        else:
            calmar = 0.0

        if losses and sum(losses) != 0:
            profit_factor = abs(sum(wins) / sum(losses))
        elif wins:
            profit_factor = round(sum(wins), 2)
        else:
            profit_factor = 0.0

        # Institutional metrics: Expectancy, Payoff Ratio, Streak Tracking, Ulcer Index & Monte Carlo Bootstrap (U-218)
        ulcer_index = 0.0
        if equity_curve:
            eq_s = pd.Series([e["equity"] for e in equity_curve], dtype=float)
            dd_s = ((eq_s - eq_s.cummax()) / eq_s.cummax().replace(0, np.nan) * 100.0).fillna(0.0)
            ulcer_index = float(np.sqrt(np.mean(np.square(dd_s))))

        mc_p95_dd = abs(max_drawdown_pct)
        mc_p_ruin = 0.0
        mc_median_ret = total_return_pct
        if len(pnls) >= 5 and initial_capital > 0:
            rng = np.random.default_rng(42)
            pnl_arr = np.asarray(pnls, dtype=float)
            sim_dds = []
            sim_rets = []
            ruin_cnt = 0
            n_sim = 500
            for _ in range(n_sim):
                sampled = rng.choice(pnl_arr, size=len(pnl_arr), replace=True)
                eq_path = initial_capital + np.cumsum(sampled)
                peaks = np.maximum.accumulate(np.insert(eq_path, 0, initial_capital))[1:]
                dds = (peaks - eq_path) / np.maximum(peaks, 1.0) * 100.0
                sim_dds.append(float(np.max(dds)))
                sim_rets.append(float((eq_path[-1] - initial_capital) / initial_capital * 100.0))
                if float(np.min(eq_path)) <= initial_capital * 0.5:
                    ruin_cnt += 1
            mc_p95_dd = float(np.percentile(sim_dds, 95))
            mc_p_ruin = float(ruin_cnt / n_sim * 100.0)
            mc_median_ret = float(np.median(sim_rets))

        max_consec_wins = 0
        max_consec_losses = 0
        cur_consec_wins = 0
        cur_consec_losses = 0
        for p in pnls:
            if p > 0:
                cur_consec_wins += 1
                cur_consec_losses = 0
                if cur_consec_wins > max_consec_wins:
                    max_consec_wins = cur_consec_wins
            elif p < 0:
                cur_consec_losses += 1
                cur_consec_wins = 0
                if cur_consec_losses > max_consec_losses:
                    max_consec_losses = cur_consec_losses

        avg_win_val = sum(wins) / len(wins) if wins else 0.0
        avg_loss_val = sum(losses) / len(losses) if losses else 0.0
        win_rate_val = len(wins) / len(pnls) if pnls else 0.0
        loss_rate_val = len(losses) / len(pnls) if pnls else 0.0
        expectancy = (win_rate_val * avg_win_val) + (loss_rate_val * avg_loss_val)
        payoff_ratio = abs(avg_win_val / avg_loss_val) if avg_loss_val != 0 else round(avg_win_val, 2)

        return {
            "total_return_pct": round(total_return_pct, 2),
            "sharpe_ratio": round(sharpe, 3),
            "sortino_ratio": round(sortino, 3),
            "calmar_ratio": round(calmar, 3),
            "max_drawdown_pct": round(max_drawdown_pct, 2),
            "win_rate": round(win_rate_val, 4),
            "total_trades": len(pnls),
            "profit_factor": round(profit_factor, 3),
            "avg_win": round(avg_win_val, 2),
            "avg_loss": round(avg_loss_val, 2),
            "expectancy_per_trade": round(expectancy, 2),
            "win_loss_ratio": round(payoff_ratio, 2),
            "max_consecutive_wins": max_consec_wins,
            "max_consecutive_losses": max_consec_losses,
            "ulcer_index": round(ulcer_index, 3),
            "mc_p95_max_dd_pct": round(mc_p95_dd, 2),
            "mc_p_ruin_pct": round(mc_p_ruin, 2),
            "mc_median_return_pct": round(mc_median_ret, 2),
            "survivorship_bias_note": "Point-in-time constituent changes prior to listing/delisting are not modeled; interpret >5y backtests conservatively.",
            "final_equity": round(final_equity, 2),
        }

    @staticmethod
    def _rsi_mean_reversion(df: pd.DataFrame, params: dict, capital: float, symbol: str, slippage_pct: float, commission: float) -> dict:
        from ta.momentum import RSIIndicator
        rsi_buy = params.get("rsi_buy", 30)
        rsi_sell = params.get("rsi_sell", 70)
        qty = params.get("quantity", 10)

        df["rsi"] = RSIIndicator(df["Close"], window=14).rsi()
        df = df.dropna()

        trades, equity_curve = [], []
        position = None
        equity = capital

        for i, (ts, row) in enumerate(df.iterrows()):
            rsi_val = row["rsi"]
            price = float(row["Close"])

            if position is None and rsi_val < rsi_buy:
                entry = price * (1 + slippage_pct)
                position = {"entry": entry, "qty": qty, "entry_date": ts.isoformat()}

            elif position is not None and rsi_val > rsi_sell:
                exit_p = price * (1 - slippage_pct)
                pnl = (exit_p - position["entry"]) * position["qty"] - commission * 2
                equity += pnl
                trades.append({"entry": position["entry"], "exit": exit_p, "pnl": pnl, "entry_date": position["entry_date"], "exit_date": ts.isoformat()})
                position = None

            # Mark to market for daily equity curve
            cur_pnl = ((price * (1 - slippage_pct) - position["entry"]) * position["qty"] - commission * 2) if position else 0.0
            equity_curve.append({"date": ts.isoformat(), "equity": round(equity + cur_pnl, 2)})

        # Close any lingering open position at final candle
        if position is not None and not df.empty:
            final_ts = df.index[-1].isoformat()
            final_price = float(df["Close"].iloc[-1])
            exit_p = final_price * (1 - slippage_pct)
            pnl = (exit_p - position["entry"]) * position["qty"] - commission * 2
            equity += pnl
            trades.append({"entry": position["entry"], "exit": exit_p, "pnl": pnl, "entry_date": position["entry_date"], "exit_date": final_ts})
            if equity_curve:
                equity_curve[-1]["equity"] = round(equity, 2)

        metrics = BacktestEngine._compute_metrics(trades, equity_curve, capital)
        return {"symbol": symbol, "strategy": "rsi_mean_reversion", "params": params, "metrics": metrics, "trades": trades[-20:], "equity_curve": equity_curve}

    @staticmethod
    def _ema_crossover(df: pd.DataFrame, params: dict, capital: float, symbol: str, slippage_pct: float, commission: float) -> dict:
        from ta.trend import EMAIndicator
        fast = params.get("fast_ema", 9)
        slow = params.get("slow_ema", 21)
        qty = params.get("quantity", 10)

        df[f"ema_{fast}"] = EMAIndicator(df["Close"], window=fast).ema_indicator()
        df[f"ema_{slow}"] = EMAIndicator(df["Close"], window=slow).ema_indicator()
        df = df.dropna()

        trades, equity_curve = [], []
        position = None
        equity = capital

        prev_fast = prev_slow = None
        for ts, row in df.iterrows():
            cur_fast = float(row[f"ema_{fast}"])
            cur_slow = float(row[f"ema_{slow}"])
            price = float(row["Close"])

            if prev_fast and prev_slow:
                crossed_up = prev_fast <= prev_slow and cur_fast > cur_slow
                crossed_down = prev_fast >= prev_slow and cur_fast < cur_slow

                if position is None and crossed_up:
                    entry = price * (1 + slippage_pct)
                    position = {"entry": entry, "qty": qty, "entry_date": ts.isoformat()}

                elif position is not None and crossed_down:
                    exit_p = price * (1 - slippage_pct)
                    pnl = (exit_p - position["entry"]) * position["qty"] - commission * 2
                    equity += pnl
                    trades.append({"entry": position["entry"], "exit": exit_p, "pnl": pnl, "entry_date": position["entry_date"], "exit_date": ts.isoformat()})
                    position = None

            prev_fast, prev_slow = cur_fast, cur_slow

            # Mark to market daily equity curve
            cur_pnl = ((price * (1 - slippage_pct) - position["entry"]) * position["qty"] - commission * 2) if position else 0.0
            equity_curve.append({"date": ts.isoformat(), "equity": round(equity + cur_pnl, 2)})

        # Close any lingering open position at final candle
        if position is not None and not df.empty:
            final_ts = df.index[-1].isoformat()
            final_price = float(df["Close"].iloc[-1])
            exit_p = final_price * (1 - slippage_pct)
            pnl = (exit_p - position["entry"]) * position["qty"] - commission * 2
            equity += pnl
            trades.append({"entry": position["entry"], "exit": exit_p, "pnl": pnl, "entry_date": position["entry_date"], "exit_date": final_ts})
            if equity_curve:
                equity_curve[-1]["equity"] = round(equity, 2)

        metrics = BacktestEngine._compute_metrics(trades, equity_curve, capital)
        return {"symbol": symbol, "strategy": "ema_crossover", "params": params, "metrics": metrics, "trades": trades[-20:], "equity_curve": equity_curve}

    @staticmethod
    def _macd_signal(df: pd.DataFrame, params: dict, capital: float, symbol: str, slippage_pct: float, commission: float) -> dict:
        from ta.trend import MACD
        qty = params.get("quantity", 10)

        macd_indicator = MACD(df["Close"], window_slow=26, window_fast=12, window_sign=9)
        df["hist"] = macd_indicator.macd_diff()
        df = df.dropna()

        trades, equity_curve = [], []
        position = None
        equity = capital

        prev_hist = None
        for ts, row in df.iterrows():
            hist = float(row["hist"])
            price = float(row["Close"])

            if prev_hist is not None:
                if position is None and prev_hist < 0 and hist > 0:
                    entry = price * (1 + slippage_pct)
                    position = {"entry": entry, "qty": qty, "entry_date": ts.isoformat()}
                elif position is not None and prev_hist > 0 and hist < 0:
                    exit_p = price * (1 - slippage_pct)
                    pnl = (exit_p - position["entry"]) * position["qty"] - commission * 2
                    equity += pnl
                    trades.append({"entry": position["entry"], "exit": exit_p, "pnl": pnl, "entry_date": position["entry_date"], "exit_date": ts.isoformat()})
                    position = None

            prev_hist = hist

            # Mark to market daily equity curve
            cur_pnl = ((price * (1 - slippage_pct) - position["entry"]) * position["qty"] - commission * 2) if position else 0.0
            equity_curve.append({"date": ts.isoformat(), "equity": round(equity + cur_pnl, 2)})

        # Close any lingering open position at final candle
        if position is not None and not df.empty:
            final_ts = df.index[-1].isoformat()
            final_price = float(df["Close"].iloc[-1])
            exit_p = final_price * (1 - slippage_pct)
            pnl = (exit_p - position["entry"]) * position["qty"] - commission * 2
            equity += pnl
            trades.append({"entry": position["entry"], "exit": exit_p, "pnl": pnl, "entry_date": position["entry_date"], "exit_date": final_ts})
            if equity_curve:
                equity_curve[-1]["equity"] = round(equity, 2)

        metrics = BacktestEngine._compute_metrics(trades, equity_curve, capital)
        return {"symbol": symbol, "strategy": "macd_signal", "params": params, "metrics": metrics, "trades": trades[-20:], "equity_curve": equity_curve}

    @staticmethod
    def _ai_machine_learning(df: pd.DataFrame, params: dict, capital: float, symbol: str, slippage_pct: float, commission: float) -> dict:
        from ta.momentum import RSIIndicator, StochasticOscillator
        from ta.trend import MACD, EMAIndicator, SMAIndicator, ADXIndicator, CCIIndicator
        from ta.volatility import BollingerBands, AverageTrueRange
        from backend.services.ai_engine import ai_engine_service

        qty_mode = params.get("qty_mode", "atr") # "fixed" or "atr"
        fixed_qty = int(params.get("quantity", 10))
        risk_pct = float(params.get("risk_pct", 0.02)) # 2% risk per trade if atr mode
        confidence_threshold = float(params.get("confidence_threshold", 0.58)) # Directional edge threshold (0.50 - 0.70)

        df["rsi_14"] = RSIIndicator(df["Close"], window=14).rsi()
        
        macd_indicator = MACD(df["Close"])
        df["macd"] = macd_indicator.macd()
        df["macd_hist"] = macd_indicator.macd_diff()
        
        df["ema_9"] = EMAIndicator(df["Close"], window=9).ema_indicator()
        df["ema_21"] = EMAIndicator(df["Close"], window=21).ema_indicator()
        df["ema_50"] = EMAIndicator(df["Close"], window=min(50, max(10, len(df) // 4))).ema_indicator()
        df["sma_200"] = SMAIndicator(df["Close"], window=min(200, max(20, len(df) // 2))).sma_indicator()
        
        bb = BollingerBands(df["Close"], window=20, window_dev=2)
        df["bb_upper"] = bb.bollinger_hband()
        df["bb_lower"] = bb.bollinger_lband()
        df["bb_mid"] = bb.bollinger_mavg()
        
        adx = ADXIndicator(df["High"], df["Low"], df["Close"], window=14)
        df["adx_14"] = adx.adx()
        
        atr = AverageTrueRange(df["High"], df["Low"], df["Close"], window=14)
        df["atr"] = atr.average_true_range()
        
        stoch = StochasticOscillator(df["High"], df["Low"], df["Close"], window=14, smooth_window=3)
        df["stoch_k"] = stoch.stoch()
        
        cci = CCIIndicator(df["High"], df["Low"], df["Close"], window=20)
        df["cci_20"] = cci.cci()
        
        df["vol_sma_20"] = SMAIndicator(df["Volume"], window=20).sma_indicator()
        
        df = df.dropna()

        trades, equity_curve = [], []
        position = None
        equity = capital

        for ts, row in df.iterrows():
            indicators = {
                "close": float(row["Close"]),
                "volume": float(row["Volume"]),
                "rsi_14": float(row["rsi_14"]),
                "macd": {"macd": float(row["macd"]), "histogram": float(row["macd_hist"])},
                "ema_9": float(row["ema_9"]),
                "ema_21": float(row["ema_21"]),
                "ema_50": float(row["ema_50"]),
                "sma_200": float(row["sma_200"]),
                "bb": {"upper": float(row["bb_upper"]), "lower": float(row["bb_lower"]), "middle": float(row["bb_mid"])},
                "adx_14": float(row["adx_14"]),
                "stoch_k": float(row["stoch_k"]),
                "cci_20": float(row["cci_20"]),
                "atr_14": float(row["atr"]),
                "vol_sma_20": float(row["vol_sma_20"])
            }
            
            ai_result = ai_engine_service.score(indicators, symbol, compute_shap=False)
            score = ai_result.get("score", "HOLD")
            probs = ai_result.get("probabilities", {})
            p_buy = float(probs.get("buy", 0.0) or 0.0)
            p_sell = float(probs.get("sell", 0.0) or 0.0)
            p_hold = float(probs.get("hold", 0.0) or 0.0)
            denom = p_buy + p_sell + 1e-8
            directional_buy = p_buy / denom
            directional_sell = p_sell / denom

            is_buy = (score == "BUY") or (directional_buy >= confidence_threshold and p_buy >= 0.20)
            is_sell = (score == "SELL") or (directional_sell >= confidence_threshold and p_sell >= 0.20)
            
            price = float(row["Close"])
            current_atr = float(row["atr"]) if float(row["atr"]) > 0 else 1.0

            if qty_mode == "atr":
                risk_amount = equity * risk_pct
                stop_distance = current_atr * 1.5
                qty = int(risk_amount / stop_distance) if stop_distance > 0 else fixed_qty
                if qty == 0: qty = 1
            else:
                qty = fixed_qty

            if position is None:
                if is_buy:
                    entry = price * (1 + slippage_pct)
                    sl = entry - (current_atr * 1.5)
                    position = {"entry": entry, "qty": qty, "entry_date": ts.isoformat(), "highest_price": entry, "sl": sl}
            else:
                if price > position["highest_price"]:
                    position["highest_price"] = price
                    new_sl = price - (current_atr * 1.5)
                    if new_sl > position["sl"]:
                        position["sl"] = new_sl

                if is_sell or price <= position["sl"]:
                    exit_p = price * (1 - slippage_pct)
                    pnl = (exit_p - position["entry"]) * position["qty"] - commission * 2
                    equity += pnl
                    trades.append({"entry": position["entry"], "exit": exit_p, "pnl": pnl, "entry_date": position["entry_date"], "exit_date": ts.isoformat()})
                    position = None

            # Mark to market daily equity curve
            cur_pnl = ((price * (1 - slippage_pct) - position["entry"]) * position["qty"] - commission * 2) if position else 0.0
            equity_curve.append({"date": ts.isoformat(), "equity": round(equity + cur_pnl, 2)})

        # Close any lingering open position at final candle
        if position is not None and not df.empty:
            final_ts = df.index[-1].isoformat()
            final_price = float(df["Close"].iloc[-1])
            exit_p = final_price * (1 - slippage_pct)
            pnl = (exit_p - position["entry"]) * position["qty"] - commission * 2
            equity += pnl
            trades.append({"entry": position["entry"], "exit": exit_p, "pnl": pnl, "entry_date": position["entry_date"], "exit_date": final_ts})
            if equity_curve:
                equity_curve[-1]["equity"] = round(equity, 2)

        metrics = BacktestEngine._compute_metrics(trades, equity_curve, capital)
        return {"symbol": symbol, "strategy": "ai_machine_learning", "params": params, "metrics": metrics, "trades": trades[-20:], "equity_curve": equity_curve}

    @staticmethod
    def _supertrend_trend_rider(df: pd.DataFrame, params: dict, capital: float, symbol: str, slippage_pct: float, commission: float) -> dict:
        """
        SuperTrend Trend Rider (ATR Volatility Trend Following).
        Enters when price is above 200 EMA and SuperTrend turns bullish.
        Uses dynamic ATR trailing stop loss to lock in runaway profits.
        """
        from ta.trend import EMAIndicator
        from ta.volatility import AverageTrueRange
        from backend.services.indicators import calculate_supertrend

        period = int(params.get("period", 10))
        multiplier = float(params.get("multiplier", 3.0))
        qty = int(params.get("quantity", 10))

        st_df = calculate_supertrend(df, period=period, multiplier=multiplier)
        df["supertrend"] = st_df["SuperTrend"]
        df["direction"] = st_df["Direction"]
        df["ema_200"] = EMAIndicator(df["Close"], window=min(200, max(20, len(df) // 2))).ema_indicator()
        df["atr"] = AverageTrueRange(high=df["High"], low=df["Low"], close=df["Close"], window=14).average_true_range()
        df = df.dropna()

        trades, equity_curve = [], []
        position = None
        equity = capital
        prev_dir = 0

        for ts, row in df.iterrows():
            price = float(row["Close"])
            cur_dir = int(row["direction"])
            ema_200 = float(row["ema_200"])
            atr = float(row["atr"]) if float(row["atr"]) > 0 else 1.0

            # Entry: SuperTrend flips from -1 (bearish) to 1 (bullish) and price > EMA 200
            if position is None:
                if cur_dir == 1 and prev_dir == -1 and price > ema_200:
                    entry = price * (1 + slippage_pct)
                    sl = entry - (1.5 * atr)
                    position = {
                        "entry": entry,
                        "qty": qty,
                        "entry_date": ts.isoformat(),
                        "highest_price": entry,
                        "sl": sl,
                    }
            else:
                # Update trailing stop on winning trends
                if price > position["highest_price"]:
                    position["highest_price"] = price
                    new_sl = price - (1.5 * atr)
                    if new_sl > position["sl"]:
                        position["sl"] = new_sl

                # Exit condition: SuperTrend flips bearish (-1) OR trailing stop is hit
                if cur_dir == -1 or price <= position["sl"]:
                    exit_p = price * (1 - slippage_pct)
                    pnl = (exit_p - position["entry"]) * position["qty"] - commission * 2
                    equity += pnl
                    trades.append({
                        "entry": position["entry"],
                        "exit": exit_p,
                        "pnl": pnl,
                        "entry_date": position["entry_date"],
                        "exit_date": ts.isoformat(),
                    })
                    position = None

            prev_dir = cur_dir

            # Mark to market equity curve
            cur_pnl = ((price * (1 - slippage_pct) - position["entry"]) * position["qty"] - commission * 2) if position else 0.0
            equity_curve.append({"date": ts.isoformat(), "equity": round(equity + cur_pnl, 2)})

        # Close lingering open position
        if position is not None and not df.empty:
            final_ts = df.index[-1].isoformat()
            final_price = float(df["Close"].iloc[-1])
            exit_p = final_price * (1 - slippage_pct)
            pnl = (exit_p - position["entry"]) * position["qty"] - commission * 2
            equity += pnl
            trades.append({
                "entry": position["entry"],
                "exit": exit_p,
                "pnl": pnl,
                "entry_date": position["entry_date"],
                "exit_date": final_ts,
            })
            if equity_curve:
                equity_curve[-1]["equity"] = round(equity, 2)

        metrics = BacktestEngine._compute_metrics(trades, equity_curve, capital)
        return {
            "symbol": symbol,
            "strategy": "supertrend_trend_rider",
            "params": params,
            "metrics": metrics,
            "trades": trades[-20:],
            "equity_curve": equity_curve,
        }

    @staticmethod
    def _smc_liquidity_fvg(df: pd.DataFrame, params: dict, capital: float, symbol: str, slippage_pct: float, commission: float) -> dict:
        """
        Smart Money Concepts (SMC) Institutional FVG Hunter.
        Identifies unmitigated Fair Value Gaps in established trends.
        Enters upon pullback into FVG zone with tight stop and asymmetric 2.5R target.
        """
        from ta.trend import EMAIndicator
        from ta.volatility import AverageTrueRange

        qty = int(params.get("quantity", 10))
        rr_multiplier = float(params.get("risk_reward", 2.5))
        min_gap_pct = float(params.get("gap_pct", 0.3))

        df["ema_50"] = EMAIndicator(df["Close"], window=min(50, len(df))).ema_indicator()
        df["ema_200"] = EMAIndicator(df["Close"], window=min(200, len(df))).ema_indicator()
        df["atr"] = AverageTrueRange(high=df["High"], low=df["Low"], close=df["Close"], window=14).average_true_range()
        df = df.dropna()

        trades, equity_curve = [], []
        position = None
        equity = capital
        active_fvgs = []

        for i in range(2, len(df)):
            ts = df.index[i]
            row = df.iloc[i]
            price = float(row["Close"])
            high_price = float(row["High"])
            low_price = float(row["Low"])
            ema_50 = float(row["ema_50"])
            ema_200 = float(row["ema_200"])

            # 1. Detect new Bullish FVG formed at i-1: candle[i-2].high < candle[i].low
            c1_high = float(df.iloc[i-2]["High"])
            c3_low = float(df.iloc[i]["Low"])
            c2_close = float(df.iloc[i-1]["Close"])
            if c2_close > 0 and c3_low > c1_high:
                gap_size = c3_low - c1_high
                gap_pct = (gap_size / c2_close) * 100.0
                if gap_pct >= min_gap_pct and ema_50 > ema_200:
                    active_fvgs.append({
                        "top": c3_low,
                        "bottom": c1_high,
                        "created_idx": i,
                    })

            # 2. Check position exits (Conservative SL-First Ordering U-215)
            if position is not None:
                if low_price <= position["sl"]:
                    exit_p = position["sl"] * (1 - slippage_pct)
                    pnl = (exit_p - position["entry"]) * position["qty"] - commission * 2
                    equity = max(0.0, equity + pnl)
                    trades.append({
                        "entry": position["entry"],
                        "exit": exit_p,
                        "pnl": pnl,
                        "entry_date": position["entry_date"],
                        "exit_date": ts.isoformat(),
                        "outcome": "SL_HIT",
                    })
                    position = None
                elif high_price >= position["target"]:
                    exit_p = position["target"] * (1 - slippage_pct)
                    pnl = (exit_p - position["entry"]) * position["qty"] - commission * 2
                    equity = max(0.0, equity + pnl)
                    trades.append({
                        "entry": position["entry"],
                        "exit": exit_p,
                        "pnl": pnl,
                        "entry_date": position["entry_date"],
                        "exit_date": ts.isoformat(),
                        "outcome": "TARGET_HIT",
                    })
                    position = None

            # 3. Check entry into active FVG zone
            if position is None and active_fvgs:
                surviving_fvgs = []
                for fvg in active_fvgs:
                    if low_price <= fvg["top"] and low_price >= fvg["bottom"] and position is None:
                        entry = price * (1 + slippage_pct)
                        sl = fvg["bottom"] * 0.995
                        risk = entry - sl
                        if risk > 0:
                            target = entry + (rr_multiplier * risk)
                            position = {
                                "entry": entry,
                                "qty": qty,
                                "entry_date": ts.isoformat(),
                                "sl": sl,
                                "target": target,
                            }
                    elif low_price < fvg["bottom"]:
                        pass  # Invalidated/mitigated
                    else:
                        surviving_fvgs.append(fvg)
                active_fvgs = surviving_fvgs

            cur_pnl = ((price * (1 - slippage_pct) - position["entry"]) * position["qty"] - commission * 2) if position else 0.0
            equity_curve.append({"date": ts.isoformat(), "equity": round(equity + cur_pnl, 2)})

        # Close open position at end
        if position is not None and not df.empty:
            final_ts = df.index[-1].isoformat()
            final_price = float(df["Close"].iloc[-1])
            exit_p = final_price * (1 - slippage_pct)
            pnl = (exit_p - position["entry"]) * position["qty"] - commission * 2
            equity += pnl
            trades.append({
                "entry": position["entry"],
                "exit": exit_p,
                "pnl": pnl,
                "entry_date": position["entry_date"],
                "exit_date": final_ts,
            })
            if equity_curve:
                equity_curve[-1]["equity"] = round(equity, 2)

        metrics = BacktestEngine._compute_metrics(trades, equity_curve, capital)
        return {
            "symbol": symbol,
            "strategy": "smc_liquidity_fvg",
            "params": params,
            "metrics": metrics,
            "trades": trades[-20:],
            "equity_curve": equity_curve,
        }

    @staticmethod
    def _options_iron_condor(df: pd.DataFrame, params: dict, capital: float, symbol: str, slippage_pct: float, commission: float) -> dict:
        """
        U-217: Black-Scholes 5-trading-day Weekly Iron Condor Backtest Simulator.
        Sells ±1.2 sigma OTM strangle & buys ±2.2 sigma protective wings, deducting statutory options costs.
        """
        from backend.services.options_engine import BlackScholesEngine, OptionsChainGenerator

        lots = max(1, int(params.get("lots", 1)))
        lot_size = OptionsChainGenerator.get_lot_size(symbol, float(df["Close"].iloc[-1]) if len(df) else 1000.0)
        qty = lots * lot_size

        closes = df["Close"].astype(float)
        hv20 = closes.pct_change().rolling(20, min_periods=10).std() * np.sqrt(252)
        trades, equity_curve = [], []
        equity = float(capital)
        i = 25
        while i + 5 < len(df):
            spot_in = float(closes.iloc[i])
            sigma = float(np.clip(hv20.iloc[i] if pd.notna(hv20.iloc[i]) else 0.16, 0.10, 0.45))
            T_in = 5.0 / 252.0
            wing_1 = sigma * spot_in * np.sqrt(T_in) * 1.2
            wing_2 = sigma * spot_in * np.sqrt(T_in) * 2.2
            sc = spot_in + wing_1
            lc = spot_in + wing_2
            sp = max(1.0, spot_in - wing_1)
            lp = max(1.0, spot_in - wing_2)

            cr_ce = BlackScholesEngine.call_price(spot_in, sc, T_in, 0.065, sigma) - BlackScholesEngine.call_price(spot_in, lc, T_in, 0.065, sigma)
            cr_pe = BlackScholesEngine.put_price(spot_in, sp, T_in, 0.065, sigma) - BlackScholesEngine.put_price(spot_in, lp, T_in, 0.065, sigma)
            net_credit = max(0.5, cr_ce + cr_pe)

            spot_out = float(closes.iloc[i + 5])
            payoff_ce = max(0.0, spot_out - sc) - max(0.0, spot_out - lc)
            payoff_pe = max(0.0, sp - spot_out) - max(0.0, lp - spot_out)
            gross_pnl = (net_credit - payoff_ce - payoff_pe) * qty
            charges = OptionsChainGenerator.calculate_fno_statutory_charges(
                [
                    {"action": "SELL", "type": "CE", "strike": sc, "price": max(1.0, cr_ce)},
                    {"action": "BUY", "type": "CE", "strike": lc, "price": 1.0},
                    {"action": "SELL", "type": "PE", "strike": sp, "price": max(1.0, cr_pe)},
                    {"action": "BUY", "type": "PE", "strike": lp, "price": 1.0},
                ],
                lot_size=lot_size,
                lots=lots,
                instrument_type="OPT",
            )
            net_pnl = gross_pnl - float(charges.get("total_inr", commission * 4))
            equity = max(0.0, equity + net_pnl)
            trades.append({
                "entry": round(net_credit, 2),
                "exit": round(payoff_ce + payoff_pe, 2),
                "pnl": round(net_pnl, 2),
                "entry_date": df.index[i].isoformat(),
                "exit_date": df.index[i + 5].isoformat(),
                "outcome": "CONDOR_WIN" if net_pnl > 0 else "CONDOR_LOSS",
            })
            equity_curve.append({"date": df.index[i + 5].isoformat(), "equity": round(equity, 2)})
            i += 5

        return {
            "symbol": symbol,
            "strategy": "options_iron_condor",
            "params": params,
            "metrics": BacktestEngine._compute_metrics(trades, equity_curve, capital),
            "trades": trades,
            "equity_curve": equity_curve,
        }

backtest_engine = BacktestEngine()

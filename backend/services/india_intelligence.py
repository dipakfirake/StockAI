"""
India Intelligence Service — Phase 10 Module

Provides:
- Market regime detection (Nifty 50 + India VIX + Breadth)
- Sector rotation analysis
- FII/DII flow signals
- India VIX fear gauge
- Earnings season detection
- RBI event calendar awareness
- Market breadth signals

This is the India-specific intelligence layer described in the MASTER_PROMPT.
"""

from __future__ import annotations

from datetime import datetime, date, timezone
from typing import Optional

from backend.data.ingestion.nse_scraper import nse_scraper
from backend.services.market_data import market_data_service
from backend.services.indicators import indicator_service
from backend.services.signals import signal_engine
from backend.core.logging_config import get_logger

logger = get_logger(__name__)

# RBI MPC meeting dates 2026 (approximate — update based on official schedule)
RBI_MPC_DATES_2026 = [
    "2026-02-07", "2026-04-09", "2026-06-06",
    "2026-08-08", "2026-10-09", "2026-12-05",
]

# NSE F&O expiry dates (last Thursday of month)
# Add monthly expiry dates here
NSE_EXPIRY_DATES_2026 = [
    "2026-01-29", "2026-02-26", "2026-03-26",
    "2026-04-30", "2026-05-28", "2026-06-25",
    "2026-07-30", "2026-08-27", "2026-09-24",
    "2026-10-29", "2026-11-26", "2026-12-31",
]

# NSE budget day (usually February 1)
BUDGET_DATES_2026 = ["2026-02-01"]


class IndiaIntelligenceService:
    """
    India-specific market intelligence.
    Combines macro regime, VIX, breadth, sector rotation into a unified view.
    """

    @staticmethod
    async def get_comprehensive_regime() -> dict:
        """
        Compute a comprehensive market regime assessment combining:
        - Nifty 50 technical trend
        - India VIX fear gauge
        - Market breadth (advance/decline)
        - Sector rotation strength
        """
        cache_key = "market:india_intelligence:v2"
        try:
            from backend.core.cache_manager import cache_manager
            from backend.core.cache import cache_get, cache_set
            cached = await cache_get(cache_key)
            if isinstance(cached, dict) and cached.get("regime"):
                return cached
            return await cache_manager.single_flight.execute(
                cache_key, lambda: IndiaIntelligenceService._compute_comprehensive_regime(cache_key)
            )
        except Exception:
            return await IndiaIntelligenceService._compute_comprehensive_regime(cache_key)

    @staticmethod
    async def _compute_comprehensive_regime(cache_key: str = "market:india_intelligence:v2") -> dict:
        try:
            from backend.core.cache import cache_get
            recheck = await cache_get(cache_key)
            if isinstance(recheck, dict) and recheck.get("regime"):
                return recheck
        except Exception:
            pass

        regime_data = {}
        signals = []
        bullish_count = 0
        bearish_count = 0

        # 1. Nifty 50 technical trend
        try:
            nifty_candles = await market_data_service.fetch_candles("^NSEI", "1d", limit=250)
            if len(nifty_candles) >= 50:
                indicators = indicator_service.compute_all(nifty_candles)
                nifty_signals = signal_engine.evaluate(indicators, "^NSEI")
                if nifty_signals:
                    sig = nifty_signals[0]
                    score = sig.get("score", 0)
                    regime_data["nifty_trend"] = {
                        "signal": sig.get("type"),
                        "score": score,
                        "reason": sig.get("reason", ""),
                        "ema_50": indicators.get("ema_50"),
                        "ema_200": indicators.get("ema_200"),
                        "rsi_14": indicators.get("rsi_14"),
                    }
                    if score > 0:
                        bullish_count += 1
                    elif score < 0:
                        bearish_count += 1
                    signals.append({
                        "source": "Nifty 50 Technical",
                        "direction": "bullish" if score > 0 else "bearish" if score < 0 else "neutral",
                        "detail": sig.get("reason", "")[:120],
                    })
        except Exception as e:
            logger.error(f"Nifty trend computation failed: {e}")

        # 2. India VIX (via Fyers API)
        try:
            quote = await market_data_service.fetch_quote("^INDIAVIX")
            if quote and quote.get("price", 0) > 0:
                vix_val = quote["price"]
                vix_direction = "bearish" if vix_val > 22 else "bullish" if vix_val < 14 else "neutral"
                vix_data = {
                    "vix": vix_val,
                    "regime_signal": vix_direction,
                    "interpretation": f"India VIX at {vix_val:.2f}"
                }
                regime_data["india_vix"] = vix_data
                if vix_direction == "bullish":
                    bullish_count += 1
                elif vix_direction == "bearish":
                    bearish_count += 1
                signals.append({
                    "source": "India VIX",
                    "direction": vix_direction,
                    "detail": f"India VIX at {vix_val:.2f} ({quote.get('change_pct', 0.0):+.2f}%)",
                })
        except Exception as e:
            logger.error(f"VIX fetch failed: {e}")

        # 3. Market breadth (via Fyers Top Active Sample)
        try:
            nifty_sample = ["RELIANCE.NS", "TCS.NS", "HDFCBANK.NS", "ICICIBANK.NS", "INFY.NS", "ITC.NS", "SBIN.NS", "BHARTIARTL.NS", "LT.NS", "AXISBANK.NS"]
            quotes = await market_data_service.fetch_quotes_bulk(nifty_sample)
            adv = sum(1 for q in quotes.values() if q.get("change", 0) > 0)
            dec = sum(1 for q in quotes.values() if q.get("change", 0) < 0)
            ratio = round(adv / (dec if dec > 0 else 1), 2)
            bdir = "bullish" if ratio > 1.2 else "bearish" if ratio < 0.8 else "neutral"
            pct_200 = None
            try:
                from backend.api.market import compute_real_pct_above_200ema
                pct_200 = await compute_real_pct_above_200ema(nifty_sample)
            except Exception:
                pct_200 = None
            breadth = {
                "advancing": adv,
                "declining": dec,
                "advance_decline_ratio": ratio,
                "pct_above_200ema": pct_200 if pct_200 is not None else round((adv / max(1, len(quotes))) * 100.0, 1),
                "pct_above_200ema_estimated": pct_200 is None,
                "breadth_signal": bdir,
            }
            regime_data["market_breadth"] = breadth
            if bdir == "bullish":
                bullish_count += 1
            elif bdir == "bearish":
                bearish_count += 1
            signals.append({
                "source": "Market Breadth",
                "direction": bdir,
                "detail": f"Advancing: {adv}, Declining: {dec} (A/D Ratio: {ratio})",
            })
        except Exception as e:
            logger.error(f"Breadth fetch failed: {e}")

        # 4. Sector rotation (all 11 sectoral indices via bulk quote + optional RRG context)
        try:
            from backend.services.regime_engine import ALL_SECTOR_INDICES
            sector_symbols = [s["symbol"] for s in ALL_SECTOR_INDICES]
            sec_name_map = {s["symbol"]: s["name"] for s in ALL_SECTOR_INDICES}
            sector_quotes = await market_data_service.fetch_quotes_bulk(sector_symbols)
            sectors = [
                {"name": sec_name_map.get(s, s), "symbol": s, "change_pct": q.get("change_pct", 0.0)}
                for s, q in sector_quotes.items()
            ]
            sectors.sort(key=lambda x: x.get("change_pct", 0.0), reverse=True)
            if sectors:
                regime_data["sector_rotation"] = sectors
                avg_change = sum(s.get("change_pct", 0) for s in sectors) / len(sectors)
                sdir = "bullish" if avg_change > 0.3 else "bearish" if avg_change < -0.3 else "neutral"
                if sdir == "bullish":
                    bullish_count += 1
                elif sdir == "bearish":
                    bearish_count += 1
                signals.append({
                    "source": "Sector Rotation",
                    "direction": sdir,
                    "detail": f"Avg sector change: {avg_change:+.2f}%. Leading: {sectors[0]['name']} ({sectors[0]['change_pct']:+.1f}%)",
                })
        except Exception as e:
            logger.error(f"Sector fetch failed: {e}")

        # 5. Global overnight macro & rolling dynamic calendar events (`U-037`, `U-038`, `U-040`, `U-045`)
        try:
            from backend.services.regime_engine import assess_global_macro_overlay, analyze_multi_factor_vix, classify_4state_macro_regime
            global_macro = await assess_global_macro_overlay()
            regime_data["global_macro"] = global_macro
            v_block = regime_data.get("india_vix") or {}
            nt_block = regime_data.get("nifty_trend") or {}
            mb_block = regime_data.get("market_breadth") or {}
            v_multi = analyze_multi_factor_vix([], spot_vix=v_block.get("vix"))
            last_n_close = float(nifty_candles[-1].get("close") or 0.0) if "nifty_candles" in locals() and nifty_candles else 0.0
            n_ema21 = float(indicators.get("ema_21") or 0.0) if "indicators" in locals() and isinstance(indicators, dict) else 0.0
            n_ema50 = float(nt_block.get("ema_50") or 0.0)
            n_adx = float(indicators.get("adx_14") or 22.0) if "indicators" in locals() and isinstance(indicators, dict) else 22.0
            q_cls = classify_4state_macro_regime(
                nifty_close=last_n_close,
                nifty_ema20=n_ema21,
                nifty_ema50=n_ema50,
                nifty_adx=n_adx,
                vix_info=v_multi,
                breadth_info={"pct_above_50ema": mb_block.get("pct_above_200ema")},
                benchmark_bars=nifty_candles if "nifty_candles" in locals() else None,
            )
            regime_data["quant_regime_details"] = q_cls
        except Exception:
            q_cls = {"quant_regime": "BULL_TREND", "crash_lock_active": False}

        events = IndiaIntelligenceService.get_today_events()
        regime_data["calendar_events"] = events
        if events:
            signals.append({
                "source": "Market Events",
                "direction": "neutral",
                "detail": f"Events today: {', '.join(e['name'] for e in events)}",
            })

        # Compute composite regime
        total_signals = bullish_count + bearish_count
        if total_signals == 0:
            regime, confidence = "SIDEWAYS", 0.50
        elif bullish_count > bearish_count * 1.5:
            regime, confidence = "BULLISH", min(0.9, 0.5 + bullish_count * 0.1)
        elif bearish_count > bullish_count * 1.5:
            regime, confidence = "BEARISH", min(0.9, 0.5 + bearish_count * 0.1)
        elif bullish_count > bearish_count:
            regime, confidence = "BULLISH", 0.60
        elif bearish_count > bullish_count:
            regime, confidence = "BEARISH", 0.60
        else:
            regime, confidence = "SIDEWAYS", 0.50

        payload = {
            "regime": regime,
            "quant_regime": q_cls.get("quant_regime", "BULL_TREND") if isinstance(q_cls, dict) else "BULL_TREND",
            "crash_lock_active": bool(q_cls.get("crash_lock_active", False)) if isinstance(q_cls, dict) else False,
            "confidence": round(confidence, 2),
            "bullish_signals": bullish_count,
            "bearish_signals": bearish_count,
            "signals": signals,
            "detail": regime_data,
            "is_market_open": nse_scraper.is_market_open(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            from backend.core.cache import cache_set
            ttl = 60 if nse_scraper.is_market_open() else 300
            await cache_set(cache_key, payload, ttl=ttl)
        except Exception:
            pass
        return payload

    @staticmethod
    def get_today_events() -> list[dict]:
        """Generate dynamic Indian macro, expiry, RBI MPC, CPI, rebalance & holiday events (`U-040`, `U-048`)."""
        from backend.services.expiry_calendar import get_macro_calendar_events
        return get_macro_calendar_events()

    @staticmethod
    async def get_sector_heatmap() -> list[dict]:
        """Get sector performance for heatmap display."""
        return await nse_scraper.fetch_sector_performance()


india_intelligence = IndiaIntelligenceService()

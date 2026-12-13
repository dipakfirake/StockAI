import asyncio
import os
from typing import Dict, List, Optional
from datetime import datetime

from backend.core.logging_config import get_logger
from backend.services.market_data import market_data_service
from backend.services.indicators import indicator_service, candles_to_df

logger = get_logger(__name__)


class SMC_Engine:
    """
    Smart Money Concepts Engine — v2 (High-Profit Edition).
    Uses DAILY candles to find wide, significant Fair Value Gaps.
    Adds confluence scoring (RSI + Volume + EMA) for accuracy.
    Calculates realistic profit targets and risk/reward ratios.
    """

    def __init__(self):
        self.daily_watchlist: Dict = {}
        self.daily_context: Dict = {}
        self.market_regime: Dict = {"bull20": True, "deep_bear": False, "ret_20d": 0.0}
        self.last_generated_date = None

    def calculate_fvg(self, candles: List[dict], min_gap_pct: float = 0.3) -> List[Dict]:
        """
        Calculate Fair Value Gaps from DAILY candles.
        Only keeps gaps wider than min_gap_pct % of price (filters out noise).
        Also filters out gaps that have already been mitigated (filled) by subsequent price action.
        """
        fvgs = []
        if len(candles) < 5:
            return fvgs

        for i in range(2, len(candles)):
            c1_high = candles[i - 2].get("high", 0)
            c1_low = candles[i - 2].get("low", 0)
            c2_close = candles[i - 1].get("close", 0)
            c3_high = candles[i].get("high", 0)
            c3_low = candles[i].get("low", 0)
            mid_time = candles[i - 1].get("timestamp", "")

            if c2_close <= 0:
                continue

            # Bullish FVG: candle 1 high < candle 3 low (gap up)
            if c1_high < c3_low:
                gap_size = c3_low - c1_high
                gap_pct = (gap_size / c2_close) * 100
                if gap_pct >= min_gap_pct:
                    # Mitigation check: Did any candle after this fill the gap?
                    mitigated = False
                    for j in range(i + 1, len(candles)):
                        if candles[j].get("low", float('inf')) <= c1_high:
                            mitigated = True
                            break
                    
                    if not mitigated:
                        fvgs.append({
                            "type": "bullish_fvg",
                            "top": round(float(c3_low), 2),
                            "bottom": round(float(c1_high), 2),
                            "gap_size": round(gap_size, 2),
                            "gap_pct": round(gap_pct, 2),
                            "time": mid_time,
                        })

            # Bearish FVG: candle 1 low > candle 3 high (gap down)
            elif c1_low > c3_high:
                gap_size = c1_low - c3_high
                gap_pct = (gap_size / c2_close) * 100
                if gap_pct >= min_gap_pct:
                    # Mitigation check
                    mitigated = False
                    for j in range(i + 1, len(candles)):
                        if candles[j].get("high", 0) >= c1_low:
                            mitigated = True
                            break
                            
                    if not mitigated:
                        fvgs.append({
                            "type": "bearish_fvg",
                            "top": round(float(c1_low), 2),
                            "bottom": round(float(c3_high), 2),
                            "gap_size": round(gap_size, 2),
                            "gap_pct": round(gap_pct, 2),
                            "time": mid_time,
                        })

        return fvgs

    def _compute_confluence(
        self,
        candles: List[dict],
        fvg: dict,
        indicators: dict | None = None,
    ) -> dict:
        """
        Score how strong this FVG zone is by checking confluence with
        RSI pullback zone, Volume spike, EMA proximity, and trend strength.
        Returns a score out of 100 and individual factor details.
        """
        score = 0
        factors = []

        if indicators is None:
            try:
                indicators = indicator_service.compute_all(candles)
            except Exception:
                return {"score": 50, "factors": ["Indicators unavailable"], "grade": "C"}
        if not indicators:
            return {"score": 50, "factors": ["Indicators unavailable"], "grade": "C"}

        last_close = float(candles[-1].get("close", 0) or 0)
        fvg_type = fvg.get("type", "bullish_fvg")

        # 1. RSI Confluence (max 30 pts) - reward healthy trend pullbacks too
        rsi = indicators.get("rsi_14")
        if rsi is not None:
            if fvg_type == "bullish_fvg":
                if 40 <= rsi <= 62:
                    score += 30
                    factors.append(f"RSI healthy uptrend pullback ({rsi:.0f})")
                elif rsi < 40:
                    score += 24
                    factors.append(f"RSI oversold ({rsi:.0f})")
            elif fvg_type == "bearish_fvg":
                if 38 <= rsi <= 60:
                    score += 30
                    factors.append(f"RSI healthy downtrend rally ({rsi:.0f})")
                elif rsi > 60:
                    score += 24
                    factors.append(f"RSI overbought ({rsi:.0f})")

        # 2. Volume spike (max 20 pts)
        volumes = [c.get("volume", 0) for c in candles[-20:] if c.get("volume", 0) > 0]
        if volumes:
            avg_vol = sum(volumes) / len(volumes)
            last_vol = candles[-1].get("volume", 0)
            if last_vol > avg_vol * 1.5:
                score += 20
                factors.append(f"Volume spike ({last_vol / avg_vol:.1f}x avg)")
            elif last_vol > avg_vol:
                score += 10
                factors.append("Above-average volume")

        # 3. EMA21 proximity & higher-timeframe trend alignment (max 35 pts)
        ema21 = indicators.get("ema_21")
        ema50 = indicators.get("ema_50")
        adx14 = indicators.get("adx_14")
        if ema21 and last_close > 0:
            dist_pct = abs(last_close - ema21) / last_close * 100
            if dist_pct < 1.2:
                score += 20
                factors.append(f"Near EMA21 ({dist_pct:.1f}% away)")
            elif dist_pct < 2.5:
                score += 10
                factors.append(f"Close to EMA21 ({dist_pct:.1f}% away)")

        if ema50 and last_close > 0:
            if (fvg_type == "bullish_fvg" and last_close > ema50) or (
                fvg_type == "bearish_fvg" and last_close < ema50
            ):
                score += 10
                factors.append("Aligned with 50-EMA trend")

        if adx14 is not None and adx14 >= 18:
            score += 5
            factors.append(f"Trending ADX ({adx14:.0f})")

        # 4. Gap size bonus (max 15 pts)
        gap_pct = fvg.get("gap_pct", 0)
        if gap_pct >= 2.0:
            score += 15
            factors.append(f"Wide gap ({gap_pct:.1f}%)")
        elif gap_pct >= 1.0:
            score += 10
            factors.append(f"Moderate gap ({gap_pct:.1f}%)")
        elif gap_pct >= 0.4:
            score += 5
            factors.append(f"Actionable gap ({gap_pct:.1f}%)")

        score = min(score, 100)
        grade = "A+" if score >= 85 else "A" if score >= 70 else "B" if score >= 50 else "C"

        return {"score": score, "factors": factors, "grade": grade}

    def _build_trade_plan(self, fvg: dict, current_price: float) -> dict:
        """Calculate institutional trade plan with defined entry, SL, targets and R:R."""
        top = float(fvg.get("top", current_price))
        bottom = float(fvg.get("bottom", current_price))
        fvg_type = fvg.get("type", "bullish_fvg")
        
        if fvg_type == "bullish_fvg":
            entry = round((top + bottom) / 2.0, 2)
            stop_loss = round(bottom * 0.985, 2)
            risk = max(0.1, entry - stop_loss)
            t1 = round(entry + (1.5 * risk), 2)
            t2 = round(entry + (2.5 * risk), 2)
            t3 = round(entry + (4.0 * risk), 2)
            gain_pct = round(((t2 - entry) / entry) * 100, 2) if entry > 0 else 0.0
            risk_pct = round(((entry - stop_loss) / entry) * 100, 2) if entry > 0 else 0.0
        else:
            entry = round((top + bottom) / 2.0, 2)
            stop_loss = round(top * 1.015, 2)
            risk = max(0.1, stop_loss - entry)
            t1 = round(max(0.05, entry - (1.5 * risk)), 2)
            t2 = round(max(0.05, entry - (2.5 * risk)), 2)
            t3 = round(max(0.05, entry - (4.0 * risk)), 2)
            gain_pct = round(((entry - t2) / entry) * 100, 2) if entry > 0 else 0.0
            risk_pct = round(((stop_loss - entry) / entry) * 100, 2) if entry > 0 else 0.0

        return {
            "entry_zone": f"₹{bottom:.2f} - ₹{top:.2f}",
            "recommended_entry": entry,
            "stop_loss": stop_loss,
            "target_1": t1,
            "target_2": t2,
            "target_3": t3,
            "expected_gain_pct": gain_pct,
            "risk_pct": risk_pct,
            "reward_to_risk": round(gain_pct / risk_pct, 2) if risk_pct > 0 else 0.0,
        }

    async def generate_daily_watchlist(self, symbols: List[str]):
        """
        Scans DAILY candles (last 90 days) for each symbol to compute institutional
        FVG zones alongside trend/ADX/Relative-Strength daily context vs ^NSEI.
        """
        from backend.core.market_hours import get_current_ist_time

        logger.info(f"🏦 [SMC Engine v2] Scanning {len(symbols)} stocks for Institutional Zones & Trend Context...")
        today_zones: Dict = {}
        new_context: Dict = {}

        # Compute benchmark regime once per scan (hits cached candles_daily_base:^NSEI when warm)
        regime = {"bull20": True, "deep_bear": False, "ret_20d": 0.0}
        try:
            nsei_candles = await market_data_service.fetch_candles("^NSEI", "1d", limit=90)
            if nsei_candles and len(nsei_candles) >= 25:
                n_ind = indicator_service.compute_all(nsei_candles) or {}
                n_close = float(nsei_candles[-1].get("close", 0) or 0)
                n_ema21 = float(n_ind.get("ema_21") or n_close or 0)
                n_ema50 = float(n_ind.get("ema_50") or n_close or 0)
                n_ema200 = float(n_ind.get("ema_200") or n_close or 0)
                n_ret20 = float(n_ind.get("price_return_20d") or 0.0)
                regime = {
                    "bull20": bool(n_close > n_ema21) if n_close > 0 else True,
                    "deep_bear": bool(n_close < n_ema50 and n_close < n_ema200) if n_close > 0 else False,
                    "ret_20d": n_ret20,
                    "close": round(n_close, 2),
                }
        except Exception as re_err:
            logger.debug(f"[SMC Engine] Benchmark regime lookup fallback: {re_err}")

        local_daily: dict[str, list[dict]] = {}
        try:
            from backend.data.ingestion.bhavcopy_service import bhavcopy_service
            local_daily = await asyncio.wait_for(
                bhavcopy_service.prefetch_local_daily_candles(symbols, min_bars=60, max_stale_days=7),
                timeout=2.5,
            ) or {}
        except Exception:
            local_daily = {}

        for symbol in symbols:
            try:
                candles = local_daily.get(symbol)
                if not candles:
                    candles = await market_data_service.fetch_candles(symbol, "1d", limit=90)
                if not candles or len(candles) < 15:
                    logger.debug(f"[SMC] Not enough daily candles for {symbol}")
                    continue

                last_price = float(candles[-1].get("close", 0) or 0)
                try:
                    indicators = indicator_service.compute_all(candles) or {}
                except Exception:
                    indicators = {}

                ema21 = float(indicators.get("ema_21") or last_price or 0)
                ema50 = float(indicators.get("ema_50") or last_price or 0)
                ema200 = float(indicators.get("ema_200") or ema50 or 0)
                adx14 = float(indicators.get("adx_14") or 20.0)
                ret20 = float(indicators.get("price_return_20d") or 0.0)
                rs_excess = ret20 - float(regime.get("ret_20d", 0.0))

                fvgs = self.calculate_fvg(candles, min_gap_pct=0.25)
                top_zones: List[dict] = []
                if fvgs:
                    enriched = []
                    for fvg in fvgs[-5:]:
                        confluence = self._compute_confluence(candles, fvg, indicators=indicators)
                        trade_plan = self._build_trade_plan(fvg, last_price)
                        enriched.append({
                            **fvg,
                            "confluence": confluence,
                            "trade_plan": trade_plan,
                        })
                    enriched.sort(key=lambda x: x["confluence"]["score"], reverse=True)
                    top_zones = enriched[:3]

                ctx_entry = {
                    "last_price": round(last_price, 2),
                    "ema_21": round(ema21, 2),
                    "ema_50": round(ema50, 2),
                    "ema_200": round(ema200, 2),
                    "adx_14": round(adx14, 2),
                    "ret_20d": round(ret20, 4),
                    "rs_excess": round(rs_excess, 4),
                    "above_ema21": bool(last_price >= ema21 * 0.995) if ema21 > 0 else True,
                    "above_ema50": bool(last_price >= ema50 * 0.995) if ema50 > 0 else True,
                    "above_ema200": bool(last_price >= ema200 * 0.995) if ema200 > 0 else True,
                    "fvgs": top_zones,
                    "generated_at": datetime.now().isoformat(),
                }
                try:
                    if len(candles) >= 25:
                        ob_ser = indicator_service._detect_order_blocks(candles_to_df(candles))
                        ob_recent = [
                            {"type": str(ob_ser.iloc[k]), "low": float(candles[k].get("low") or 0), "high": float(candles[k].get("high") or 0), "time": candles[k].get("timestamp")}
                            for k in range(max(0, len(ob_ser) - 10), len(ob_ser))
                            if ob_ser.iloc[k] is not None
                        ]
                        ctx_entry["order_blocks"] = ob_recent[-3:]
                except Exception:
                    pass
                new_context[symbol] = ctx_entry

                if top_zones:
                    today_zones[symbol] = {
                        "fvgs": top_zones,
                        "last_price": round(last_price, 2),
                        "generated_at": ctx_entry["generated_at"],
                        "daily_context": ctx_entry,
                    }

            except Exception as e:
                logger.error(f"[SMC Engine] Error scanning {symbol}: {e}")
            await asyncio.sleep(0.05)

        self.daily_watchlist = today_zones
        self.daily_context = new_context
        self.market_regime = regime
        self.last_generated_date = get_current_ist_time().date()
        if not os.getenv("PYTEST_CURRENT_TEST"):
            try:
                from backend.core.cache import cache_set
                await cache_set("smc:watchlist:v2", today_zones, ttl=900)
            except Exception:
                pass
        logger.info(
            f"🏦 [SMC Engine v2] Scanned {len(new_context)} symbols "
            f"({len(today_zones)} with FVG POIs; Nifty bull20={regime.get('bull20')})."
        )
        return today_zones

    async def scan_intraday_15m_zones(self, symbols: List[str], limit: int = 12) -> Dict[str, dict]:
        """Scan 15m Intraday FVG & Order Block mitigation POIs (`U-134`)."""
        targets = list(symbols or [])[:max(1, min(limit, 16))]
        out: Dict[str, dict] = {}
        sem = asyncio.Semaphore(4)

        async def _eval_15m(sym: str):
            async with sem:
                try:
                    bars = await market_data_service.fetch_candles(sym, "15m", limit=60)
                    if not bars or len(bars) < 20:
                        return None
                    fvgs = self.calculate_fvg(bars, min_gap_pct=0.15)
                    ob_ser = indicator_service._detect_order_blocks(candles_to_df(bars))
                    obs = [
                        {"type": str(ob_ser.iloc[k]), "low": float(bars[k].get("low") or 0), "high": float(bars[k].get("high") or 0)}
                        for k in range(max(0, len(ob_ser) - 8), len(ob_ser))
                        if ob_ser.iloc[k] is not None
                    ]
                    if fvgs or obs:
                        px = float(bars[-1].get("close") or 0.0)
                        out[sym] = {
                            "timeframe": "15m",
                            "last_price": round(px, 2),
                            "fvgs": fvgs[-3:],
                            "order_blocks": obs[-2:],
                        }
                except Exception:
                    return None

        await asyncio.gather(*[_eval_15m(s) for s in targets], return_exceptions=True)
        return out

    def get_watchlist(self) -> Dict:
        return self.daily_watchlist

    def get_daily_context(self) -> Dict:
        return self.daily_context

    def get_market_regime(self) -> Dict:
        return self.market_regime


smc_engine = SMC_Engine()

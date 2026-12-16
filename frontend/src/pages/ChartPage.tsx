import { useEffect, useRef, useState, useCallback } from 'react'
import { useNavigate, useLocation, useParams, Link } from 'react-router-dom'
import { createChart, IChartApi, ISeriesApi, CandlestickData, Time, HistogramData, LineData } from 'lightweight-charts'
import { stocksApi, aiApi, swingAuditApi, marketApi } from '../services/api'
import { isWebSocketSupportedOnHost, fetchWsTicketUrl } from '../services/websocket'
import { Search, TrendingUp, BarChart2, Activity, ListFilter, Lock, Play, Pencil, Zap, ShoppingCart, Scale, FastForward, Clock, Download, Info, FileSpreadsheet, CheckCircle2, AlignJustify, ChevronDown } from 'lucide-react'
import { useAuth } from '../AuthContext'
import { useTheme } from '../ThemeContext'
import { toast } from '../components/Toast'
import StockSearchBox from '../components/StockSearchBox'
import ChartReplayControls from '../components/ChartReplayControls'
import LiveQuoteHeader from '../components/LiveQuoteHeader'
import MarketDepthModal from '../components/MarketDepthModal'
import MarketDepthWidget from '../components/MarketDepthWidget'
import { TrendlinePrimitive, ZoneBoxPrimitive, Point } from '../components/DrawingEngine'
import { formatINR, formatNumber2Dec } from '../utils/formatters'
import { useLocalStorage } from '../hooks/useLocalStorage'
import { deobfuscateTicker, sanitizeBrowserUrl } from '../utils/urlSecurity'
import { isBrowserOnline, nextBackoffMs } from '../utils/network'
import {
  CHART_INDICATOR_CATALOG,
  DEFAULT_INDICATOR_TOGGLES,
  applyChartPreset,
  toggleChartIndicator,
  computeDropdownLeftOffset,
  type IndicatorPresetKey,
} from '../utils/chartIndicators'

const TIMEFRAMES = ['1m', '5m', '15m', '30m', '1h', '1d', '1w', '1mo']
const TIMEFRAME_LABELS: Record<string, string> = {
  '1m': '1 Minute',
  '5m': '5 Minutes',
  '15m': '15 Minutes',
  '30m': '30 Minutes',
  '1h': '1 Hour',
  '1d': '1 Day',
  '1w': '1 Week',
  '1mo': '1 Month'
}

interface Signal {
  type: string
  strength: string
  reason: string
  score: number
  holding_period?: { label: string; basis: string }
}

interface AIScore {
  score: string
  confidence: number
  model?: string
  probabilities: { buy: number; hold: number; sell: number }
  explanation: { feature: string; value: any; contribution: number; direction: string; reason: string }[]
}

// Helper to convert standard OHLC to Heikin Ashi
function toHeikinAshi(candles: any[]) {
  const ha: any[] = []
  for (let i = 0; i < candles.length; i++) {
    const c = candles[i]
    if (i === 0) {
      ha.push({ ...c, open: (c.open + c.close) / 2, close: (c.open + c.high + c.low + c.close) / 4 })
    } else {
      const prev = ha[i - 1]
      const open = (prev.open + prev.close) / 2
      const close = (c.open + c.high + c.low + c.close) / 4
      ha.push({
        ...c,
        open,
        close,
        high: Math.max(c.high, open, close),
        low: Math.min(c.low, open, close)
      })
    }
  }
  return ha
}

export default function ChartPage() {
  const navigate = useNavigate()
  const location = useLocation()
  const { user, savePreferences } = useAuth()
  const { theme } = useTheme()

  // ─── Persisted chart state (localStorage → instant restore, no flicker) ─────
  const queryParamSym = typeof window !== 'undefined' ? new URLSearchParams(window.location.search).get('symbol') : null
  const { symbol: routeSymbol } = useParams()
  const locationSymbol = routeSymbol || (location.state as any)?.symbol || queryParamSym
  const [symbol, setSymbol] = useLocalStorage('chart_symbol', locationSymbol || '^NSEI')
  const [timeframe, setTimeframe] = useLocalStorage<string>('chart_timeframe', '1d')
  const [isHeikinAshi, setIsHeikinAshi] = useLocalStorage('chart_is_heikin_ashi', false)
  const [showIndicators, setShowIndicators] = useLocalStorage('chart_show_indicators', true)
  const [indicatorToggles, setIndicatorToggles] = useLocalStorage<Record<string, boolean>>(
    'chart_indicator_toggles',
    DEFAULT_INDICATOR_TOGGLES,
  )
  const [indicatorSearch, setIndicatorSearch] = useState('')
  const [showIndicatorMenu, setShowIndicatorMenu] = useState(false)
  const [indicatorMenuLeft, setIndicatorMenuLeft] = useState(0)
  const indicatorMenuRef = useRef<HTMLDivElement>(null)

  const syncIndicatorMenuPosition = useCallback(() => {
    if (!indicatorMenuRef.current || typeof window === 'undefined') return
    const rect = indicatorMenuRef.current.getBoundingClientRect()
    const dropdownWidth = Math.min(340, window.innerWidth - 24)
    setIndicatorMenuLeft(computeDropdownLeftOffset(rect.left, dropdownWidth, window.innerWidth, 12))
  }, [])

  // Click-outside, Escape, and viewport alignment listeners for indicator dropdown
  useEffect(() => {
    function handleClickOutside(event: MouseEvent) {
      if (indicatorMenuRef.current && !indicatorMenuRef.current.contains(event.target as Node)) {
        setShowIndicatorMenu(false)
      }
    }
    function handleKeyDown(event: KeyboardEvent) {
      if (event.key === 'Escape') {
        setShowIndicatorMenu(false)
      }
    }
    if (showIndicatorMenu) {
      syncIndicatorMenuPosition()
      document.addEventListener('mousedown', handleClickOutside)
      window.addEventListener('keydown', handleKeyDown)
      window.addEventListener('resize', syncIndicatorMenuPosition)
    }
    return () => {
      document.removeEventListener('mousedown', handleClickOutside)
      window.removeEventListener('keydown', handleKeyDown)
      window.removeEventListener('resize', syncIndicatorMenuPosition)
    }
  }, [showIndicatorMenu, syncIndicatorMenuPosition])
  const [showPatterns, setShowPatterns] = useLocalStorage('chart_show_patterns', false)
  const [showEvents, setShowEvents] = useLocalStorage('chart_show_events', false)
  const [showVolumeProfile, setShowVolumeProfile] = useLocalStorage('chart_show_vp', false)
  const [showFnoLevels, setShowFnoLevels] = useLocalStorage('chart_show_fno_levels', false)
  const [showAutoChartist, setShowAutoChartist] = useLocalStorage('chart_show_autochartist', true)
  const [fnoLevels, setFnoLevels] = useState<{ max_pain?: number; gamma_flip?: number } | null>(null)
  const [chartistData, setChartistData] = useState<any>(null)
  const [showDepthModal, setShowDepthModal] = useState<boolean>(false)
  const [volumeProfile, setVolumeProfile] = useState<any>(null)

  const [searchInput, setSearchInput] = useState(symbol)
  const [visiblePatterns, setVisiblePatterns] = useState<any[]>([])
  
  // Pattern Scanner State
  const [selectedPattern, setSelectedPattern] = useState<string | null>(null)

  // Chart Comparison State
  const [compareSymbol, setCompareSymbol] = useState<string | null>(null)
  const [compareInput, setCompareInput] = useState('')
  const [compareData, setCompareData] = useState<any[]>([])
  
  // Bar Replay State
  const [replayMode, setReplayMode] = useState(false)
  const [isReplaying, setIsReplaying] = useState(false)
  const [replayIndex, setReplayIndex] = useState(-1)
  const [replaySpeed, setReplaySpeed] = useState(500)


  // Chart Containers
  const chartContainerRef = useRef<HTMLDivElement>(null)
  const legendRef = useRef<HTMLDivElement>(null)
  const rsiContainerRef = useRef<HTMLDivElement>(null)
  const macdContainerRef = useRef<HTMLDivElement>(null)

  // Chart Instances
  const chartRef = useRef<IChartApi | null>(null)
  const isChartDisposedRef = useRef<boolean>(false)
  const rsiChartRef = useRef<IChartApi | null>(null)
  const macdChartRef = useRef<IChartApi | null>(null)

  // Series References
  const candleSeriesRef = useRef<ISeriesApi<'Candlestick'> | null>(null)
  const volumeSeriesRef = useRef<ISeriesApi<'Histogram'> | null>(null)
  const ema9SeriesRef = useRef<ISeriesApi<'Line'> | null>(null)
  const ema21SeriesRef = useRef<ISeriesApi<'Line'> | null>(null)
  const ema50SeriesRef = useRef<ISeriesApi<'Line'> | null>(null)
  const ema200SeriesRef = useRef<ISeriesApi<'Line'> | null>(null)
  const bbUpperSeriesRef = useRef<ISeriesApi<'Line'> | null>(null)
  const bbMiddleSeriesRef = useRef<ISeriesApi<'Line'> | null>(null)
  const bbLowerSeriesRef = useRef<ISeriesApi<'Line'> | null>(null)
  const vwapSeriesRef = useRef<ISeriesApi<'Line'> | null>(null)
  const avwapSeriesRef = useRef<ISeriesApi<'Line'> | null>(null)
  const supertrendSeriesRef = useRef<ISeriesApi<'Line'> | null>(null)

  const rsiSeriesRef = useRef<ISeriesApi<'Line'> | null>(null)
  const macdSeriesRef = useRef<ISeriesApi<'Histogram'> | null>(null)
  const macdLineSeriesRef = useRef<ISeriesApi<'Line'> | null>(null)
  const macdSignalSeriesRef = useRef<ISeriesApi<'Line'> | null>(null)
  
  const compareSeriesRef = useRef<ISeriesApi<'Line'> | null>(null)
  const isWsConnectedRef = useRef(false)
  const lastWsTickTimeRef = useRef<number>(0)
  const lastFreshWsTickTimeRef = useRef<number>(0)
  const lastWsPayloadSigRef = useRef<string>('')
  
  const tradePriceLinesRef = useRef<any[]>([])

  const patternsRef = useRef<any[]>([])
  const lastCandleRef = useRef<CandlestickData | null>(null)
  const lastVolumeRef = useRef<HistogramData | null>(null)

  const quoteRef = useRef<any>(null)
  const tickListenersRef = useRef<Set<(tick: any) => void>>(new Set())
  const registerTickListener = useCallback((fn: (tick: any) => void) => {
    tickListenersRef.current.add(fn)
    return () => {
      tickListenersRef.current.delete(fn)
    }
  }, [])
  const pendingCandleRef = useRef<CandlestickData | null>(null)
  const pendingVolumeRef = useRef<HistogramData | null>(null)
  const rafChartIdRef = useRef<number | null>(null)
  const reconnectTimerRef = useRef<number | null>(null)
  const reconnectAttemptsRef = useRef<number>(0)
  const wsRef = useRef<WebSocket | null>(null)
  const activeSymbolRef = useRef<string>(symbol)
  const loadRequestIdRef = useRef<number>(0)

  const [signals, setSignals] = useState<Signal[]>([])
  const [aiScore, setAiScore] = useState<AIScore | null>(null)
  const [sentiment, setSentiment] = useState<any>(null)
  const [indicators, setIndicators] = useState<any>(null)
  const [patterns, setPatterns] = useState<any[]>([])
  const [quote, setQuote] = useState<any>(null)
  const [events, setEvents] = useState<any>(null)
  const [info, setInfo] = useState<any>(null)
  const [risk, setRisk] = useState<any>(null)
  const [swingTrade, setSwingTrade] = useState<any>(null)
  const [loading, setLoading] = useState(false)
  const [isTrackingAudit, setIsTrackingAudit] = useState(false)
  const [auditTracked, setAuditTracked] = useState(false)
  const [userBoughtThis, setUserBoughtThis] = useState(false)

  const [rawCandles, setRawCandles] = useState<any[]>([])

  // Drawing Engine State
  const [isDrawing, setIsDrawing] = useState(false)
  const isDrawingRef = useRef(false)
  
  const [isAnchoringVwap, setIsAnchoringVwap] = useState(false)
  const isAnchoringVwapRef = useRef(false)
  const [anchorDate, setAnchorDate] = useState<string | null>(null)
  
  const currentDrawPrimitiveRef = useRef<TrendlinePrimitive | null>(null)
  const activePrimitivesRef = useRef<TrendlinePrimitive[]>([])

  useEffect(() => {
    isDrawingRef.current = isDrawing;
  }, [isDrawing])

  useEffect(() => {
    isAnchoringVwapRef.current = isAnchoringVwap;
  }, [isAnchoringVwap])

  // ─── Sync persisted chart state to backend (cross-device) ───────────────────
  // Debounced: waits 2s after the last change before sending to server
  useEffect(() => {
    const timer = setTimeout(() => {
      savePreferences({
        chart_symbol: symbol,
        chart_timeframe: timeframe,
        chart_is_heikin_ashi: isHeikinAshi,
        chart_show_indicators: showIndicators,
        chart_show_patterns: showPatterns,
        chart_show_events: showEvents,
        chart_show_vp: showVolumeProfile,
      })
    }, 2000)
    return () => clearTimeout(timer)
  }, [symbol, timeframe, isHeikinAshi, showIndicators, showPatterns, showEvents, showVolumeProfile])

  // Sync navigated symbol from router state (keeps URL completely clean and opaque)
  useEffect(() => {
    const stateSym = (location.state as any)?.symbol
    if (stateSym && stateSym !== symbol) {
      setSymbol(stateSym)
      setSearchInput(stateSym)
    }
  }, [location.state])

  // Privacy protection & flexible routing: parse plain ?symbol= or encrypted token, load symbol, and clean URL
  useEffect(() => {
    if (typeof window !== 'undefined') {
      const searchParams = new URLSearchParams(window.location.search)
      const rawSymbol = searchParams.get('symbol') || searchParams.get('s') || searchParams.get('q')
      const encToken = searchParams.get('token')

      let symToLoad: string | null = null
      if (rawSymbol) {
        symToLoad = rawSymbol.trim().toUpperCase()
      } else if (encToken) {
        const dec = deobfuscateTicker(encToken)
        if (dec) symToLoad = dec.toUpperCase()
      }

      if (symToLoad && symToLoad !== symbol) {
        setSymbol(symToLoad)
        setSearchInput(symToLoad)
      }
      sanitizeBrowserUrl('/chart')
    }
  }, [location.search])

  // Auto-scroll to AI forecast if navigated with focus: 'ai' or /predictions route
  useEffect(() => {
    const isAiFocus = (location.state as any)?.focus === 'ai' || location.pathname.includes('prediction') || location.pathname.includes('forecast')
    if (isAiFocus) {
      setTimeout(() => {
        const el = document.getElementById('ai-shap-card') || document.getElementById('ai-score-ring')
        if (el) {
          el.scrollIntoView({ behavior: 'smooth', block: 'center' })
        }
      }, 400)
    }
  }, [location.state, location.pathname])

  // Bug Fix: Clear ALL symbol-derived state immediately on symbol switch so old stock metrics never bleed into the new stock
  useEffect(() => {
    activeSymbolRef.current = symbol
    loadRequestIdRef.current += 1
    setSelectedPattern(null)
    setQuote(null)
    quoteRef.current = null
    setInfo(null)
    setSwingTrade(null)
    setRawCandles([])
    setPatterns([])
    setSignals([])
    setAiScore(null)
    setRisk(null)
    setEvents(null)
    setIndicators(null)
    setSentiment(null)
    setVolumeProfile(null)
    lastCandleRef.current = null
    lastVolumeRef.current = null
    lastWsTickTimeRef.current = 0
    lastFreshWsTickTimeRef.current = 0
    lastWsPayloadSigRef.current = ''
  }, [symbol])

  // Keyboard Shortcuts: G = go to search, Esc = clear pattern, I = toggle indicators, E = toggle events
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.target instanceof HTMLInputElement || e.target instanceof HTMLTextAreaElement) return
      switch (e.key.toLowerCase()) {
        case 'i': setShowIndicators((v: boolean) => !v); toast.info('Indicators toggled'); break;
        case 'e': setShowEvents((v: boolean) => !v); toast.info('Events toggled'); break;
        case 'v': setShowVolumeProfile((v: boolean) => !v); toast.info('Volume Profile toggled'); break;
        case 'escape': setSelectedPattern(null); setIsDrawing(false); break;
      }
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [])

  // Derive Premium Live Setup
  const getLiveSetup = () => {
    if (!patterns || patterns.length === 0 || !indicators || !rawCandles || rawCandles.length === 0) return null;
    const latestPattern = patterns[patterns.length - 1];
    const latestCandle = rawCandles[rawCandles.length - 1];
    
    // Ensure the pattern is RECENT (within the last 5 candles)
    // Otherwise, it's just an old historical pattern, not a "Live Setup"
    const patternTime = new Date(latestPattern.timestamp).getTime();
    const candleTime = new Date(latestCandle.timestamp).getTime();
    
    // Find the index of the pattern in rawCandles
    const patternCandleIdx = rawCandles.findIndex(c => new Date(c.timestamp).getTime() === patternTime);
    if (patternCandleIdx === -1 || rawCandles.length - 1 - patternCandleIdx > 5) {
      return null; // Pattern is too old (older than 5 candles)
    }
    
    const isBullish = latestPattern.pattern.includes('Bullish') || latestPattern.pattern.includes('Hammer') || latestPattern.pattern.includes('Morning');
    const isBearish = latestPattern.pattern.includes('Bearish') || latestPattern.pattern.includes('Hanging') || latestPattern.pattern.includes('Evening') || latestPattern.pattern.includes('Shooting');
    const isNeutral = latestPattern.pattern.includes('Doji');
    
    let action = 'WAIT';
    // Prioritize calculated trade plan from screener analysis (Best Buy Price & optimal targets)
    const calculatedPlan = swingTrade?.trade_plan;
    const calculatedEntry = calculatedPlan?.best_buy_price || calculatedPlan?.optimal_entry_price || calculatedPlan?.entry_price;
    const calculatedTarget = calculatedPlan?.target_price;
    const calculatedSl = calculatedPlan?.stop_loss;

    const entry = calculatedEntry || latestCandle.close;
    let sl = calculatedSl || 0;
    let target = calculatedTarget || 0;
    
    if (!calculatedSl || !calculatedTarget) {
      if (isBullish && indicators.rsi_14 < 60) { // Relaxed RSI slightly to allow more setups
        action = 'BUY';
        sl = latestCandle.low - (indicators.atr_14 || entry * 0.01);
        target = entry + (entry - sl) * 2.5; // 1:2.5 RR
      } else if (isBearish && indicators.rsi_14 > 40) { // Relaxed RSI slightly
        action = 'SELL';
        sl = latestCandle.high + (indicators.atr_14 || entry * 0.01);
        target = entry - (sl - entry) * 2.5; // 1:2.5 RR
      } else if (isNeutral) {
        action = 'WATCH';
        sl = entry * 0.98;
        target = entry * 1.04;
      } else {
        return null;
      }
    } else {
      const swingDir = swingTrade?.action
      if ((swingDir === 'BUY' && isBearish) || (swingDir === 'SELL' && isBullish)) {
        action = 'WAIT';
      } else {
        action = (swingDir === 'BUY' || swingDir === 'SELL') ? swingDir : (isBullish ? 'BUY' : isBearish ? 'SELL' : 'WATCH');
      }
    }
    
    return {
      pattern: latestPattern.pattern,
      action,
      entry,
      sl,
      target,
      time: latestPattern.timestamp
    }
  }
  
  const liveSetup = getLiveSetup();

  // Keep ref in sync for lightweight-charts callbacks
  useEffect(() => {
    patternsRef.current = patterns
  }, [patterns])

  // Setup Charts on Mount
  useEffect(() => {
    if (!chartContainerRef.current || !rsiContainerRef.current || !macdContainerRef.current) return

    // 1. Main Chart (Candles, Volume, EMAs)
    const chart = createChart(chartContainerRef.current, {
      height: 400,
      layout: { background: { color: '#0f1629' }, textColor: '#8b9dc3' },
      grid: { vertLines: { color: '#1e2d4a' }, horzLines: { color: '#1e2d4a' } },
      crosshair: { mode: 1 },
      rightPriceScale: { borderColor: '#1e2d4a' },
      timeScale: { borderColor: '#1e2d4a', timeVisible: true },
    })

    const candleSeries = chart.addCandlestickSeries({
      upColor: '#10b981', downColor: '#ef4444',
      borderUpColor: '#10b981', borderDownColor: '#ef4444',
      wickUpColor: '#10b981', wickDownColor: '#ef4444',
    })

    const ema9Series = chart.addLineSeries({ color: '#3b82f6', lineWidth: 1, title: 'EMA 9' })
    const ema21Series = chart.addLineSeries({ color: '#f59e0b', lineWidth: 1, title: 'EMA 21' })
    const ema50Series = chart.addLineSeries({ color: '#8b5cf6', lineWidth: 1, title: 'EMA 50' })
    const ema200Series = chart.addLineSeries({ color: '#ec4899', lineWidth: 1, title: 'EMA 200' })
    const bbUpperSeries = chart.addLineSeries({ color: '#06b6d4', lineWidth: 1, title: 'BB Upper', lineStyle: 2 })
    const bbMiddleSeries = chart.addLineSeries({ color: '#0891b2', lineWidth: 1, title: 'BB Mid', lineStyle: 1 })
    const bbLowerSeries = chart.addLineSeries({ color: '#06b6d4', lineWidth: 1, title: 'BB Lower', lineStyle: 2 })
    const vwapSeries = chart.addLineSeries({ color: '#d946ef', lineWidth: 2, title: 'VWAP', lineStyle: 2 })
    const avwapSeries = chart.addLineSeries({ color: '#ff7300', lineWidth: 3, title: 'AVWAP' })
    const supertrendSeries = chart.addLineSeries({ color: '#10b981', lineWidth: 2, title: 'SuperTrend', lineStyle: 0 })
    
    const volumeSeries = chart.addHistogramSeries({
      color: '#26a69a',
      priceFormat: { type: 'volume' },
      priceScaleId: '', // Set as an overlay
    })
    
    chart.priceScale('').applyOptions({
      scaleMargins: { top: 0.8, bottom: 0 },
    })

    chartRef.current = chart
    candleSeriesRef.current = candleSeries
    ema9SeriesRef.current = ema9Series
    ema21SeriesRef.current = ema21Series
    ema50SeriesRef.current = ema50Series
    ema200SeriesRef.current = ema200Series
    bbUpperSeriesRef.current = bbUpperSeries
    bbMiddleSeriesRef.current = bbMiddleSeries
    bbLowerSeriesRef.current = bbLowerSeries
    vwapSeriesRef.current = vwapSeries
    avwapSeriesRef.current = avwapSeries
    supertrendSeriesRef.current = supertrendSeries
    if (chartRef.current) {
      (chartRef.current as any).supertrendSeries = supertrendSeries;
    }
    volumeSeriesRef.current = volumeSeries;

    chart.subscribeCrosshairMove((param) => {
      // 1. Handle Drawing Preview
      if (currentDrawPrimitiveRef.current && param.point && param.time) {
        const price = candleSeries.coordinateToPrice(param.point.y);
        if (price !== null) {
          currentDrawPrimitiveRef.current.updatePoints(null, { time: param.time, price });
        }
      }

      // 2. Handle Legend update
      if (
        param.point === undefined ||
        !param.time ||
        param.point.x < 0 ||
        param.point.x > chartContainerRef.current!.clientWidth ||
        param.point.y < 0 ||
        param.point.y > chartContainerRef.current!.clientHeight
      ) {
        if (legendRef.current) legendRef.current.style.display = 'none';
      } else {
        const data = param.seriesData.get(candleSeries) as any;
        const vol = param.seriesData.get(volumeSeries) as any;
        if (data && legendRef.current) {
          legendRef.current.style.display = 'block';
          const isBullish = data.close >= data.open;
          const color = isBullish ? '#10b981' : '#ef4444';
          legendRef.current.innerHTML = `
            <div style="font-size: 13px; display: flex; gap: 12px; color: #8b9dc3;">
              <span>O: <span style="color: ${color}">${data.open.toFixed(2)}</span></span>
              <span>H: <span style="color: ${color}">${data.high.toFixed(2)}</span></span>
              <span>L: <span style="color: ${color}">${data.low.toFixed(2)}</span></span>
              <span>C: <span style="color: ${color}">${data.close.toFixed(2)}</span></span>
              ${vol ? `<span>V: <span style="color: #cbd5e1">${vol.value.toLocaleString('en-IN')}</span></span>` : ''}
            </div>
          `;
        }
      }
    });

    // 2. RSI Sub-chart
    const rsiChart = createChart(rsiContainerRef.current, {
      height: 120,
      layout: { background: { color: '#0f1629' }, textColor: '#8b9dc3' },
      grid: { vertLines: { color: '#1e2d4a' }, horzLines: { color: '#1e2d4a' } },
      rightPriceScale: { borderColor: '#1e2d4a' },
      timeScale: { visible: false }, // Hide time axis, sync with main
    })
    
    const rsiSeries = rsiChart.addLineSeries({ color: '#a855f7', lineWidth: 2, title: 'RSI' })
    rsiChartRef.current = rsiChart
    rsiSeriesRef.current = rsiSeries

    // 3. MACD Sub-chart
    const macdChart = createChart(macdContainerRef.current, {
      height: 150,
      layout: { background: { color: '#0f1629' }, textColor: '#8b9dc3' },
      grid: { vertLines: { color: '#1e2d4a' }, horzLines: { color: '#1e2d4a' } },
      rightPriceScale: { borderColor: '#1e2d4a' },
      timeScale: { visible: true, borderColor: '#1e2d4a', timeVisible: true },
    })

    const macdSeries = macdChart.addHistogramSeries({ title: 'MACD Hist' })
    const macdLineSeries = macdChart.addLineSeries({ color: '#3b82f6', lineWidth: 1 })
    const macdSignalSeries = macdChart.addLineSeries({ color: '#f59e0b', lineWidth: 1 })
    
    macdChartRef.current = macdChart
    macdSeriesRef.current = macdSeries
    macdLineSeriesRef.current = macdLineSeries
    macdSignalSeriesRef.current = macdSignalSeries

    // Synchronize Time Scales
    isChartDisposedRef.current = false
    const syncTimeScale = (sourceChart: IChartApi, targetCharts: IChartApi[]) => {
      sourceChart.timeScale().subscribeVisibleTimeRangeChange((timeRange) => {
        if (isChartDisposedRef.current) return
        if (timeRange) {
          targetCharts.forEach(target => {
            if (isChartDisposedRef.current) return
            try {
              target.timeScale().setVisibleRange(timeRange as any)
            } catch (e) {
              // Target chart might be empty or disposed
            }
          })
        }
      })
    }

    syncTimeScale(chart, [rsiChart, macdChart])
    syncTimeScale(macdChart, [chart, rsiChart])

    // Update Visible Patterns for Scanner
    let timeoutId: any = null
    chart.timeScale().subscribeVisibleTimeRangeChange((range: any) => {
      if (range && range.from && range.to) {
        if (timeoutId) clearTimeout(timeoutId)
        timeoutId = setTimeout(() => {
          let fromTime: number = 0;
          let toTime: number = 0;
          
          if (typeof range.from === 'number') {
            fromTime = range.from * 1000;
            toTime = range.to * 1000;
          } else if (typeof range.from === 'string') {
            fromTime = new Date(range.from).getTime();
            toTime = new Date(range.to).getTime();
          } else if (range.from && typeof range.from === 'object') {
            fromTime = new Date(range.from.year, range.from.month - 1, range.from.day).getTime();
            toTime = new Date(range.to.year, range.to.month - 1, range.to.day).getTime();
          }

          const visible = patternsRef.current.filter(p => {
            const t = new Date(p.timestamp).getTime()
            return t >= fromTime && t <= toTime
          })
          setVisiblePatterns(visible.slice(-10).reverse()) // Last 10 visible
        }, 100) // Debounce react state updates
      }
    })

    // Handle Click for Drawing Tool & Anchoring VWAP
    chart.subscribeClick((param) => {
      if (!param.point || !param.time) return;

      if (isAnchoringVwapRef.current) {
        let ts = 0;
        if (typeof param.time === 'number') {
          ts = param.time * 1000;
        } else if (typeof param.time === 'string') {
          ts = new Date(param.time).getTime();
        } else if (typeof param.time === 'object') {
          ts = new Date(param.time.year, param.time.month - 1, param.time.day).getTime();
        }
        setAnchorDate(new Date(ts).toISOString())
        setIsAnchoringVwap(false)
        return
      }
      
      if (!isDrawingRef.current) return;
      
      const price = candleSeries.coordinateToPrice(param.point.y);
      if (price === null) return;
      const p: Point = { time: param.time, price };

      if (!currentDrawPrimitiveRef.current) {
        // Start drawing
        const primitive = new TrendlinePrimitive(p, p);
        candleSeries.attachPrimitive(primitive);
        currentDrawPrimitiveRef.current = primitive;
        activePrimitivesRef.current.push(primitive);
      } else {
        // Finish drawing
        currentDrawPrimitiveRef.current.updatePoints(null, p);
        currentDrawPrimitiveRef.current = null;
        setIsDrawing(false); // Auto-turn off draw mode after 1 line
      }
    });

    // Handle Resize
    const handleResize = () => {
      if (isChartDisposedRef.current) return
      if (chartContainerRef.current && rsiContainerRef.current && macdContainerRef.current) {
        try {
          chart.applyOptions({ width: chartContainerRef.current.clientWidth })
          rsiChart.applyOptions({ width: rsiContainerRef.current.clientWidth })
          macdChart.applyOptions({ width: macdContainerRef.current.clientWidth })
        } catch {}
      }
    }

    // Attach clear function to window or state so UI button can call it
    (window as any).clearDrawings = () => {
      activePrimitivesRef.current.forEach(primitive => {
        candleSeries.detachPrimitive(primitive);
      });
      activePrimitivesRef.current = [];
      setIsDrawing(false);
      setIsAnchoringVwap(false);
      setAnchorDate(null);
      currentDrawPrimitiveRef.current = null;
    };
    window.addEventListener('resize', handleResize)

    return () => {
      isChartDisposedRef.current = true
      if (timeoutId) clearTimeout(timeoutId)
      window.removeEventListener('resize', handleResize)
      try { chart.remove() } catch {}
      try { rsiChart.remove() } catch {}
      try { macdChart.remove() } catch {}
      chartRef.current = null
      candleSeriesRef.current = null
      volumeSeriesRef.current = null
      rsiChartRef.current = null
      macdChartRef.current = null
      compareSeriesRef.current = null
    }
  }, [])

  // Load Data
  useEffect(() => {
    loadChartData()
  }, [symbol, timeframe, anchorDate])

  // Load Compare Data
  useEffect(() => {
    if (compareSymbol) {
      stocksApi.getInsight(compareSymbol, timeframe).then(res => {
        setCompareData(res.data.candles || [])
      }).catch(err => console.error(err))
    } else {
      setCompareData([])
    }
  }, [compareSymbol, timeframe])

  // Replay Engine Loop
  useEffect(() => {
    if (!isReplaying || !replayMode || rawCandles.length === 0) return;
    
    const timer = setInterval(() => {
      setReplayIndex(prev => {
        if (prev >= rawCandles.length - 1) {
          setIsReplaying(false);
          return prev;
        }
        return prev + 1;
      })
    }, replaySpeed);
    
    return () => clearInterval(timer);
  }, [isReplaying, replayMode, rawCandles, replaySpeed])

  // Process Candles on rawCandles or HA toggle change
  useEffect(() => {
    let sourceCandles = rawCandles;
    if (replayMode && replayIndex >= 0) {
      sourceCandles = rawCandles.slice(0, replayIndex + 1);
    }
    
    if (sourceCandles.length > 0 && candleSeriesRef.current && volumeSeriesRef.current) {
      // Defensively deduplicate and sort source candles to prevent lightweight-charts assertion crashes
      const uniqueCandlesMap = new Map();
      sourceCandles.forEach((c: any) => uniqueCandlesMap.set(c.timestamp, c));
      const deduplicatedCandles = Array.from(uniqueCandlesMap.values()).sort((a: any, b: any) => 
        new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime()
      );

      const candlesToUse = isHeikinAshi ? toHeikinAshi(deduplicatedCandles) : deduplicatedCandles
      
      const getTime = (timestamp: string): Time => {
        const isDaily = timeframe === '1d' || timeframe === '1w' || timeframe === '1mo';
        if (isDaily) {
          return timestamp.split('T')[0] as Time;
        }
        // Force the exchange local time to render perfectly by faking UTC
        const fakeUtcString = timestamp.substring(0, 19) + 'Z';
        return (new Date(fakeUtcString).getTime() / 1000) as Time;
      }

      // Track seen times to rigorously prevent duplicates in the final chart data
      const seenTimes = new Set();
      const chartData: CandlestickData[] = [];
      const volumeData: HistogramData[] = [];
      const validCandlesToUse: any[] = [];
      
      candlesToUse.forEach((c: any) => {
        const time = getTime(c.timestamp);
        if (!seenTimes.has(time)) {
          seenTimes.add(time);
          validCandlesToUse.push(c);
          chartData.push({ time, open: c.open, high: c.high, low: c.low, close: c.close });
        }
      });
      
      const validTimes = new Set(chartData.map(c => c.time));
      
      validCandlesToUse.forEach((c: any) => {
        volumeData.push({
          time: getTime(c.timestamp),
          value: c.volume,
          color: c.close > c.open ? 'rgba(16, 185, 129, 0.4)' : 'rgba(239, 68, 68, 0.4)'
        });
      });

      // Remove old price lines BEFORE setting new data to prevent scale corruption
      if (tradePriceLinesRef.current.length > 0) {
        tradePriceLinesRef.current.forEach(pl => candleSeriesRef.current?.removePriceLine(pl));
        tradePriceLinesRef.current = [];
      }

      candleSeriesRef.current.setData(chartData)
      volumeSeriesRef.current.setData(volumeData)
      lastCandleRef.current = chartData.length > 0 ? { ...chartData[chartData.length - 1] } : null
      lastVolumeRef.current = volumeData.length > 0 ? { ...volumeData[volumeData.length - 1] } : null
      
      // Force auto-scale reset for the price axis when data changes (e.g. from 1500 to 7)
      if (chartRef.current) {
         chartRef.current.priceScale('right').applyOptions({ autoScale: true });
      }
      
      // Base markers will be assembled below based on toggles
      const obMarkers: any[] = []

      // Compute overlay lines if requested
      if (showIndicators && ema9SeriesRef.current && ema21SeriesRef.current && rsiSeriesRef.current && vwapSeriesRef.current) {
         const ema9Data: LineData[] = []
         const ema21Data: LineData[] = []
         const ema50Data: LineData[] = []
         const ema200Data: LineData[] = []
         const bbUpperData: LineData[] = []
         const bbMiddleData: LineData[] = []
         const bbLowerData: LineData[] = []
         const vwapData: LineData[] = []
         const avwapData: LineData[] = []
         const rsiData: LineData[] = []
         const supertrendData: LineData[] = []
         const macdHistData: HistogramData[] = []
         const macdData: LineData[] = []
         const macdSignalData: LineData[] = []

         validCandlesToUse.forEach((c: any) => {
           const time = getTime(c.timestamp)
           if (c.ema_9 !== null && c.ema_9 !== undefined) ema9Data.push({ time, value: c.ema_9 })
           if (c.ema_21 !== null && c.ema_21 !== undefined) ema21Data.push({ time, value: c.ema_21 })
           if (c.ema_50 !== null && c.ema_50 !== undefined) ema50Data.push({ time, value: c.ema_50 })
           if (c.ema_200 !== null && c.ema_200 !== undefined) ema200Data.push({ time, value: c.ema_200 })
           if (c.bb_upper !== null && c.bb_upper !== undefined) bbUpperData.push({ time, value: c.bb_upper })
           if (c.bb_middle !== null && c.bb_middle !== undefined) bbMiddleData.push({ time, value: c.bb_middle })
           if (c.bb_lower !== null && c.bb_lower !== undefined) bbLowerData.push({ time, value: c.bb_lower })
           if (c.vwap !== null && c.vwap !== undefined) vwapData.push({ time, value: c.vwap })
           if (c.anchored_vwap !== null && c.anchored_vwap !== undefined) avwapData.push({ time, value: c.anchored_vwap })
           if (c.rsi_14 !== null && c.rsi_14 !== undefined) rsiData.push({ time, value: c.rsi_14 })
           if (c.supertrend !== null && c.supertrend !== undefined) supertrendData.push({ time, value: c.supertrend })
           if (c.macd_hist !== null && c.macd_hist !== undefined) macdHistData.push({ time, value: c.macd_hist, color: c.macd_hist >= 0 ? 'rgba(16, 185, 129, 0.6)' : 'rgba(239, 68, 68, 0.6)' })
           if (c.macd !== null && c.macd !== undefined) macdData.push({ time, value: c.macd })
           if (c.macd_signal !== null && c.macd_signal !== undefined) macdSignalData.push({ time, value: c.macd_signal })
           
           if (c.order_block === 'bullish_ob') {
             obMarkers.push({ time, position: 'belowBar', color: '#10b981', shape: 'arrowUp', text: 'Bullish OB' })
           } else if (c.order_block === 'bearish_ob') {
             obMarkers.push({ time, position: 'aboveBar', color: '#ef4444', shape: 'arrowDown', text: 'Bearish OB' })
           }
         })

         ema9SeriesRef.current.setData(ema9Data)
         ema21SeriesRef.current.setData(ema21Data)
         ema50SeriesRef.current?.setData(ema50Data)
         ema200SeriesRef.current?.setData(ema200Data)
         bbUpperSeriesRef.current?.setData(bbUpperData)
         bbMiddleSeriesRef.current?.setData(bbMiddleData)
         bbLowerSeriesRef.current?.setData(bbLowerData)
         vwapSeriesRef.current.setData(vwapData)
         avwapSeriesRef.current?.setData(avwapData)
         rsiSeriesRef.current.setData(rsiData)
         
         if (macdSeriesRef.current) macdSeriesRef.current.setData(macdHistData)
         if (macdLineSeriesRef.current) macdLineSeriesRef.current.setData(macdData)
         if (macdSignalSeriesRef.current) macdSignalSeriesRef.current.setData(macdSignalData)
         if (supertrendSeriesRef.current) {
           supertrendSeriesRef.current.setData(supertrendData)
         }

         // Dynamic Indicator Visibility
         ema9SeriesRef.current?.applyOptions({ visible: showIndicators && (indicatorToggles.ema9 ?? false) })
         ema21SeriesRef.current?.applyOptions({ visible: showIndicators && (indicatorToggles.ema21 ?? false) })
         ema50SeriesRef.current?.applyOptions({ visible: showIndicators && (indicatorToggles.ema50 ?? false) })
         ema200SeriesRef.current?.applyOptions({ visible: showIndicators && (indicatorToggles.ema200 ?? false) })
         bbUpperSeriesRef.current?.applyOptions({ visible: showIndicators && (indicatorToggles.bb ?? false) })
         bbMiddleSeriesRef.current?.applyOptions({ visible: showIndicators && (indicatorToggles.bb ?? false) })
         bbLowerSeriesRef.current?.applyOptions({ visible: showIndicators && (indicatorToggles.bb ?? false) })
         vwapSeriesRef.current?.applyOptions({ visible: showIndicators && (indicatorToggles.vwap ?? false) })
         supertrendSeriesRef.current?.applyOptions({ visible: showIndicators && (indicatorToggles.supertrend ?? false) })
         volumeSeriesRef.current?.applyOptions({ visible: showIndicators && (indicatorToggles.volume ?? false) })
      } else {
         ema9SeriesRef.current?.setData([])
         ema21SeriesRef.current?.setData([])
         ema50SeriesRef.current?.setData([])
         ema200SeriesRef.current?.setData([])
         bbUpperSeriesRef.current?.setData([])
         bbMiddleSeriesRef.current?.setData([])
         bbLowerSeriesRef.current?.setData([])
         vwapSeriesRef.current?.setData([])
         avwapSeriesRef.current?.setData([])
         rsiSeriesRef.current?.setData([])
         if (supertrendSeriesRef.current) {
           supertrendSeriesRef.current.setData([])
         }
      }
      
      // Merge pattern markers, OB markers, and Event markers
         if (candleSeriesRef.current) {
            const allMarkers: any[] = []
            
            if (showIndicators) {
                allMarkers.push(...obMarkers)
            }
            
            if (selectedPattern) {
              const markers: any[] = patterns.filter(p => p.pattern === selectedPattern).map(p => {
                const isBullish = p.pattern.includes('Bullish') || p.pattern.includes('Hammer')
                return {
                  time: getTime(p.timestamp),
                  position: isBullish ? 'belowBar' : 'aboveBar',
                  color: isBullish ? '#10b981' : '#ef4444',
                  shape: isBullish ? 'arrowUp' : 'arrowDown',
                  text: p.pattern
                }
              })
              allMarkers.push(...markers)
            }
            
            if (showEvents && events) {
              // Rewritten snap: find closest candle by epoch, return EXACTLY that candle's chartData.time
              // This guarantees the returned value is always in validTimes
              const snapToValidTime = (isoDateStr: string): Time | null => {
                 if (!isoDateStr || chartData.length === 0) return null;
                 
                 // Normalize: handle timezone offset like +05:30 and spaces
                 const safeDateStr = isoDateStr.toString().trim()
                   .replace(' ', 'T')  // "2024-01-15 00:00:00" → "2024-01-15T00:00:00"
                   .replace(/([+-]\d{2})(\d{2})$/, '$1:$2') // Fix missing colon in +0530 → +05:30
                 
                 const targetEpoch = new Date(safeDateStr).getTime();
                 if (isNaN(targetEpoch)) {
                   console.warn('[Events] Could not parse date:', isoDateStr);
                   return null;
                 }
 
                 let closestIndex = 0;
                 let minDiff = Infinity;
                 
                 for (let i = 0; i < rawCandles.length; i++) {
                    const cEpoch = new Date(rawCandles[i].timestamp.replace(' ', 'T')).getTime();
                    const diff = Math.abs(cEpoch - targetEpoch);
                    if (diff < minDiff) {
                       minDiff = diff;
                       closestIndex = i;
                    }
                 }
                 // Return the EXACT chartData time so validTimes.has() always passes
                 return chartData[closestIndex]?.time ?? null;
              };

              events.dividends?.forEach((d: any) => {
                const snappedTime = snapToValidTime(d.date);
                if (snappedTime !== null) {
                  allMarkers.push({
                    time: snappedTime,
                    position: 'belowBar',
                    color: '#8b5cf6',
                    shape: 'arrowUp',
                    text: `₹${d.amount?.toFixed(2) ?? '?'} Div`
                  })
                }
              })
              if (events.earnings_date) {
                const snappedTime = snapToValidTime(events.earnings_date);
                if (snappedTime !== null) {
                  allMarkers.push({
                    time: snappedTime,
                    position: 'aboveBar',
                    color: '#3b82f6',
                    shape: 'arrowDown',
                    text: 'Earnings'
                  })
                }
              }
            }
            
            allMarkers.sort((a, b) => {
              const tA = typeof a.time === 'string' ? new Date(a.time).getTime() : a.time as number
              const tB = typeof b.time === 'string' ? new Date(b.time).getTime() : b.time as number
              return tA - tB
            })
            
            // validTimes contains chartData[i].time exactly; snapped times are guaranteed to match
            const validMarkers = allMarkers.filter(m => validTimes.has(m.time));
            candleSeriesRef.current.setMarkers(validMarkers)
            
            // Render Strategy Tester Visual Markers (Price Lines)

            if (swingTrade && !swingTrade.error && swingTrade.action !== 'HOLD' && swingTrade.trade_plan) {
              const entryLine = candleSeriesRef.current?.createPriceLine({
                  price: swingTrade.trade_plan.entry_price,
                  color: 'rgba(59, 130, 246, 0.8)', // blue
                  lineWidth: 2,
                  lineStyle: 2,
                  axisLabelVisible: true,
                  title: 'Entry',
              });
              const slLine = candleSeriesRef.current?.createPriceLine({
                  price: swingTrade.trade_plan.stop_loss,
                  color: 'rgba(239, 68, 68, 0.8)', // red
                  lineWidth: 2,
                  lineStyle: 2,
                  axisLabelVisible: true,
                  title: 'Stop Loss',
              });
              const targetLine = candleSeriesRef.current?.createPriceLine({
                  price: swingTrade.trade_plan.target_price,
                  color: 'rgba(16, 185, 129, 0.8)', // green
                  lineWidth: 2,
                  lineStyle: 2,
                  axisLabelVisible: true,
                  title: 'Target',
              });
              if (entryLine) tradePriceLinesRef.current.push(entryLine);
              if (slLine) tradePriceLinesRef.current.push(slLine);
              if (targetLine) tradePriceLinesRef.current.push(targetLine);
            }
         }
      
      // Handle Compare Series Render
      if (compareData.length > 0 && chartRef.current) {
        if (!compareSeriesRef.current) {
          compareSeriesRef.current = chartRef.current.addLineSeries({ 
            color: '#fbbf24', 
            lineWidth: 2,
            priceScaleId: 'right'
          });
          chartRef.current.priceScale('right').applyOptions({
            mode: 2, // Percentage scale
          });
        }
        const compChartData: LineData[] = compareData.map((c: any) => ({
          time: getTime(c.timestamp),
          value: c.close,
        })).filter(c => validTimes.has(c.time));
        
        let visibleCompData = compChartData;
        if (replayMode && replayIndex >= 0) {
           visibleCompData = compChartData.slice(0, replayIndex + 1);
        }
        compareSeriesRef.current.setData(visibleCompData);
      } else {
        if (compareSeriesRef.current && chartRef.current) {
          chartRef.current.removeSeries(compareSeriesRef.current);
          compareSeriesRef.current = null;
          chartRef.current.priceScale('right').applyOptions({
            mode: 0, // Normal scale
          });
        }
      }
      
      const totalCandles = sourceCandles.length;
      if (totalCandles > 0) {
        // By default, don't squish all data. Show the last 60 candles (e.g. ~3 months on 1D, ~2 days on 15m)
        const visibleCandles = Math.min(60, totalCandles);
        const fromIndex = totalCandles - visibleCandles;
        const toIndex = totalCandles - 1;
        
        chartRef.current?.timeScale().setVisibleLogicalRange({ from: fromIndex, to: toIndex })
        macdChartRef.current?.timeScale().setVisibleLogicalRange({ from: fromIndex, to: toIndex })
      } else {
        chartRef.current?.timeScale().fitContent()
        macdChartRef.current?.timeScale().fitContent()
      }

      
      const isDaily = timeframe === '1d' || timeframe === '1w' || timeframe === '1mo';
      chartRef.current?.applyOptions({ timeScale: { timeVisible: !isDaily } })
    }
  }, [rawCandles, isHeikinAshi, showIndicators, patterns, showEvents, events, timeframe, swingTrade, selectedPattern, compareData, replayMode, replayIndex])

  // Auto-pan to selected pattern
  useEffect(() => {
    if (selectedPattern && chartRef.current && rawCandles.length > 0 && patterns.length > 0) {
      // Find the most recent occurrence of this pattern
      const matchingPatterns = patterns.filter(p => p.pattern === selectedPattern);
      if (matchingPatterns.length > 0) {
        const latestPattern = matchingPatterns[matchingPatterns.length - 1];
        const patternIndex = rawCandles.findIndex(c => c.timestamp === latestPattern.timestamp);
        
        if (patternIndex !== -1) {
          // Pan to show this pattern (40 candles before, 10 after)
          const fromIndex = Math.max(0, patternIndex - 40);
          const toIndex = Math.min(rawCandles.length - 1, patternIndex + 10);
          chartRef.current.timeScale().setVisibleLogicalRange({ from: fromIndex, to: toIndex });
        }
      }
    }
  }, [selectedPattern, patterns, rawCandles]);

  // Dynamic Indicator Series & Sub-Chart Visibility Sync
  useEffect(() => {
    ema9SeriesRef.current?.applyOptions({ visible: showIndicators && (indicatorToggles.ema9 ?? false) })
    ema21SeriesRef.current?.applyOptions({ visible: showIndicators && (indicatorToggles.ema21 ?? false) })
    ema50SeriesRef.current?.applyOptions({ visible: showIndicators && (indicatorToggles.ema50 ?? false) })
    ema200SeriesRef.current?.applyOptions({ visible: showIndicators && (indicatorToggles.ema200 ?? false) })
    bbUpperSeriesRef.current?.applyOptions({ visible: showIndicators && (indicatorToggles.bb ?? false) })
    bbMiddleSeriesRef.current?.applyOptions({ visible: showIndicators && (indicatorToggles.bb ?? false) })
    bbLowerSeriesRef.current?.applyOptions({ visible: showIndicators && (indicatorToggles.bb ?? false) })
    vwapSeriesRef.current?.applyOptions({ visible: showIndicators && (indicatorToggles.vwap ?? false) })
    supertrendSeriesRef.current?.applyOptions({ visible: showIndicators && (indicatorToggles.supertrend ?? false) })
    volumeSeriesRef.current?.applyOptions({ visible: showIndicators && (indicatorToggles.volume ?? false) })

    const timer = setTimeout(() => {
      if (isChartDisposedRef.current) return
      try {
        if (chartContainerRef.current && chartRef.current) {
          chartRef.current.applyOptions({ width: chartContainerRef.current.clientWidth })
        }
        if (rsiContainerRef.current && rsiChartRef.current) {
          rsiChartRef.current.applyOptions({ width: rsiContainerRef.current.clientWidth })
        }
        if (macdContainerRef.current && macdChartRef.current) {
          macdChartRef.current.applyOptions({ width: macdContainerRef.current.clientWidth })
        }
      } catch {}
    }, 50)
    return () => clearTimeout(timer)
  }, [showIndicators, indicatorToggles])

  // Fix Lightweight Charts 0-width issue when container changes from display: none to display: block
  useEffect(() => {
    const timer = setTimeout(() => {
      if (isChartDisposedRef.current) return
      try {
        if (chartContainerRef.current && chartRef.current) {
          chartRef.current.applyOptions({ width: chartContainerRef.current.clientWidth });
        }
        if (rsiContainerRef.current && rsiChartRef.current) {
          rsiChartRef.current.applyOptions({ width: rsiContainerRef.current.clientWidth });
        }
        if (macdContainerRef.current && macdChartRef.current) {
          macdChartRef.current.applyOptions({ width: macdContainerRef.current.clientWidth });
        }
      } catch {}
    }, 50); // allow DOM to update
    return () => clearTimeout(timer);
  }, [showIndicators, showVolumeProfile]);

  // Apply Theme to Lightweight Charts Dynamically
  useEffect(() => {
    const bgColor = theme === 'light' ? '#ffffff' : '#0f1629';
    const textColor = theme === 'light' ? '#444444' : '#8b9dc3';
    const gridColor = theme === 'light' ? '#f0f0f0' : '#1e2d4a';
    
    const applyThemeToChart = (chart: IChartApi | null) => {
      if (!chart) return;
      chart.applyOptions({
        layout: { background: { color: bgColor }, textColor: textColor },
        grid: { vertLines: { color: gridColor }, horzLines: { color: gridColor } },
        timeScale: { borderColor: gridColor },
        rightPriceScale: { borderColor: gridColor },
      });
    };

    applyThemeToChart(chartRef.current);
    applyThemeToChart(rsiChartRef.current);
    applyThemeToChart(macdChartRef.current);
  }, [theme]);

  // Load F&O Max Pain & Gamma Flip price lines (`U-237`)
  useEffect(() => {
    const reqSym = symbol
    if (!showFnoLevels) {
      setFnoLevels(null)
      return
    }
    marketApi.getOptionsGex(symbol)
      .then((res) => {
        if (activeSymbolRef.current !== reqSym) return
        const g = res.data || {}
        const mp = Number(g?.max_pain_pin_band?.max_pain ?? 0)
        const gf = Number(g?.gex?.gamma_flip_level ?? 0)
        setFnoLevels({
          max_pain: mp > 0 ? mp : undefined,
          gamma_flip: gf > 0 ? gf : undefined,
        })
      })
      .catch(() => setFnoLevels(null))
  }, [symbol, showFnoLevels])

  useEffect(() => {
    const series = candleSeriesRef.current
    if (!series || !showFnoLevels || !fnoLevels) return
    const lines: any[] = []
    if (fnoLevels.max_pain && fnoLevels.max_pain > 0) {
      lines.push(series.createPriceLine({ price: fnoLevels.max_pain, color: '#f59e0b', lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title: 'Max Pain' }))
    }
    if (fnoLevels.gamma_flip && fnoLevels.gamma_flip > 0) {
      lines.push(series.createPriceLine({ price: fnoLevels.gamma_flip, color: '#3b82f6', lineWidth: 1, lineStyle: 1, axisLabelVisible: true, title: 'Gamma Flip' }))
    }
    return () => {
      lines.forEach((l) => {
        try { series.removePriceLine(l) } catch {}
      })
    }
  }, [fnoLevels, showFnoLevels])

  // Auto-Chartist Overlays: Trendlines, Parallel Channel Rails, Buy/Sell Zones (+8 bars forward) & Fibonacci Levels
  useEffect(() => {
    const series = candleSeriesRef.current
    const chart = chartRef.current
    if (!series || !showAutoChartist || !chartistData || !chartistData.available) {
      try { chart?.timeScale().applyOptions({ rightOffset: 2 }) } catch {}
      return
    }

    try { chart?.timeScale().applyOptions({ rightOffset: 10 }) } catch {}

    const toChartTime = (ts: string | number): Time | null => {
      if (typeof ts === 'number') return ts as Time
      if (!ts) return null
      const isDaily = timeframe === '1d' || timeframe === '1w' || timeframe === '1mo'
      if (isDaily) return ts.split('T')[0] as Time
      const fakeUtcString = ts.substring(0, 19) + 'Z'
      const ms = new Date(fakeUtcString).getTime()
      return Number.isFinite(ms) ? ((ms / 1000) as Time) : null
    }

    const primitives: any[] = []
    const priceLines: any[] = []

    const attachLine = (
      p1Time: string | number,
      p1Price: number,
      p2Time: string | number,
      p2Price: number,
      opts: { color: string; lineWidth?: number; dashed?: boolean; extendBars?: number }
    ) => {
      const t1 = toChartTime(p1Time)
      const t2 = toChartTime(p2Time)
      if (!t1 || !t2 || !Number.isFinite(p1Price) || !Number.isFinite(p2Price)) return
      try {
        const prim = new TrendlinePrimitive({ time: t1, price: p1Price }, { time: t2, price: p2Price }, opts)
        series.attachPrimitive(prim)
        primitives.push(prim)
      } catch {}
    }

    if (Array.isArray(chartistData.trendlines)) {
      chartistData.trendlines.forEach((tl: any) => {
        const isRes = tl.kind === 'RESISTANCE_TRENDLINE'
        attachLine(tl.start_time, tl.start_price, tl.end_time, tl.end_price, {
          color: isRes ? '#f43f5e' : '#10b981',
          lineWidth: 2,
          dashed: false,
          extendBars: 8,
        })
      })
    }

    if (chartistData.channel?.upper_line && chartistData.channel?.lower_line) {
      const u = chartistData.channel.upper_line
      const l = chartistData.channel.lower_line
      attachLine(u.start_time, u.start_price, u.end_time, u.end_price, {
        color: 'rgba(56, 189, 248, 0.85)',
        lineWidth: 1.5,
        dashed: true,
        extendBars: 8,
      })
      attachLine(l.start_time, l.start_price, l.end_time, l.end_price, {
        color: 'rgba(56, 189, 248, 0.85)',
        lineWidth: 1.5,
        dashed: true,
        extendBars: 8,
      })
    }

    if (chartistData.buy_zone) {
      const bz = chartistData.buy_zone
      const tStart = toChartTime(bz.start_time)
      const tEnd = toChartTime(bz.end_time)
      if (tStart && tEnd && Number.isFinite(bz.low) && Number.isFinite(bz.high)) {
        try {
          const box = new ZoneBoxPrimitive(tStart, tEnd, Number(bz.low), Number(bz.high), {
            fillColor: 'rgba(16, 185, 129, 0.14)',
            borderColor: '#10b981',
            label: `BUY ZONE ₹${Number(bz.low).toFixed(0)}-₹${Number(bz.high).toFixed(0)}`,
            extendBars: 8,
          })
          series.attachPrimitive(box)
          primitives.push(box)
        } catch {}
      }
      if (Number.isFinite(Number(bz.mid)) && Number(bz.mid) > 0) {
        try {
          priceLines.push(series.createPriceLine({ price: Number(bz.mid), color: '#10b981', lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title: 'BUY ZONE' }))
        } catch {}
      }
      if (Number.isFinite(Number(bz.stop_loss)) && Number(bz.stop_loss) > 0) {
        try {
          priceLines.push(series.createPriceLine({ price: Number(bz.stop_loss), color: '#f43f5e', lineWidth: 1, lineStyle: 3, axisLabelVisible: true, title: 'CHART SL' }))
        } catch {}
      }
    }

    if (chartistData.sell_zone) {
      const sz = chartistData.sell_zone
      const tStart = toChartTime(sz.start_time)
      const tEnd = toChartTime(sz.end_time)
      if (tStart && tEnd && Number.isFinite(sz.low) && Number.isFinite(sz.high)) {
        try {
          const box = new ZoneBoxPrimitive(tStart, tEnd, Number(sz.low), Number(sz.high), {
            fillColor: 'rgba(239, 68, 68, 0.14)',
            borderColor: '#ef4444',
            label: `SELL ZONE ₹${Number(sz.low).toFixed(0)}-₹${Number(sz.high).toFixed(0)}`,
            extendBars: 8,
          })
          series.attachPrimitive(box)
          primitives.push(box)
        } catch {}
      }
      if (Number.isFinite(Number(sz.mid)) && Number(sz.mid) > 0) {
        try {
          priceLines.push(series.createPriceLine({ price: Number(sz.mid), color: '#ef4444', lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title: 'SELL ZONE' }))
        } catch {}
      }
    }

    if (Array.isArray(chartistData.divergences)) {
      chartistData.divergences.slice(0, 2).forEach((dv: any) => {
        attachLine(dv.start_time, dv.start_price, dv.end_time, dv.end_price, {
          color: dv.direction === 'BULLISH' ? '#22d3ee' : '#fb923c',
          lineWidth: 2,
          dashed: true,
        })
      })
    }

    const fibLevels = chartistData.fibonacci?.levels
    if (fibLevels) {
      const fibDefs: Array<[string, string, string]> = [
        ['0.382', 'Fib 0.382', 'rgba(148, 163, 184, 0.65)'],
        ['0.500', 'Fib 0.500', 'rgba(251, 191, 36, 0.75)'],
        ['0.618', 'Fib 0.618 (GP)', '#f59e0b'],
        ['1.618_ext', 'Fib 1.618 Ext', 'rgba(168, 85, 247, 0.75)'],
      ]
      fibDefs.forEach(([key, title, color]) => {
        const val = Number(fibLevels[key])
        if (Number.isFinite(val) && val > 0) {
          try {
            priceLines.push(series.createPriceLine({ price: val, color, lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title }))
          } catch {}
        }
      })
    }

    if (Array.isArray(chartistData.chart_patterns) && chartistData.chart_patterns.length > 0) {
      const topPat = chartistData.chart_patterns[0]
      if (Number.isFinite(Number(topPat.target)) && Number(topPat.target) > 0) {
        try {
          priceLines.push(series.createPriceLine({
            price: Number(topPat.target),
            color: topPat.direction === 'BULLISH' ? '#10b981' : '#ef4444',
            lineWidth: 1,
            lineStyle: 1,
            axisLabelVisible: true,
            title: `${topPat.label} Target`,
          }))
        } catch {}
      }
    }

    return () => {
      primitives.forEach((p) => {
        try { series.detachPrimitive(p) } catch {}
      })
      priceLines.forEach((pl) => {
        try { series.removePriceLine(pl) } catch {}
      })
    }
  }, [chartistData, showAutoChartist, timeframe, rawCandles])

  // Load Volume Profile
  useEffect(() => {
    const reqSym = symbol
    if (showVolumeProfile) {
      stocksApi.getVolumeProfile(symbol, timeframe)
        .then(res => {
          if (activeSymbolRef.current === reqSym) {
            setVolumeProfile(res.data)
          }
        })
        .catch(err => console.error('VP load error:', err))
    }
  }, [symbol, timeframe, showVolumeProfile])

  useEffect(() => {
    const series = candleSeriesRef.current
    if (!series || !showVolumeProfile || !volumeProfile) return
    const lines: any[] = []
    const poc = Number(volumeProfile.poc_price ?? volumeProfile.poc ?? 0)
    const vah = Number(volumeProfile.vah ?? 0)
    const val = Number(volumeProfile.val ?? 0)
    if (poc > 0) lines.push(series.createPriceLine({ price: poc, color: '#fbbf24', lineWidth: 2, lineStyle: 0, axisLabelVisible: true, title: 'POC' }))
    if (vah > 0) lines.push(series.createPriceLine({ price: vah, color: '#10b981', lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title: 'VAH' }))
    if (val > 0) lines.push(series.createPriceLine({ price: val, color: '#ef4444', lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title: 'VAL' }))
    if (Array.isArray(volumeProfile.naked_pocs)) {
      volumeProfile.naked_pocs.slice(0, 2).forEach((np: number) => {
        if (np > 0) lines.push(series.createPriceLine({ price: Number(np), color: '#a855f7', lineWidth: 1, lineStyle: 3, axisLabelVisible: true, title: 'nPOC' }))
      })
    }
    return () => {
      lines.forEach((l) => {
        try { series.removePriceLine(l) } catch {}
      })
    }
  }, [volumeProfile, showVolumeProfile])

  async function loadChartData() {
    const reqSym = symbol
    const reqId = ++loadRequestIdRef.current
    setLoading(true)
    setAuditTracked(false)
    setUserBoughtThis(false)
    try {
      const [insightRes, sentimentRes, infoRes] = await Promise.allSettled([
        stocksApi.getInsight(reqSym, timeframe, anchorDate),
        aiApi.sentiment(reqSym),
        stocksApi.getInfo(reqSym),
      ])

      if (reqId !== loadRequestIdRef.current || activeSymbolRef.current !== reqSym) return

      if (insightRes.status === 'fulfilled') {
        const insight = insightRes.value.data
        setRawCandles(insight.candles || [])
        setQuote(insight.quote || null)
        quoteRef.current = insight.quote || null
        setPatterns(insight.patterns || [])
        setSignals(insight.signals || [])
        setAiScore(insight.ai_score || null)
        setRisk(insight.risk || null)
        setSwingTrade(insight.swing_trade || null)
        setEvents(insight.events || null)
        setIndicators(insight.indicators)
        setChartistData(insight.chartist || null)
      } else {
        // Handle failed API insights (like timeouts) safely without showing fake data
        setRawCandles([])
        setSwingTrade(null)
      }
      if (sentimentRes.status === 'fulfilled') setSentiment(sentimentRes.value.data)
      if (infoRes.status === 'fulfilled') setInfo(infoRes.value.data)

    } catch (err) {
      console.error('Chart load error:', err)
    } finally {
      if (reqId === loadRequestIdRef.current) setLoading(false)
    }
  }

  const handleTrackInAudit = async (asUserBought = false) => {
    if (!swingTrade || !swingTrade.trade_plan) return
    setIsTrackingAudit(true)
    try {
      const entryVal = Number(swingTrade.trade_plan.entry_price || info?.currentPrice || quote?.price || 0)
      const payload = {
        symbol: symbol,
        buy_price: entryVal,
        target_price: Number(swingTrade.trade_plan.target_price || 0),
        stop_loss: Number(swingTrade.trade_plan.stop_loss || 0),
        target_1: swingTrade.trade_plan.targets?.[0]?.price ? Number(swingTrade.trade_plan.targets[0].price) : undefined,
        target_2: swingTrade.trade_plan.targets?.[1]?.price ? Number(swingTrade.trade_plan.targets[1].price) : undefined,
        target_3: swingTrade.trade_plan.targets?.[2]?.price ? Number(swingTrade.trade_plan.targets[2].price) : undefined,
        reward_to_risk: Number(swingTrade.trade_plan.reward_to_risk || 2.0),
        total_score: Number(swingTrade.total_score || 0),
        company_name: info?.shortName || info?.longName || symbol,
        allocated_capital: 100000.0,
        user_bought: asUserBought,
        user_buy_price: asUserBought ? entryVal : undefined,
        notes: asUserBought
          ? `User explicitly bought @ ₹${entryVal.toFixed(2)} from Chart Swing Analysis`
          : `Cataloged from ChartPage Swing Analysis. Action: ${swingTrade.action}`,
      }
      await swingAuditApi.track(payload)
      setAuditTracked(true)
      if (asUserBought) {
        setUserBoughtThis(true)
        toast.success(`Trade logged! You bought ${symbol} @ ₹${entryVal.toFixed(2)}. Tracking in 11-Day Excel audit!`)
      } else {
        toast.success(`${symbol} successfully tracked in 11-Day Swing Trade Audit!`)
      }
    } catch (err: any) {
      console.error('Audit track error:', err)
      toast.error(err.response?.data?.detail || 'Failed to track in 11-Day Swing Audit')
    } finally {
      setIsTrackingAudit(false)
    }
  }

  const [downloadingExcel, setDownloadingExcel] = useState(false)

  const handleDownloadLatestExcel = async () => {
    setDownloadingExcel(true)
    try {
      const filename = await swingAuditApi.downloadLatestExcel()
      toast.success(`Audit Excel downloaded: ${filename}`)
    } catch (err: any) {
      console.error('Audit Excel download failed:', err)
      toast.error(err.message || 'Failed to download audit Excel')
    } finally {
      setDownloadingExcel(false)
    }
  }

  // Continuous polling fallback to update live quote and active candle when WebSocket is not connected
  useEffect(() => {
    if (!symbol) return

    const pollTimer = setInterval(async () => {
      // Skip REST polling if client is offline or WebSocket has delivered fresh advancing ticks recently
      if (typeof navigator !== 'undefined' && !navigator.onLine) return
      if (isWsConnectedRef.current && Date.now() - lastFreshWsTickTimeRef.current < 8000) return

      try {
        const reqSym = symbol
        const res = await stocksApi.getQuote(reqSym)
        if (activeSymbolRef.current !== reqSym) return
        if (res.data && res.data.price > 0) {
          const newPrice = Number(res.data.price)
          quoteRef.current = res.data
          tickListenersRef.current.forEach(listener => listener(res.data))

          // Dynamically update the latest live candle in the chart in real-time
          if (candleSeriesRef.current && lastCandleRef.current) {
            const currentLast = lastCandleRef.current
            const updatedCandle: CandlestickData = {
              time: currentLast.time,
              open: currentLast.open,
              high: Math.max(Number(currentLast.high), newPrice),
              low: Math.min(Number(currentLast.low), newPrice),
              close: newPrice,
            }
            lastCandleRef.current = updatedCandle
            try {
              candleSeriesRef.current.update(updatedCandle)
            } catch (_) {}

            // Dynamically update volume bar if provided
            if (volumeSeriesRef.current && lastVolumeRef.current && res.data.volume) {
              const currentVol = lastVolumeRef.current
              const updatedVol: HistogramData = {
                time: currentVol.time,
                value: Number(res.data.volume),
                color: newPrice >= Number(currentLast.open)
                  ? 'rgba(16, 185, 129, 0.4)' 
                  : 'rgba(239, 68, 68, 0.4)'
              }
              lastVolumeRef.current = updatedVol
              try {
                volumeSeriesRef.current.update(updatedVol)
              } catch (_) {}
            }
          }
        }
      } catch (_) {}
    }, 5000)

    return () => clearInterval(pollTimer)
  }, [symbol])

  // WebSocket for live quote updates with exponential backoff auto-reconnect and RAF smoothing
  useEffect(() => {
    if (!symbol || !isWebSocketSupportedOnHost()) return

    let isMounted = true

    const scheduleReconnect = () => {
      if (!user || !isWebSocketSupportedOnHost() || !isMounted || !isBrowserOnline()) return
      if (reconnectTimerRef.current !== null) return

      reconnectAttemptsRef.current += 1
      const delay = nextBackoffMs(reconnectAttemptsRef.current, 1500, 60000) + Math.random() * 500

      reconnectTimerRef.current = window.setTimeout(() => {
        reconnectTimerRef.current = null
        connectWebSocket()
      }, delay)
    }

    const connectWebSocket = async () => {
      if (!user || !isMounted || !isBrowserOnline()) return

      if (wsRef.current) {
        const socket = wsRef.current
        socket.onmessage = null
        socket.onerror = null
        socket.onclose = null
        try {
          if (socket.readyState === WebSocket.CONNECTING) {
            socket.onopen = () => { try { socket.close() } catch (_) {} }
          } else if (socket.readyState === WebSocket.OPEN) {
            socket.close()
          }
        } catch (_) {}
        wsRef.current = null
      }

      const wsUrl = await fetchWsTicketUrl()
      if (!isMounted) return
      if (!wsUrl) {
        scheduleReconnect()
        return
      }

      try {
        const ws = new WebSocket(wsUrl)
        wsRef.current = ws

        ws.onopen = () => {
          if (!isMounted) return
          isWsConnectedRef.current = true
          reconnectAttemptsRef.current = 0
          if (ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ type: 'subscribe', channel: 'market_data', symbol }))
          }
        }

        ws.onerror = () => {
          isWsConnectedRef.current = false
        }

        ws.onclose = (event: CloseEvent) => {
          isWsConnectedRef.current = false
          if (event.code === 1008 || event.code === 4401 || event.code === 4003) {
            if (reconnectTimerRef.current !== null) {
              window.clearTimeout(reconnectTimerRef.current)
              reconnectTimerRef.current = null
            }
            if (typeof window !== 'undefined') {
              window.dispatchEvent(new CustomEvent('auth_session_expired'))
            }
            return
          }
          scheduleReconnect()
        }

        ws.onmessage = (event) => {
          if (!isMounted) return
          try {
            const data = JSON.parse(event.data)
            const cleanParam = symbol.replace(/\.NS$/, '').replace(/\.BO$/, '').toUpperCase()
            const cleanMsg = (data.symbol || '').replace(/\.NS$/, '').replace(/\.BO$/, '').toUpperCase()

            if (data.type === 'market_update' && (cleanMsg === cleanParam || cleanMsg === symbol.toUpperCase())) {
              lastWsTickTimeRef.current = Date.now()
              const newPrice = Number(data.price)
              if (Number.isFinite(newPrice) && newPrice > 0) {
                const payloadSig = `${newPrice}|${data.volume ?? ''}|${data.timestamp ?? ''}`
                if (payloadSig !== lastWsPayloadSigRef.current) {
                  lastWsPayloadSigRef.current = payloadSig
                  lastFreshWsTickTimeRef.current = Date.now()
                }
                quoteRef.current = {
                  ...(quoteRef.current || {}),
                  price: newPrice,
                  change: data.change !== undefined ? data.change : quoteRef.current?.change,
                  change_pct: data.change_pct !== undefined ? data.change_pct : quoteRef.current?.change_pct,
                  volume: data.volume !== undefined ? data.volume : quoteRef.current?.volume,
                }

                // Forward tick to memoized LiveQuoteHeader without re-rendering ChartPage
                tickListenersRef.current.forEach(listener => listener(data))

                // Buffer candlestick and volume chart series updates via requestAnimationFrame
                if (candleSeriesRef.current && lastCandleRef.current) {
                  const currentLast = lastCandleRef.current
                  pendingCandleRef.current = {
                    time: currentLast.time,
                    open: currentLast.open,
                    high: Math.max(Number(currentLast.high), newPrice),
                    low: Math.min(Number(currentLast.low), newPrice),
                    close: newPrice,
                  }
                  lastCandleRef.current = pendingCandleRef.current
                }

                if (volumeSeriesRef.current && lastVolumeRef.current && data.volume) {
                  const currentVol = lastVolumeRef.current
                  pendingVolumeRef.current = {
                    time: currentVol.time,
                    value: Number(data.volume),
                    color: (lastCandleRef.current && lastCandleRef.current.close >= lastCandleRef.current.open)
                      ? 'rgba(16, 185, 129, 0.4)'
                      : 'rgba(239, 68, 68, 0.4)'
                  }
                  lastVolumeRef.current = pendingVolumeRef.current
                }

                if (rafChartIdRef.current === null) {
                  rafChartIdRef.current = requestAnimationFrame(() => {
                    rafChartIdRef.current = null
                    if (candleSeriesRef.current && pendingCandleRef.current) {
                      try {
                        candleSeriesRef.current.update(pendingCandleRef.current)
                      } catch (_) {}
                      pendingCandleRef.current = null
                    }
                    if (volumeSeriesRef.current && pendingVolumeRef.current) {
                      try {
                        volumeSeriesRef.current.update(pendingVolumeRef.current)
                      } catch (_) {}
                      pendingVolumeRef.current = null
                    }
                  })
                }
              }
            }
          } catch (err) {
            console.error('WebSocket tick processing error:', err)
          }
        }
      } catch (e) {
        console.warn('WebSocket init skipped:', e)
        scheduleReconnect()
      }
    }

    const onOnline = () => {
      if (!isMounted) return
      reconnectAttemptsRef.current = 0
      if (reconnectTimerRef.current !== null) {
        window.clearTimeout(reconnectTimerRef.current)
        reconnectTimerRef.current = null
      }
      connectWebSocket()
    }
    window.addEventListener('online', onOnline)

    connectWebSocket()

    return () => {
      isMounted = false
      window.removeEventListener('online', onOnline)
      if (reconnectTimerRef.current !== null) {
        window.clearTimeout(reconnectTimerRef.current)
        reconnectTimerRef.current = null
      }
      if (rafChartIdRef.current !== null) {
        cancelAnimationFrame(rafChartIdRef.current)
        rafChartIdRef.current = null
      }
      if (wsRef.current) {
        const socket = wsRef.current
        socket.onmessage = null
        socket.onerror = null
        socket.onclose = null
        try {
          if (socket.readyState === WebSocket.CONNECTING) {
            socket.onopen = () => { try { socket.close() } catch (_) {} }
          } else if (socket.readyState === WebSocket.OPEN) {
            socket.close()
          }
        } catch (_) {}
        wsRef.current = null
      }
      isWsConnectedRef.current = false
    }
  }, [symbol, user?.id])


  function handleSearch(e: React.FormEvent) {
    e.preventDefault()
    const cleaned = searchInput.toUpperCase().trim().replace('.NS', '')
    setSymbol(cleaned)
    // Navigate WITHOUT symbol in the URL to keep user activity private
    navigate('/chart', { state: { symbol: cleaned }, replace: true })
  }

  function handleCompareSearch(e: React.FormEvent) {
    e.preventDefault()
    if (!compareInput.trim()) {
      setCompareSymbol(null)
      return
    }
    const cleaned = compareInput.toUpperCase().trim().replace('.NS', '') + '.NS'
    setCompareSymbol(cleaned)
  }

  const signal = signals[0]
  const signalClass = signal?.type === 'BUY' ? 'badge-buy' : signal?.type === 'SELL' ? 'badge-sell' : signal?.type === 'WATCH' ? 'badge-watch' : 'badge-hold'
  const aiClass = aiScore?.score === 'BUY' ? 'badge-buy' : aiScore?.score === 'SELL' ? 'badge-sell' : 'badge-hold'

  const generatePDFReport = async () => {
    try {
      const { jsPDF } = await import('jspdf');
      const doc = new jsPDF('p', 'pt', 'a4');
      const margin = 40;
      const pageWidth = doc.internal.pageSize.getWidth();
      
      doc.setFontSize(24);
      doc.setTextColor(30, 41, 59);
      doc.text(`Institutional Research: ${symbol.replace('.NS', '')}`, margin, margin + 20);
      
      doc.setFontSize(10);
      doc.setTextColor(100, 116, 139);
      doc.text(`Generated: ${new Date().toLocaleString('en-IN')} | Timeframe: ${timeframe}`, margin, margin + 40);

      let currentY = margin + 60;
      if (chartRef.current && typeof (chartRef.current as any).takeScreenshot === 'function') {
        try {
          const canvas = (chartRef.current as any).takeScreenshot();
          if (canvas && canvas.width > 0 && canvas.height > 0) {
            const imgData = canvas.toDataURL('image/png');
            const imgWidth = pageWidth - (margin * 2);
            const imgHeight = (canvas.height * imgWidth) / canvas.width;
            doc.addImage(imgData, 'PNG', margin, currentY, imgWidth, imgHeight);
            currentY += imgHeight + 30;
          } else {
            currentY += 20;
          }
        } catch (screenshotErr) {
          console.warn('Screenshot capture failed, continuing with textual report:', screenshotErr);
          currentY += 20;
        }
      } else {
        currentY += 20;
      }
      
      const formatNum = (val: any, decimals = 2): string => {
        if (val === null || val === undefined) return 'N/A';
        const num = typeof val === 'number' ? val : Number(val);
        return isNaN(num) ? 'N/A' : num.toFixed(decimals);
      };

      doc.setFontSize(14);
      doc.setTextColor(30, 41, 59);
      doc.text('1. Market Summary', margin, currentY);
      currentY += 20;
      doc.setFontSize(11);
      const currentQuote = quoteRef.current || quote;
      doc.text(`LTP: Rs. ${formatNum(currentQuote?.price, 2)}`, margin, currentY);
      const low52 = formatNum(currentQuote?.['52w_low'], 2);
      const high52 = formatNum(currentQuote?.['52w_high'], 2);
      const range52Text = (low52 !== 'N/A' && high52 !== 'N/A')
        ? `Day/52W Range: Rs. ${low52} - ${high52}`
        : 'Day/52W Range: N/A';
      doc.text(range52Text, margin + 170, currentY);
      currentY += 30;

      doc.setFontSize(14);
      doc.setTextColor(30, 41, 59);
      doc.text('2. AI Predictive Score', margin, currentY);
      currentY += 20;
      doc.setFontSize(11);
      if (aiScore) {
        const color = aiScore.score === 'BUY' ? [16, 185, 129] : aiScore.score === 'SELL' ? [239, 68, 68] : [245, 158, 11];
        doc.setTextColor(color[0], color[1], color[2]);
        doc.text(`Signal: ${aiScore.score}`, margin, currentY);
        doc.setTextColor(71, 85, 105);
        const confStr = typeof aiScore.confidence === 'number' ? (aiScore.confidence * 100).toFixed(1) : formatNum(aiScore.confidence, 1);
        doc.text(`Confidence: ${confStr}%`, margin + 170, currentY);
        currentY += 20;
        doc.setFontSize(9);
        const topFeatures = Array.isArray(aiScore.explanation)
          ? aiScore.explanation.slice(0, 3).map((e: any) => `${e.feature}: ${e.direction} (${e.contribution})`).join(' | ')
          : '';
        doc.text(`Key Drivers: ${topFeatures || 'N/A'}`, margin, currentY);
      } else {
        doc.setTextColor(71, 85, 105);
        doc.text('AI analysis not available.', margin, currentY);
      }
      currentY += 30;

      doc.setFontSize(14);
      doc.setTextColor(30, 41, 59);
      doc.text('3. Technical Indicators', margin, currentY);
      currentY += 20;
      doc.setFontSize(10);
      doc.setTextColor(71, 85, 105);

      // Extract supertrend safely whether object { value, direction } or scalar number
      let supertrendText = 'N/A';
      if (indicators?.supertrend) {
        if (typeof indicators.supertrend === 'object') {
          const stVal = formatNum(indicators.supertrend.value, 2);
          const stDir = indicators.supertrend.direction && indicators.supertrend.direction !== 'none'
            ? ` (${indicators.supertrend.direction.toUpperCase()})`
            : '';
          supertrendText = stVal !== 'N/A' ? `${stVal}${stDir}` : 'N/A';
        } else {
          supertrendText = formatNum(indicators.supertrend, 2);
        }
      }

      const macdVal = typeof indicators?.macd === 'object' && indicators?.macd !== null
        ? formatNum(indicators.macd.macd, 4)
        : formatNum(indicators?.macd, 4);

      const techMetrics = [
        `RSI (14): ${formatNum(indicators?.rsi_14, 2)}`,
        `MACD: ${macdVal}`,
        `SuperTrend: ${supertrendText}`,
        `EMA 21: ${formatNum(indicators?.ema_21, 2)}`,
        `ATR (14): ${formatNum(indicators?.atr_14, 2)}`,
        `VWAP: ${formatNum(indicators?.vwap, 2)}`
      ];
      techMetrics.forEach((metric, index) => {
        const col = index % 3;
        const row = Math.floor(index / 3);
        doc.text(metric, margin + (col * 170), currentY + (row * 20));
      });
      currentY += Math.ceil(techMetrics.length / 3) * 20 + 20;

      doc.setFontSize(14);
      doc.setTextColor(30, 41, 59);
      doc.text('4. Risk Analysis & Quantitative Projections', margin, currentY);
      currentY += 20;
      doc.setFontSize(10);
      doc.setTextColor(71, 85, 105);

      const riskMetrics = [
        `Risk Level: ${risk?.level || 'N/A'}`,
        `Volatility (Ann.): ${formatNum(risk?.annualized_volatility_pct, 2)}%`,
        `Max Drawdown: ${formatNum(risk?.max_drawdown_pct, 2)}%`,
        `Downside Vol: ${formatNum(risk?.downside_volatility_pct, 2)}%`,
        `Period Return: ${formatNum(risk?.period_return_pct, 2)}%`,
        `Sharpe Ratio: ${formatNum(risk?.sharpe_ratio, 2)}`,
        `Sortino Ratio: ${formatNum(risk?.sortino_ratio, 2)}`,
        `VaR 95%: ${formatNum(risk?.value_at_risk_95_pct, 2)}%`,
        `CVaR 95%: ${formatNum(risk?.expected_shortfall_cvar_95_pct, 2)}%`,
      ];
      riskMetrics.forEach((metric, index) => {
        const col = index % 3;
        const row = Math.floor(index / 3);
        doc.text(metric, margin + (col * 170), currentY + (row * 20));
      });
      
      const fileName = `StockAI_Report_${symbol.replace('.NS', '')}_${new Date().toISOString().split('T')[0]}.pdf`;
      doc.save(fileName);
      toast.success('Report downloaded successfully');
    } catch (err: any) {
      console.error(err);
      toast.error(`Failed to generate PDF: ${err?.message || 'Unknown error'}`);
    }
  };

  // Helper safely extracting numeric values from scalar or nested object indicators
  const getSafeIndicatorVal = (val: any, path?: string, decimals: number = 2): string | null => {
    if (val == null) return null;
    let target = val;
    if (path && typeof val === 'object') {
      target = val[path];
    } else if (typeof val === 'object') {
      target = val.macd ?? val.value ?? val.upper ?? null;
    }
    const num = Number(target);
    return !isNaN(num) && isFinite(num) ? num.toFixed(decimals) : null;
  };

  const getIndicatorValueLabel = (key: string): string | null => {
    if (key === 'ema21') return getSafeIndicatorVal(indicators?.ema_21, undefined, 2)
    if (key === 'ema9') return getSafeIndicatorVal(indicators?.ema_9, undefined, 2)
    if (key === 'ema50') return getSafeIndicatorVal(indicators?.ema_50, undefined, 2)
    if (key === 'ema200') return getSafeIndicatorVal(indicators?.ema_200, undefined, 2)
    if (key === 'vwap') return getSafeIndicatorVal(indicators?.vwap, undefined, 2)
    if (key === 'supertrend') {
      return indicators?.supertrend
        ? (typeof indicators.supertrend === 'object'
            ? getSafeIndicatorVal(indicators.supertrend.value, undefined, 2)
            : getSafeIndicatorVal(indicators.supertrend, undefined, 2))
        : null
    }
    if (key === 'bb') {
      const up = getSafeIndicatorVal(indicators?.bb?.upper ?? indicators?.bb_upper, undefined, 1)
      const low = getSafeIndicatorVal(indicators?.bb?.lower ?? indicators?.bb_lower, undefined, 1)
      return up && low ? `${up} / ${low}` : up || low || null
    }
    if (key === 'rsi') return getSafeIndicatorVal(indicators?.rsi_14, undefined, 1)
    if (key === 'macd') return getSafeIndicatorVal(indicators?.macd, 'macd', 2)
    return null
  }

  const ALL_INDICATORS = CHART_INDICATOR_CATALOG.map(ind => ({
    ...ind,
    val: getIndicatorValueLabel(ind.key),
  }))

  const activeIndicators = ALL_INDICATORS.filter(ind => showIndicators && (indicatorToggles[ind.key] ?? false))

  const handleToggleIndicator = (key: string) => {
    setShowIndicators(true)
    setIndicatorToggles(prev => toggleChartIndicator(prev, showIndicators, key))
  }

  const applyPreset = (preset: IndicatorPresetKey) => {
    setShowIndicators(true)
    setIndicatorToggles(applyChartPreset(preset))
    const presetMessages: Record<IndicatorPresetKey, string> = {
      clean: 'All indicators turned off',
      ema21: 'Active: EMA 21 + Volume',
      trend: 'Active: EMA 21 + EMA 50 + Volume',
      bb: 'Active: Bollinger Bands + Volume',
      momentum: 'Active: RSI 14 + EMA 9 + Volume',
      all: 'Active: All chart indicators',
    }
    toast.info(presetMessages[preset])
  }

  return (
    <div>
      <div className="page-header">
        <h1 className="page-title">Chart Analysis</h1>
        <p className="page-subtitle">TradingView-style candlestick charts with Indicators</p>
      </div>

      {/* Search + Controls */}
      <div style={{ display: 'flex', gap: 12, marginBottom: 16, alignItems: 'center', flexWrap: 'wrap' }}>
        <div className="mobile-w-100" style={{ flex: '1 1 300px', display: 'flex', gap: 8, flexWrap: 'wrap' }}>
          <div style={{ flex: '1 1 200px', minWidth: 160 }}>
            <StockSearchBox placeholder="Search symbol or company..." width="100%" />
          </div>
          
          <div style={{ position: 'relative', flex: '1 1 160px', minWidth: 140 }}>
            <StockSearchBox 
              placeholder="Compare company..." 
              width="100%"
              autoNavigate={false}
              clearOnSelect={false}
              value={compareInput}
              onChange={setCompareInput}
              onSelect={(symbol) => {
                const cleaned = symbol.toUpperCase().trim().replace('.NS', '') + '.NS';
                setCompareSymbol(cleaned);
              }}
            />
            {compareSymbol && (
              <button type="button" onClick={() => { setCompareSymbol(null); setCompareInput(''); }} style={{ position: 'absolute', right: 10, top: 10, background: 'none', border: 'none', cursor: 'pointer', color: 'var(--color-text-muted)', zIndex: 10 }}>×</button>
            )}
          </div>
        </div>

        <div className="mobile-w-100" style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
          <select 
             value={selectedPattern || ""}
             onChange={(e) => {
               const val = e.target.value;
               if (val === 'clear') setSelectedPattern(null);
               else setSelectedPattern(val);
             }}
             className="input"
             style={{ padding: '6px 12px', fontSize: 13, height: '34px', cursor: 'pointer', borderRadius: '6px', maxWidth: 165, flex: '1 1 auto' }}
          >
             <option value="" disabled>Patterns ({visiblePatterns.length})</option>
             <option value="clear">Hide Patterns</option>
             <option disabled>──────────</option>
             {visiblePatterns.length === 0 && (
               <option value="" disabled>No active patterns detected</option>
             )}
             {Array.from(new Set(visiblePatterns.map(p => p.pattern))).map(patternName => (
               <option key={patternName as string} value={patternName as string}>
                 {patternName as string}
               </option>
             ))}
          </select>

          <div style={{ display: 'flex', gap: 4, alignItems: 'center', background: 'var(--color-bg-secondary)', padding: '4px', borderRadius: '8px', border: '1px solid var(--color-border)', maxWidth: '100%', position: 'relative' }}>
            {/* Keep Indicators dropdown outside the horizontal scroll container so overflow-x: auto never clips the menu */}
            <div ref={indicatorMenuRef} style={{ position: 'relative', display: 'flex', alignItems: 'center', flexShrink: 0 }}>
              <button
                type="button"
                aria-expanded={showIndicatorMenu}
                aria-haspopup="true"
                onClick={(e) => {
                  e.stopPropagation();
                  setShowIndicatorMenu(prev => !prev);
                }}
                className="btn btn-ghost no-shrink"
                style={{
                  fontSize: 13,
                  padding: '4px 8px',
                  height: '28px',
                  color: showIndicators && activeIndicators.length > 0 ? 'var(--color-accent-blue)' : 'var(--color-text-muted)',
                  fontWeight: showIndicators && activeIndicators.length > 0 ? 600 : 400,
                  display: 'flex',
                  alignItems: 'center',
                  gap: 5
                }}
                title="Add or remove technical indicators"
              >
                <Activity size={14} />
                <span>Indicators</span>
                <span style={{
                  fontSize: 10,
                  padding: '1px 6px',
                  borderRadius: 999,
                  background: showIndicators && activeIndicators.length > 0 ? 'rgba(59, 130, 246, 0.16)' : 'rgba(148, 163, 184, 0.18)',
                  color: showIndicators && activeIndicators.length > 0 ? 'var(--color-accent-blue)' : 'var(--color-text-muted)',
                  fontWeight: 700
                }}>
                  {showIndicators ? `${activeIndicators.length} ON` : 'OFF'}
                </span>
                <ChevronDown size={13} style={{ transform: showIndicatorMenu ? 'rotate(180deg)' : 'none', transition: 'transform 0.2s' }} />
              </button>

              {/* Indicator Selection Dropdown with Tactile ON/OFF Capsules */}
              {showIndicatorMenu && (
                <div
                  onClick={(e) => e.stopPropagation()}
                  style={{
                    position: 'absolute',
                    top: 'calc(100% + 6px)',
                    left: indicatorMenuLeft,
                    background: 'var(--color-bg-card)',
                    border: '1px solid var(--color-border)',
                    borderRadius: 10,
                    padding: 12,
                    zIndex: 950,
                    width: 'min(340px, calc(100vw - 24px))',
                    maxHeight: 'min(480px, 72vh)',
                    overflowY: 'auto',
                    boxShadow: '0 16px 40px rgba(0, 0, 0, 0.35)'
                  }}
                >
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8, marginBottom: 10, borderBottom: '1px solid var(--color-border)', paddingBottom: 8 }}>
                    <div>
                      <div style={{ fontSize: 12.5, fontWeight: 700, color: 'var(--color-text-primary)' }}>
                        Chart Indicators
                      </div>
                      <div style={{ fontSize: 11, color: 'var(--color-text-muted)' }}>
                        {activeIndicators.length > 0 ? `${activeIndicators.length} active on chart` : 'Clean price chart'}
                      </div>
                    </div>
                    <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
                      {activeIndicators.length > 0 && (
                        <button
                          type="button"
                          onClick={() => applyPreset('clean')}
                          style={{
                            background: 'rgba(239, 68, 68, 0.12)',
                            border: '1px solid rgba(239, 68, 68, 0.3)',
                            borderRadius: 999,
                            padding: '3px 9px',
                            fontSize: 10.5,
                            color: 'var(--color-bearish)',
                            cursor: 'pointer',
                            fontWeight: 600
                          }}
                        >
                          All Off
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={() => setShowIndicatorMenu(false)}
                        style={{
                          background: 'var(--color-bg-secondary)',
                          border: '1px solid var(--color-border)',
                          borderRadius: 999,
                          padding: '3px 9px',
                          fontSize: 10.5,
                          color: 'var(--color-text-secondary)',
                          cursor: 'pointer',
                          fontWeight: 600
                        }}
                      >
                        Done
                      </button>
                    </div>
                  </div>

                  {/* Active Capsules Strip */}
                  {activeIndicators.length > 0 && (
                    <div style={{ marginBottom: 10 }}>
                      <div style={{ fontSize: 10, fontWeight: 700, color: 'var(--color-text-muted)', textTransform: 'uppercase', letterSpacing: '0.04em', marginBottom: 5 }}>
                        Active
                      </div>
                      <div style={{ display: 'flex', gap: 5, flexWrap: 'wrap' }}>
                        {activeIndicators.map(ind => (
                          <button
                            key={ind.key}
                            type="button"
                            onClick={() => handleToggleIndicator(ind.key)}
                            style={{
                              display: 'inline-flex',
                              alignItems: 'center',
                              gap: 5,
                              padding: '3px 8px',
                              borderRadius: 999,
                              fontSize: 11,
                              fontWeight: 600,
                              background: 'rgba(16, 185, 129, 0.12)',
                              border: '1px solid rgba(16, 185, 129, 0.35)',
                              color: 'var(--color-text-primary)',
                              cursor: 'pointer'
                            }}
                            title={`Turn off ${ind.label}`}
                          >
                            <span style={{ width: 6, height: 6, borderRadius: '50%', background: ind.color }} />
                            <span>{ind.label}</span>
                            <span style={{ fontSize: 11, opacity: 0.7 }}>×</span>
                          </button>
                        ))}
                      </div>
                    </div>
                  )}

                  {/* Quick Preset Capsules */}
                  <div style={{ marginBottom: 10 }}>
                    <div style={{ fontSize: 10, fontWeight: 700, color: 'var(--color-text-muted)', textTransform: 'uppercase', letterSpacing: '0.04em', marginBottom: 5 }}>
                      Presets
                    </div>
                    <div style={{ display: 'flex', gap: 5, flexWrap: 'wrap' }}>
                      {[
                        { id: 'ema21' as IndicatorPresetKey, label: 'EMA 21', color: '#f59e0b' },
                        { id: 'trend' as IndicatorPresetKey, label: 'EMA 21 + 50', color: '#8b5cf6' },
                        { id: 'bb' as IndicatorPresetKey, label: 'Bollinger', color: '#06b6d4' },
                        { id: 'momentum' as IndicatorPresetKey, label: 'RSI 14', color: '#a855f7' },
                      ].map(p => (
                        <button
                          key={p.id}
                          type="button"
                          onClick={() => applyPreset(p.id)}
                          style={{
                            fontSize: 10.5,
                            padding: '3px 9px',
                            borderRadius: 999,
                            background: 'var(--color-bg-secondary)',
                            border: '1px solid var(--color-border)',
                            color: p.color,
                            fontWeight: 600,
                            cursor: 'pointer'
                          }}
                        >
                          {p.label}
                        </button>
                      ))}
                    </div>
                  </div>

                  {/* Search box */}
                  <div style={{ marginBottom: 10 }}>
                    <input
                      type="text"
                      placeholder="Search indicator..."
                      value={indicatorSearch}
                      onChange={(e) => setIndicatorSearch(e.target.value)}
                      className="input"
                      style={{
                        width: '100%',
                        padding: '6px 10px',
                        fontSize: 12,
                        borderRadius: 6
                      }}
                    />
                  </div>

                  {/* Indicator Toggle Capsules by Category */}
                  {(['overlay', 'oscillator'] as const).map(category => {
                    const filtered = ALL_INDICATORS.filter(ind =>
                      ind.category === category &&
                      (!indicatorSearch ||
                        ind.label.toLowerCase().includes(indicatorSearch.toLowerCase()) ||
                        ind.desc.toLowerCase().includes(indicatorSearch.toLowerCase()))
                    )
                    if (filtered.length === 0) return null
                    return (
                      <div key={category} style={{ marginBottom: category === 'overlay' ? 10 : 0 }}>
                        <div style={{ fontSize: 10, fontWeight: 700, color: 'var(--color-text-muted)', textTransform: 'uppercase', letterSpacing: '0.04em', marginBottom: 5 }}>
                          {category === 'overlay' ? 'Price Overlays' : 'Oscillators & Volume'}
                        </div>
                        <div style={{ display: 'flex', flexDirection: 'column', gap: 5 }}>
                          {filtered.map(ind => {
                            const isChecked = showIndicators && (indicatorToggles[ind.key] ?? false)
                            return (
                              <button
                                key={ind.key}
                                type="button"
                                role="switch"
                                aria-checked={isChecked}
                                onClick={() => handleToggleIndicator(ind.key)}
                                style={{
                                  width: '100%',
                                  textAlign: 'left',
                                  display: 'flex',
                                  alignItems: 'center',
                                  justifyContent: 'space-between',
                                  gap: 10,
                                  padding: '8px 10px',
                                  borderRadius: 8,
                                  background: isChecked ? 'rgba(59, 130, 246, 0.08)' : 'var(--color-bg-secondary)',
                                  border: isChecked ? '1px solid rgba(59, 130, 246, 0.35)' : '1px solid var(--color-border)',
                                  cursor: 'pointer',
                                  transition: 'background 0.15s, border-color 0.15s'
                                }}
                              >
                                <div style={{ minWidth: 0, flex: 1 }}>
                                  <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                                    <span style={{ width: 8, height: 8, borderRadius: '50%', background: ind.color, flexShrink: 0 }} />
                                    <span style={{ fontSize: 12.5, fontWeight: isChecked ? 700 : 500, color: 'var(--color-text-primary)' }}>
                                      {ind.label}
                                    </span>
                                    {ind.val && (
                                      <span className="mono" style={{ fontSize: 11, color: isChecked ? 'var(--color-accent-blue)' : 'var(--color-text-muted)', fontWeight: 600 }}>
                                        {ind.val}
                                      </span>
                                    )}
                                  </div>
                                  <div style={{ fontSize: 10.5, color: 'var(--color-text-muted)', marginTop: 1, whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>
                                    {ind.desc}
                                  </div>
                                </div>

                                {/* Tactile ON/OFF Toggle Capsule */}
                                <span
                                  aria-hidden="true"
                                  style={{
                                    display: 'inline-flex',
                                    alignItems: 'center',
                                    justifyContent: 'space-between',
                                    flexDirection: isChecked ? 'row' : 'row-reverse',
                                    minWidth: 54,
                                    height: 24,
                                    padding: '2px 5px',
                                    borderRadius: 999,
                                    background: isChecked ? '#10b981' : 'rgba(148, 163, 184, 0.25)',
                                    border: isChecked ? '1px solid #059669' : '1px solid var(--color-border)',
                                    color: isChecked ? '#ffffff' : 'var(--color-text-secondary)',
                                    fontSize: 10,
                                    fontWeight: 700,
                                    letterSpacing: 0.3,
                                    flexShrink: 0,
                                    transition: 'background 0.15s'
                                  }}
                                >
                                  <span style={{ paddingLeft: isChecked ? 3 : 0, paddingRight: isChecked ? 0 : 3 }}>
                                    {isChecked ? 'ON' : 'OFF'}
                                  </span>
                                  <span style={{
                                    width: 16,
                                    height: 16,
                                    borderRadius: '50%',
                                    background: '#ffffff',
                                    boxShadow: '0 1px 2px rgba(0, 0, 0, 0.25)'
                                  }} />
                                </span>
                              </button>
                            )
                          })}
                        </div>
                      </div>
                    )
                  })}
                </div>
              )}
            </div>

            <div className="mobile-scroll-tabs" style={{ display: 'flex', gap: 4, alignItems: 'center', paddingBottom: 0, flex: '1 1 auto', minWidth: 0 }}>
              <div style={{ width: 1, height: 16, background: 'var(--color-border)', margin: '0 2px', flexShrink: 0 }} />
            <button 
              onClick={() => setShowEvents(!showEvents)}
              className="btn btn-ghost no-shrink" 
              style={{ fontSize: 13, padding: '4px 10px', height: '28px', color: showEvents ? 'var(--color-accent-blue)' : 'var(--color-text-muted)', fontWeight: showEvents ? 600 : 400 }}
              title="Toggle Dividends & Earnings"
            >
              <Zap size={14} style={{ marginRight: 4 }} /> Events
            </button>
            <div style={{ width: 1, height: 16, background: 'var(--color-border)', margin: '0 4px', flexShrink: 0 }} />
            <button 
              onClick={() => setShowVolumeProfile(!showVolumeProfile)}
              className="btn btn-ghost no-shrink" 
              style={{ fontSize: 13, padding: '4px 10px', height: '28px', color: showVolumeProfile ? 'var(--color-accent-blue)' : 'var(--color-text-muted)', fontWeight: showVolumeProfile ? 600 : 400 }}
              title="Toggle Volume Profile (VPVR)"
            >
              <BarChart2 size={14} style={{ marginRight: 4 }} /> VP
            </button>
            <button
              onClick={() => setShowFnoLevels(!showFnoLevels)}
              className="btn btn-ghost no-shrink"
              style={{ fontSize: 13, padding: '4px 10px', height: '28px', color: showFnoLevels ? 'var(--color-accent-blue)' : 'var(--color-text-muted)', fontWeight: showFnoLevels ? 600 : 400 }}
              title="Toggle Options Max Pain & Gamma Flip Levels"
            >
              <Activity size={14} style={{ marginRight: 4 }} /> MaxPain/GEX
            </button>
            <button
              onClick={() => setShowAutoChartist(!showAutoChartist)}
              className="btn btn-ghost no-shrink"
              style={{ fontSize: 13, padding: '4px 10px', height: '28px', color: showAutoChartist ? 'var(--color-accent-blue)' : 'var(--color-text-muted)', fontWeight: showAutoChartist ? 600 : 400 }}
              title="Toggle Automated Pro Chartist Trendlines, Channels, Patterns & Fibonacci"
            >
              <TrendingUp size={14} style={{ marginRight: 4 }} /> Auto-Chartist
            </button>
            <div style={{ width: 1, height: 16, background: 'var(--color-border)', margin: '0 4px', flexShrink: 0 }} />
            <button 
              onClick={() => setShowDepthModal(true)}
              className="btn btn-ghost no-shrink" 
              style={{ fontSize: 13, padding: '4px 10px', height: '28px', color: showDepthModal ? 'var(--color-accent-blue)' : 'var(--color-text-muted)', fontWeight: showDepthModal ? 600 : 400 }}
              title="View 5-Level Market Depth"
            >
              <AlignJustify size={14} style={{ marginRight: 4 }} /> Depth
            </button>
            <div style={{ width: 1, height: 16, background: 'var(--color-border)', margin: '0 4px', flexShrink: 0 }} />
            <button 
              onClick={() => setIsDrawing(!isDrawing)}
              className="btn btn-ghost no-shrink" 
              style={{ fontSize: 13, padding: '4px 10px', height: '28px', color: isDrawing ? 'var(--color-accent-blue)' : 'var(--color-text-muted)', fontWeight: isDrawing ? 600 : 400 }}
              title="Draw Custom Trendline"
            >
              <Pencil size={14} style={{ marginRight: 4 }} /> {isDrawing ? 'Cancel' : 'Draw'}
            </button>
            <div style={{ width: 1, height: 16, background: 'var(--color-border)', margin: '0 4px', flexShrink: 0 }} />
            <button 
              onClick={() => setIsAnchoringVwap(!isAnchoringVwap)}
              className="btn btn-ghost no-shrink" 
              style={{ fontSize: 13, padding: '4px 10px', height: '28px', color: isAnchoringVwap ? 'var(--color-accent-blue)' : (anchorDate ? '#ff7300' : 'var(--color-text-muted)'), fontWeight: isAnchoringVwap || anchorDate ? 600 : 400 }}
              title="Anchor VWAP to a specific candle"
            >
              <TrendingUp size={14} style={{ marginRight: 4 }} /> {isAnchoringVwap ? 'Cancel' : (anchorDate ? 'AVWAP On' : 'Anchor VWAP')}
            </button>
            <button 
              onClick={() => (window as any).clearDrawings?.()}
              className="btn btn-ghost no-shrink" 
              style={{ fontSize: 13, padding: '4px 10px', height: '28px', color: 'var(--color-text-muted)' }}
              title="Clear all drawings"
            >
              Clear
            </button>
            <div style={{ width: 1, height: 16, background: 'var(--color-border)', margin: '0 4px', flexShrink: 0 }} />
            <button 
              onClick={() => {
                if (!replayMode) {
                  setReplayMode(true);
                  setReplayIndex(Math.floor(rawCandles.length * 0.7));
                } else {
                  setReplayMode(false);
                  setIsReplaying(false);
                }
              }}
              className="btn btn-ghost no-shrink" 
              style={{ fontSize: 13, padding: '4px 10px', height: '28px', color: replayMode ? '#f59e0b' : 'var(--color-text-muted)', fontWeight: replayMode ? 600 : 400 }}
              title="Bar Replay Simulator"
            >
              <Clock size={14} style={{ marginRight: 4 }} /> Replay
            </button>
            </div>
          </div>
          
          <button onClick={() => setIsHeikinAshi(!isHeikinAshi)} className={`btn ${isHeikinAshi ? 'btn-primary' : 'btn-secondary'} no-shrink`} style={{fontSize: 13, padding: '6px 12px'}}>
            <ListFilter size={14}/> Heikin Ashi
          </button>
          
          <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
            <select
              value={timeframe}
              onChange={(e) => setTimeframe(e.target.value)}
              className="input"
              style={{ padding: '6px 12px', fontSize: 13, height: '34px', cursor: 'pointer', borderRadius: '6px', width: 'auto' }}
            >
              {TIMEFRAMES.map(tf => (
                <option key={tf} value={tf}>
                  {TIMEFRAME_LABELS[tf]}
                </option>
              ))}
            </select>
            <button 
              onClick={generatePDFReport}
              className="btn btn-secondary no-shrink"
              style={{ fontSize: 13, padding: '6px 12px', height: '34px', display: 'flex', alignItems: 'center', gap: 6 }}
              title="Export Institutional Report (PDF)"
            >
              <Download size={14} /> Export PDF
            </button>
          </div>
        </div>
      </div>

      {/* Decoupled & Memoized Live Quote Header */}
      <LiveQuoteHeader
        symbol={symbol}
        initialQuote={quote}
        info={info}
        aiScore={aiScore}
        user={user}
        onNavigatePricing={() => navigate('/pricing')}
        registerTickListener={registerTickListener}
      />


      {/* Main Chart + Sub-charts */}
      <div style={{ position: 'relative' }}>
        {replayMode && (
          <ChartReplayControls 
            isReplaying={isReplaying}
            onToggleReplay={() => setIsReplaying(!isReplaying)}
            onStep={() => setReplayIndex(i => Math.min(i + 1, rawCandles.length - 1))}
            speed={replaySpeed}
            onSpeedChange={setReplaySpeed}
            onClose={() => { setReplayMode(false); setIsReplaying(false); }}
          />
        )}

        <div className="card" style={{ padding: '0', overflow: 'hidden' }}>
          {showAutoChartist && chartistData?.available && (
            <div
              style={{
                display: 'flex',
                flexWrap: 'wrap',
                alignItems: 'center',
                gap: 8,
                padding: '6px 12px',
                borderBottom: '1px solid var(--color-border)',
                background: 'var(--color-bg-secondary)',
                fontSize: 12,
              }}
            >
              <span style={{ fontWeight: 600, color: 'var(--color-text-primary)' }}>Pro Chartist:</span>
              {chartistData.channel && (
                <span className="badge" style={{ background: 'rgba(56, 189, 248, 0.14)', color: '#38bdf8', border: '1px solid rgba(56, 189, 248, 0.35)' }}>
                  {chartistData.channel.direction} CHANNEL ({chartistData.channel.channel_position_pct}%)
                </span>
              )}
              {Array.isArray(chartistData.chart_patterns) && chartistData.chart_patterns[0] && (
                <span
                  className="badge"
                  style={{
                    background: chartistData.chart_patterns[0].direction === 'BULLISH' ? 'rgba(16, 185, 129, 0.14)' : 'rgba(239, 68, 68, 0.14)',
                    color: chartistData.chart_patterns[0].direction === 'BULLISH' ? '#10b981' : '#ef4444',
                  }}
                >
                  {chartistData.chart_patterns[0].label}
                  {chartistData.chart_patterns[0].target ? ` -> ₹${Number(chartistData.chart_patterns[0].target).toFixed(1)}` : ''}
                </span>
              )}
              {chartistData.fibonacci?.in_golden_pocket && (
                <span className="badge" style={{ background: 'rgba(245, 158, 11, 0.15)', color: '#f59e0b' }}>
                  Fib Golden Pocket (0.5-0.618)
                </span>
              )}
              {Array.isArray(chartistData.divergences) && chartistData.divergences[0] && (
                <span
                  className="badge"
                  style={{
                    background: chartistData.divergences[0].direction === 'BULLISH' ? 'rgba(34, 211, 238, 0.14)' : 'rgba(251, 146, 60, 0.15)',
                    color: chartistData.divergences[0].direction === 'BULLISH' ? '#22d3ee' : '#fb923c',
                  }}
                >
                  {chartistData.divergences[0].direction} {chartistData.divergences[0].indicator} DIV
                </span>
              )}
              {chartistData.pro_indicators?.squeeze?.squeeze_on && (
                <span className="badge" style={{ background: 'rgba(168, 85, 247, 0.15)', color: '#c084fc' }}>
                  TTM SQUEEZE ON
                </span>
              )}
              <span className="badge" style={{ background: 'rgba(148, 163, 184, 0.14)', color: 'var(--color-text-secondary)' }}>
                Swing: {chartistData.swing_bias}
              </span>
              <span className="badge" style={{ background: 'rgba(148, 163, 184, 0.14)', color: 'var(--color-text-secondary)' }}>
                Options: {chartistData.options_bias}
              </span>
              {chartistData.buy_zone && (
                <span className="badge" style={{ background: 'rgba(16, 185, 129, 0.15)', color: '#10b981', border: '1px solid rgba(16, 185, 129, 0.35)' }}>
                  Buy Zone: ₹{Number(chartistData.buy_zone.low).toFixed(1)}–₹{Number(chartistData.buy_zone.high).toFixed(1)} ({chartistData.buy_zone.in_zone_now ? 'ACTIVE' : 'WAIT'})
                </span>
              )}
              {chartistData.sell_zone && (
                <span className="badge" style={{ background: 'rgba(239, 68, 68, 0.15)', color: '#ef4444', border: '1px solid rgba(239, 68, 68, 0.35)' }}>
                  Sell Zone: ₹{Number(chartistData.sell_zone.low).toFixed(1)}–₹{Number(chartistData.sell_zone.high).toFixed(1)} ({chartistData.sell_zone.in_zone_now ? 'ACTIVE' : 'TARGET'})
                </span>
              )}
            </div>
          )}
          <div style={{ display: 'flex' }}>
            <div ref={chartContainerRef} style={{ flex: 1, position: 'relative', minHeight: 450 }}>
              <div 
                ref={legendRef} 
                style={{ 
                  position: 'absolute', 
                  top: 12, 
                  left: 12, 
                  zIndex: 10, 
                  display: 'none',
                  pointerEvents: 'none',
                }} 
              />
            </div>
            {showVolumeProfile && volumeProfile && Array.isArray(volumeProfile.bins) && volumeProfile.bins.length > 0 && (
              <div style={{ width: 160, background: 'var(--color-bg-secondary)', borderLeft: '1px solid var(--color-border)', display: 'flex', flexDirection: 'column-reverse', padding: '10px 0', zIndex: 10 }}>
                <div style={{ padding: '4px 8px', fontSize: 11, color: '#fbbf24', textAlign: 'center', borderTop: '1px solid var(--color-border)', marginTop: 4 }}>
                  VAH: {typeof volumeProfile.vah === 'number' ? volumeProfile.vah.toFixed(1) : (volumeProfile.vah ?? 'N/A')}<br/>
                  VAL: {typeof volumeProfile.val === 'number' ? volumeProfile.val.toFixed(1) : (volumeProfile.val ?? 'N/A')}
                  {Array.isArray(volumeProfile.hvn_levels) && volumeProfile.hvn_levels.length > 0 && (
                    <div>HVN: {volumeProfile.hvn_levels.slice(0, 2).map((v: number) => Number(v).toFixed(0)).join(', ')}</div>
                  )}
                  {Array.isArray(volumeProfile.lvn_levels) && volumeProfile.lvn_levels.length > 0 && (
                    <div>LVN: {volumeProfile.lvn_levels.slice(0, 2).map((v: number) => Number(v).toFixed(0)).join(', ')}</div>
                  )}
                </div>
                <div style={{ flex: 1, display: 'flex', flexDirection: 'column-reverse', width: '100%' }}>
                  {volumeProfile.bins.map((bin: any, idx: number) => {
                    const maxVol = Math.max(...volumeProfile.bins.map((b: any) => Number(b.total_volume) || 0), 1);
                    const totalVol = Number(bin.total_volume) || 0;
                    const buyVol = Number(bin.buy_volume) || 0;
                    const widthPct = maxVol > 0 ? (totalVol / maxVol) * 100 : 0;
                    const buyPct = totalVol > 0 ? (buyVol / totalVol) * 100 : 50;
                    const rawPrice = bin.price_level ?? bin.price_mid ?? bin.price_low ?? 0;
                    const priceLevel = Number(rawPrice) || 0;
                    const pocPrice = volumeProfile.poc_price ?? volumeProfile.poc;
                    const isPOC = pocPrice != null && Math.abs(priceLevel - Number(pocPrice)) < 0.01;
                    return (
                      <div key={idx} title={`Price: ₹${priceLevel.toFixed(2)} | Vol: ${totalVol.toLocaleString()}`} style={{ flex: 1, display: 'flex', position: 'relative', minHeight: 2, borderBottom: isPOC ? '1px solid rgba(251, 191, 36, 0.4)' : 'none', borderTop: isPOC ? '1px solid rgba(251, 191, 36, 0.4)' : 'none', opacity: isPOC ? 1 : 0.7 }}>
                        <div style={{ width: `${widthPct}%`, display: 'flex', height: '100%' }}>
                          <div style={{ width: `${buyPct}%`, background: '#10b981' }} />
                          <div style={{ width: `${100 - buyPct}%`, background: '#ef4444' }} />
                        </div>
                        {isPOC && <div style={{ position: 'absolute', left: 4, top: '50%', transform: 'translateY(-50%)', color: '#fbbf24', fontSize: 9, fontWeight: 'bold' }}>POC</div>}
                      </div>
                    );
                  })}
                </div>
                <div style={{ padding: '0 8px', fontSize: 11, color: 'var(--color-text-muted)', marginBottom: 4, textAlign: 'center' }}>Volume Profile</div>
              </div>
            )}
          </div>
          <div ref={rsiContainerRef} style={{ width: '100%', borderTop: '1px solid var(--color-border)', display: (showIndicators && (indicatorToggles.rsi ?? false)) ? 'block' : 'none' }} />
          <div ref={macdContainerRef} style={{ width: '100%', display: (showIndicators && (indicatorToggles.macd ?? false)) ? 'block' : 'none' }} />
        </div>
      </div>

      {/* Zerodha Kite 5-Level Market Depth (Level 2 Order Book) */}
      <div className="card" style={{ padding: 16, marginTop: 16, marginBottom: 16 }}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 12, borderBottom: '1px solid var(--color-border-light, #1e222d)', paddingBottom: 10 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            <AlignJustify size={16} style={{ color: '#387ed1' }} />
            <h3 style={{ margin: 0, fontSize: 14, fontWeight: 700, textTransform: 'uppercase', letterSpacing: 0.5 }}>
              Market Depth (Order Book) — {symbol.replace('.NS', '').replace('.BO', '')}
            </h3>
            <span className="badge badge-secondary" style={{ fontSize: 10 }}>5 Bids & 5 Offers</span>
          </div>
          <div style={{ fontSize: 11, color: 'var(--color-text-muted)' }}>
            Real-time Liquidity & Queue Matching
          </div>
        </div>
        <MarketDepthWidget 
          symbol={symbol} 
          inline={true}
          onDepthTick={(depth) => {
            if (!depth?.is_realtime || !(depth.ltp > 0)) return
            const cleanSym = symbol.replace(/\.NS$/, '').replace(/\.BO$/, '').toUpperCase()
            const depthSym = String(depth.symbol || '').replace(/\.NS$/, '').replace(/\.BO$/, '').toUpperCase()
            if (depthSym && depthSym !== cleanSym) return
            const livePrice = Number(depth.ltp)
            const prevPrice = Number(quoteRef.current?.price || 0)
            if (prevPrice === livePrice) return
            if (Date.now() - lastFreshWsTickTimeRef.current < 1500) return
            const prevClose = Number(quoteRef.current?.previous_close || depth.previous_close || 0)
            const derivedChange = prevClose > 0 ? Number((livePrice - prevClose).toFixed(2)) : quoteRef.current?.change
            const derivedPct = prevClose > 0 ? Number((((livePrice - prevClose) / prevClose) * 100).toFixed(2)) : quoteRef.current?.change_pct
            const depthTick = {
              symbol,
              price: livePrice,
              change: derivedChange,
              change_pct: derivedPct,
              volume: depth.volume > 0 ? depth.volume : quoteRef.current?.volume,
              timestamp: depth.timestamp,
              source: depth.data_source || 'Fyers Level 2 Market Depth',
              data_status: 'realtime',
            }
            quoteRef.current = { ...(quoteRef.current || {}), ...depthTick }
            tickListenersRef.current.forEach(listener => listener(depthTick))
            if (candleSeriesRef.current && lastCandleRef.current) {
              const cur = lastCandleRef.current
              const updatedCandle: CandlestickData = {
                time: cur.time,
                open: cur.open,
                high: Math.max(Number(cur.high), livePrice),
                low: Math.min(Number(cur.low), livePrice),
                close: livePrice,
              }
              lastCandleRef.current = updatedCandle
              try { candleSeriesRef.current.update(updatedCandle) } catch (_) {}
            }
          }}
          onTrade={(direction, price) => {
            navigate('/paper-trading', { state: { symbol, direction, price } })
          }}
        />
      </div>

      {/* UX Redesign: Pattern Scanner & Live Setup */}
      <div className="grid-2" style={{ gap: 16, marginBottom: 16 }}>
        {/* Pattern Scanner (Visible Area) */}
        <div className="card">
          <div className="card-header">
            <span className="card-title"><ListFilter size={15} style={{ marginRight: 6 }} />Pattern Scanner (Visible Area)</span>
            <span className="badge badge-secondary">{visiblePatterns.length} found</span>
          </div>
          {visiblePatterns.length === 0 ? (
            <div style={{ color: 'var(--color-text-muted)', fontSize: 13, textAlign: 'center', padding: '20px 0' }}>
              No patterns detected in the current visible area. Zoom out or pan to scan more data.
            </div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8, maxHeight: '200px', overflowY: 'auto' }}>
              {visiblePatterns.map((p, idx) => {
                const isBull = p.pattern.includes('Bullish') || p.pattern.includes('Hammer');
                return (
                  <div key={idx} style={{ display: 'flex', justifyContent: 'space-between', padding: '8px 12px', background: 'var(--color-bg-secondary)', borderRadius: 6 }}>
                    <span style={{ fontSize: 13, fontWeight: 500, color: isBull ? 'var(--color-bullish)' : 'var(--color-bearish)' }}>
                      {p.pattern}
                    </span>
                    <span className="mono" style={{ fontSize: 12, color: 'var(--color-text-muted)' }}>
                      {new Date(p.timestamp).toLocaleDateString()} {timeframe !== '1d' && timeframe !== '1w' ? new Date(p.timestamp).toLocaleTimeString([], {hour: '2-digit', minute:'2-digit'}) : ''}
                    </span>
                  </div>
                )
              })}
            </div>
          )}
        </div>

        {/* Actionable Live Setup */}
        <div className="card" style={{ border: '1px solid var(--color-border)', borderTop: '3px solid var(--color-accent-blue)', position: 'relative', overflow: 'hidden' }}>
          <div className="card-header">
            <span className="card-title">Actionable Setup</span>
            {liveSetup && <span className={`badge ${liveSetup.action === 'BUY' ? 'badge-buy' : liveSetup.action === 'SELL' ? 'badge-sell' : 'badge-watch'}`}>{liveSetup.action}</span>}
          </div>
          
          {!liveSetup ? (
            <div style={{ color: 'var(--color-text-muted)', fontSize: 13, textAlign: 'center', padding: '20px 0' }}>
              Scanning latest price action... No high-probability actionable setups detected right now.
            </div>
          ) : (
            <div>
              <div style={{ marginBottom: 12, fontSize: 13, color: 'var(--color-text-secondary)' }}>
                Triggered by <strong>{liveSetup.pattern}</strong> pattern combined with indicator confluence.
              </div>
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, minmax(0, 1fr))', gap: 8, marginBottom: 16 }}>
                <div style={{ background: 'var(--color-bg-secondary)', padding: '10px', borderRadius: 8 }}>
                  <div style={{ fontSize: 11, color: 'var(--color-text-muted)' }}>Entry</div>
                  <div className="mono" style={{ fontWeight: 600, color: 'var(--color-text-primary)' }}>{formatINR(liveSetup.entry)}</div>
                </div>
                <div style={{ background: 'rgba(239, 68, 68, 0.1)', padding: '10px', borderRadius: 8, border: '1px solid rgba(239, 68, 68, 0.2)' }}>
                  <div style={{ fontSize: 11, color: 'var(--color-bearish)' }}>Stop Loss</div>
                  <div className="mono" style={{ fontWeight: 600, color: 'var(--color-bearish)' }}>{formatINR(liveSetup.sl)}</div>
                </div>
                <div style={{ background: 'rgba(16, 185, 129, 0.1)', padding: '10px', borderRadius: 8, border: '1px solid rgba(16, 185, 129, 0.2)' }}>
                  <div style={{ fontSize: 11, color: 'var(--color-bullish)' }}>Target</div>
                  <div className="mono" style={{ fontWeight: 600, color: 'var(--color-bullish)' }}>{formatINR(liveSetup.target)}</div>
                </div>
              </div>
              <button
                className={`btn ${liveSetup.action === 'BUY' ? 'btn-success' : liveSetup.action === 'SELL' ? 'btn-danger' : 'btn-primary'}`}
                style={{ width: '100%', padding: '10px', fontWeight: 600, letterSpacing: '0.5px', justifyContent: 'center' }}
                onClick={async () => {
                  try {
                    const { paperTradingApi } = await import('../services/api')
                    const entryPx = Number(liveSetup.entry || quote?.price || 0)
                    const tgtPx = Number(liveSetup.target || 0)
                    const t1Calc = entryPx > 0 && tgtPx > 0 ? Number((entryPx + 0.55 * (tgtPx - entryPx)).toFixed(2)) : undefined
                    const t3Calc = entryPx > 0 && tgtPx > 0 ? Number((tgtPx + 0.45 * Math.abs(tgtPx - entryPx)).toFixed(2)) : undefined
                    await paperTradingApi.place({
                      symbol: symbol.endsWith('.NS') ? symbol : `${symbol}.NS`,
                      direction: liveSetup.action === 'SELL' ? 'SELL' : 'BUY',
                      quantity: 1,
                      order_type: 'MARKET',
                      stop_loss: liveSetup.sl,
                      target_price: liveSetup.target,
                      target_1: t1Calc,
                      target_2: tgtPx || undefined,
                      target_3: t3Calc,
                      trailing_enabled: true,
                    })
                    toast.success(`Paper ${liveSetup.action} order placed!`, `${symbol} @ ${formatINR(liveSetup.entry)} | SL: ${formatINR(liveSetup.sl)} | Target: ${formatINR(liveSetup.target)}`)
                    
                    // Auto-record into 11-Day Swing Audit Excel with User Bought = YES
                    if (liveSetup.action === 'BUY') {
                      try {
                        await swingAuditApi.track({
                          symbol: symbol,
                          buy_price: Number(liveSetup.entry || quote?.price || 0),
                          target_price: Number(liveSetup.target || 0),
                          stop_loss: Number(liveSetup.sl || 0),
                          reward_to_risk: 2.0,
                          total_score: 75.0,
                          user_bought: true,
                          user_buy_price: Number(liveSetup.entry || quote?.price || 0),
                          company_name: info?.shortName || info?.longName || symbol,
                          notes: 'Executed via 1-Click Paper BUY on Chart',
                        })
                        setUserBoughtThis(true)
                        setAuditTracked(true)
                      } catch (auditErr) {
                        console.warn('Auto-audit tracking error:', auditErr)
                      }
                    }
                  } catch (err: any) {
                    toast.error('Trade failed', err?.response?.data?.detail || 'Could not place paper trade. Check positions page.')
                  }
                }}
              >
                <ShoppingCart size={15} /> 1-Click Paper {liveSetup.action}
              </button>
              <div style={{ fontSize: 10, color: 'var(--color-text-muted)', textAlign: 'center', marginTop: 6 }}>
                Paper trade only · Not financial advice · <kbd style={{ background: 'var(--color-border)', padding: '1px 4px', borderRadius: 3, fontSize: 10 }}>I</kbd> Indicators · <kbd style={{ background: 'var(--color-border)', padding: '1px 4px', borderRadius: 3, fontSize: 10 }}>E</kbd> Events · <kbd style={{ background: 'var(--color-border)', padding: '1px 4px', borderRadius: 3, fontSize: 10 }}>Esc</kbd> Clear
              </div>
            </div>
          )}
        </div>
      </div>

      {risk && risk.level !== 'UNKNOWN' && (
        <div className="card" style={{ marginBottom: 16 }}>
          <div className="card-header">
            <span className="card-title"><Activity size={15} style={{ marginRight: 6 }} />Risk &amp; Return — selected range</span>
            <span className={`badge ${risk.level === 'HIGH' ? 'badge-sell' : risk.level === 'MEDIUM' ? 'badge-hold' : 'badge-buy'}`}>{risk.level} risk</span>
          </div>
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(155px, 1fr))', gap: 12 }}>
            {[
              ['Period return', `${risk.period_return_pct >= 0 ? '+' : ''}${risk.period_return_pct}%`],
              ['Annualized volatility', `${risk.annualized_volatility_pct}%`],
              ['Downside volatility', `${risk.downside_volatility_pct}%`],
              ['Maximum drawdown', `${risk.max_drawdown_pct}%`],
              ['Data points', risk.observations],
            ].map(([label, value]) => <div key={String(label)} style={{ background: 'var(--color-bg-secondary)', padding: '10px 12px', borderRadius: 8 }}><div style={{ fontSize: 11, color: 'var(--color-text-muted)' }}>{label}</div><div className="mono" style={{ fontWeight: 600, marginTop: 2 }}>{value}</div></div>)}
          </div>
          <p style={{ color: 'var(--color-text-muted)', fontSize: 11, marginTop: 12 }}>{risk.methodology}</p>
        </div>
      )}

      <div className="grid-2" style={{ gap: 16 }}>
        {/* Signal Panel */}
        {signal && (
          <div className="card">
            <div className="card-header">
              <span className="card-title"><Activity size={15} style={{ marginRight: 6 }} />Rule-Based Signal</span>
              <span className={`badge ${signalClass}`}>{signal.type}</span>
            </div>
            <div style={{ marginBottom: 8, fontSize: 12, color: 'var(--color-text-muted)' }}>
              Strength: <strong style={{ color: 'var(--color-text-primary)' }}>{signal.strength}</strong>
              &nbsp;· Score: <strong style={{ color: signal.score > 0 ? 'var(--color-bullish)' : signal.score < 0 ? 'var(--color-bearish)' : 'var(--color-neutral)' }}>{signal.score > 0 ? '+' : ''}{signal.score}</strong>
            </div>
            {signal.holding_period && (
              <div style={{ marginBottom: 8, padding: '8px 10px', background: 'var(--color-bg-secondary)', borderRadius: 6, fontSize: 12 }}>
                <span style={{ color: 'var(--color-text-muted)' }}>Suggested review horizon: </span>
                <strong>{signal.holding_period.label}</strong>
                <span style={{ color: 'var(--color-text-muted)' }}> · {signal.holding_period.basis}</span>
              </div>
            )}
            <div style={{ fontSize: 13, color: 'var(--color-text-secondary)', lineHeight: 1.6, background: 'var(--color-bg-secondary)', padding: 12, borderRadius: 8 }}>
              {signal.reason}
            </div>
          </div>
        )}

        {/* Indicators Grid */}
        {indicators && (
          <div className="card" style={{ gridColumn: '1 / -1' }}>
            <div className="card-header">
              <span className="card-title"><BarChart2 size={15} style={{ marginRight: 6 }} />Technical Indicators</span>
            </div>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(150px, 1fr))', gap: 12 }}>
              {[
                { label: 'RSI (14)', value: indicators.rsi_14?.toFixed(2), color: indicators.rsi_14 < 30 ? 'var(--color-bullish)' : indicators.rsi_14 > 70 ? 'var(--color-bearish)' : 'var(--color-text-primary)' },
                { label: 'EMA 9', value: indicators.ema_9?.toFixed(2) },
                { label: 'EMA 21', value: indicators.ema_21?.toFixed(2) },
                { label: 'EMA 50', value: indicators.ema_50?.toFixed(2) },
                { label: 'EMA 200', value: indicators.ema_200?.toFixed(2) },
                { label: 'ADX (14)', value: indicators.adx_14?.toFixed(2), color: indicators.adx_14 > 25 ? 'var(--color-accent-blue)' : 'var(--color-text-secondary)' },
                { label: 'ATR (14)', value: indicators.atr_14?.toFixed(2) },
                { label: 'Stoch K', value: indicators.stoch_k?.toFixed(1) },
                { label: 'MACD', value: indicators.macd?.macd?.toFixed(4) },
                { label: 'MACD Signal', value: indicators.macd?.signal?.toFixed(4) },
                { label: 'BB Upper', value: indicators.bb?.upper?.toFixed(2) },
                { label: 'BB Lower', value: indicators.bb?.lower?.toFixed(2) },
              ].filter(i => i.value !== null && i.value !== undefined).map((ind, i) => (
                <div key={i} style={{ background: 'var(--color-bg-secondary)', padding: '10px 12px', borderRadius: 8 }}>
                  <div style={{ fontSize: 11, color: 'var(--color-text-muted)', marginBottom: 2 }}>{ind.label}</div>
                  <div style={{ fontFamily: 'var(--font-mono)', fontSize: 15, fontWeight: 600, color: ind.color || 'var(--color-text-primary)' }}>
                    {ind.value}
                  </div>
                </div>
              ))}
            </div>
          </div>
        )}

        {/* Fundamental Analysis Grid */}
        {info && (
          <div className="card" style={{ gridColumn: '1 / -1' }}>
            <div className="card-header" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 8 }}>
              <span className="card-title"><BarChart2 size={15} style={{ marginRight: 6 }} />Fundamentals &amp; Valuation</span>
              <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                {info.sector && info.sector !== 'N/A' && <span className="badge badge-hold" style={{ fontSize: 11 }}>{info.sector}</span>}
                {info.industry && info.industry !== 'N/A' && <span className="badge badge-hold" style={{ fontSize: 11 }}>{info.industry}</span>}
              </div>
            </div>
            
            {(() => {
              const fundamentalItems = [
                { label: 'Market Cap', value: info.market_cap ? (info.market_cap >= 1e7 ? `₹${(info.market_cap / 1e7).toLocaleString('en-IN', { maximumFractionDigits: 0 })} Cr` : `₹${(info.market_cap / 1e9).toFixed(1)}B`) : null },
                { label: 'PE Ratio', value: info.pe_ratio?.toFixed(2) },
                { label: 'Forward PE', value: info.forward_pe?.toFixed(2) },
                { label: 'PB Ratio', value: info.price_to_book?.toFixed(2) },
                { label: 'Book Value', value: info.book_value ? `₹${info.book_value.toFixed(2)}` : null },
                { label: 'ROE', value: info.roe ? (info.roe * 100).toFixed(2) + '%' : null, color: info.roe > 0.15 ? 'var(--color-bullish)' : '' },
                { label: 'ROA', value: info.roa ? (info.roa * 100).toFixed(2) + '%' : null },
                { label: 'Debt / Equity', value: (info.debt_to_equity !== null && info.debt_to_equity !== undefined) ? info.debt_to_equity.toFixed(2) : null, color: info.debt_to_equity > 1 ? 'var(--color-bearish)' : 'var(--color-bullish)' },
                { label: 'Div Yield', value: info.dividend_yield ? (info.dividend_yield * 100).toFixed(2) + '%' : null },
                { label: 'Current Ratio', value: info.current_ratio?.toFixed(2) },
                { label: 'Revenue · TTM', value: info.total_revenue ? (info.total_revenue >= 1e7 ? `₹${(info.total_revenue / 1e7).toLocaleString('en-IN', { maximumFractionDigits: 0 })} Cr` : `₹${(info.total_revenue / 1e9).toFixed(1)}B`) : null },
                { label: 'Rev Growth', value: info.revenue_growth ? (info.revenue_growth > 0 ? '+' : '') + (info.revenue_growth * 100).toFixed(2) + '%' : null, color: info.revenue_growth > 0 ? 'var(--color-bullish)' : 'var(--color-bearish)' },
                { label: 'EBITDA', value: info.ebitda ? (info.ebitda >= 1e7 ? `₹${(info.ebitda / 1e7).toLocaleString('en-IN', { maximumFractionDigits: 0 })} Cr` : `₹${(info.ebitda / 1e9).toFixed(1)}B`) : null },
              ].filter(i => i.value !== null && i.value !== undefined);

              if (fundamentalItems.length === 0) {
                const isIndex = info.is_index || symbol.startsWith('^') || symbol.includes('INDEX');
                return (
                  <div style={{ padding: '14px', background: 'var(--color-bg-secondary)', borderRadius: 8, fontSize: 13, color: 'var(--color-text-muted)' }}>
                    {isIndex 
                      ? 'Benchmark index basket: balance sheet ratios apply only to individual listed companies.'
                      : 'Company fundamentals and valuation ratios are currently refreshing from exchange filings.'
                    }
                  </div>
                );
              }

              return (
                <>
                  <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(150px, 1fr))', gap: 12 }}>
                    {fundamentalItems.map((ind, i) => (
                      <div key={i} style={{ background: 'var(--color-bg-secondary)', padding: '10px 12px', borderRadius: 8 }}>
                        <div style={{ fontSize: 11, color: 'var(--color-text-muted)', marginBottom: 2 }}>{ind.label}</div>
                        <div style={{ fontFamily: 'var(--font-mono)', fontSize: 15, fontWeight: 600, color: ind.color || 'var(--color-text-primary)' }}>
                          {ind.value}
                        </div>
                      </div>
                    ))}
                  </div>
                  {info.description && info.description !== 'Detailed company information is being updated.' && (
                    <div style={{ marginTop: 14, paddingTop: 12, borderTop: '1px solid var(--color-border)', fontSize: 12, color: 'var(--color-text-muted)', lineHeight: 1.5 }}>
                      <strong style={{ color: 'var(--color-text-secondary)', marginRight: 6 }}>Company Profile:</strong>
                      {info.description}
                    </div>
                  )}
                </>
              );
            })()}
          </div>
        )}

        {/* SHAP Explanations Grid */}
        <div id="ai-shap-card" className="card" style={{ gridColumn: '1 / -1', position: 'relative', overflow: 'hidden' }}>
          <div className="card-header">
            <span className="card-title"><Activity size={15} style={{ marginRight: 6 }} />Model Feature Impact</span>
            {aiScore?.model && <span className="badge badge-hold" style={{ fontSize: 11 }}>Model: {aiScore.model}</span>}
          </div>
          
          {user?.subscription_tier !== 'PRO' ? (
            <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', padding: '40px 0', background: 'rgba(15, 22, 41, 0.8)' }}>
              <Lock size={32} style={{ color: 'var(--text-secondary)', marginBottom: 12 }} />
              <h3 style={{ marginBottom: 8 }}>PRO Feature</h3>
              <p style={{ color: 'var(--text-secondary)', marginBottom: 16, fontSize: 13 }}>Upgrade to unlock AI predictions and SHAP explanations.</p>
              <button onClick={() => navigate('/pricing')} className="btn btn-primary">Upgrade Now</button>
            </div>
          ) : (
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(200px, 1fr))', gap: 12 }}>
              {aiScore?.explanation?.map((exp: any, i: number) => (
                <div key={i} style={{ padding: '12px', border: '1px solid var(--color-border)', borderRadius: 8, background: exp.direction === 'bullish' ? 'rgba(16, 185, 129, 0.05)' : exp.direction === 'bearish' ? 'rgba(239, 68, 68, 0.05)' : 'transparent' }}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 6 }}>
                    <span style={{ fontSize: 13, fontWeight: 600 }}>{exp.feature}</span>
                    <span style={{ fontSize: 13, fontFamily: 'var(--font-mono)' }}>{exp.value}</span>
                  </div>
                  <div style={{ fontSize: 11, color: 'var(--color-text-muted)' }}>
                    Impact: <strong style={{ color: exp.direction === 'bullish' ? 'var(--color-bullish)' : exp.direction === 'bearish' ? 'var(--color-bearish)' : 'var(--color-text-primary)' }}>
                      {exp.direction.toUpperCase()} ({exp.contribution})
                    </strong>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>

        {/* NLP News Sentiment Grid */}
        <div className="card" style={{ gridColumn: '1 / -1', position: 'relative', overflow: 'hidden' }}>
          <div className="card-header" style={{ display: 'flex', justifyContent: 'space-between', flexWrap: 'wrap', gap: 8 }}>
            <span className="card-title"><Activity size={15} style={{ marginRight: 6 }} />News Sentiment</span>
            {sentiment && sentiment.sentiment && (
              <span className={`badge ${sentiment.sentiment.overall_sentiment === 'BULLISH' ? 'badge-buy' : sentiment.sentiment.overall_sentiment === 'BEARISH' ? 'badge-sell' : 'badge-hold'}`}>
                {sentiment.sentiment.overall_sentiment} · {sentiment.sentiment.compound_score}
              </span>
            )}
          </div>

          {user?.subscription_tier !== 'PRO' ? (
            <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', padding: '40px 0', background: 'rgba(15, 22, 41, 0.8)' }}>
              <Lock size={32} style={{ color: 'var(--text-secondary)', marginBottom: 12 }} />
              <h3 style={{ marginBottom: 8 }}>PRO Feature</h3>
              <p style={{ color: 'var(--text-secondary)', marginBottom: 16, fontSize: 13 }}>Upgrade to unlock real-time financial NLP sentiment analysis.</p>
              <button onClick={() => navigate('/pricing')} className="btn btn-primary">Upgrade Now</button>
            </div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
              {sentiment?.sentiment?.scored_articles?.map((article: any, i: number) => (
                <div key={i} style={{ padding: '12px', border: '1px solid var(--color-border)', borderRadius: 8 }}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 4 }}>
                    <a href={article.link} target="_blank" rel="noreferrer" style={{ fontSize: 13, fontWeight: 600, color: 'var(--color-text-primary)', textDecoration: 'none' }}>
                      {article.title}
                    </a>
                    <span className={`badge ${article.sentiment_label === 'POSITIVE' ? 'badge-buy' : article.sentiment_label === 'NEGATIVE' ? 'badge-sell' : 'badge-hold'}`} style={{ fontSize: 11, padding: '2px 8px', height: 'fit-content' }}>
                      {article.sentiment_label}
                    </span>
                  </div>
                  <div style={{ fontSize: 11, color: 'var(--color-text-muted)' }}>
                    {article.source} · {new Date(article.published).toLocaleString('en-IN')}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
        
        {/* Swing Trade Analysis */}
        {swingTrade && !swingTrade.error && (
          <div className="card" style={{ gridColumn: '1 / -1', position: 'relative', overflow: 'hidden' }}>
            <div className="card-header" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', borderBottom: '1px solid var(--color-border)', paddingBottom: 12, marginBottom: 16 }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
                <span className="card-title" style={{ fontSize: 16, fontWeight: 600 }}>
                  Swing Trade Analysis
                </span>
                <Link 
                  to="/screener" 
                  style={{ 
                    fontSize: 12, 
                    fontWeight: 600, 
                    color: 'var(--color-brand, #3b82f6)', 
                    textDecoration: 'none', 
                    display: 'inline-flex', 
                    alignItems: 'center', 
                    gap: 4, 
                    padding: '4px 10px', 
                    background: 'rgba(59, 130, 246, 0.1)', 
                    border: '1px solid rgba(59, 130, 246, 0.25)', 
                    borderRadius: 6,
                    cursor: 'pointer' 
                  }}
                >
                  View Market-Wide Buy/Sell Screener →
                </Link>
              </div>
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                {/* Track in Audit Button */}
                <button
                  type="button"
                  onClick={() => handleTrackInAudit(false)}
                  disabled={isTrackingAudit || auditTracked}
                  style={{
                    fontSize: 12,
                    fontWeight: 600,
                    color: auditTracked && !userBoughtThis ? '#10b981' : 'var(--color-text-primary)',
                    background: auditTracked && !userBoughtThis ? 'rgba(16, 185, 129, 0.12)' : 'rgba(255, 255, 255, 0.05)',
                    border: `1px solid ${auditTracked && !userBoughtThis ? 'rgba(16, 185, 129, 0.3)' : 'var(--color-border)'}`,
                    borderRadius: 6,
                    padding: '4px 10px',
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: 6,
                    cursor: auditTracked ? 'default' : 'pointer',
                    transition: 'all 0.2s ease',
                  }}
                  title="Queue and evaluate this recommendation in the 11-day audit cycle"
                >
                  {auditTracked && !userBoughtThis ? (
                    <>
                      <CheckCircle2 size={14} color="#10b981" />
                      Tracked in Audit
                    </>
                  ) : (
                    <>
                      <FileSpreadsheet size={14} color="#38bdf8" />
                      {isTrackingAudit ? 'Tracking...' : 'Track in Audit'}
                    </>
                  )}
                </button>

                {/* User Bought / Executed Button */}
                <button
                  type="button"
                  onClick={() => handleTrackInAudit(true)}
                  disabled={isTrackingAudit || userBoughtThis}
                  style={{
                    fontSize: 12,
                    fontWeight: 600,
                    color: userBoughtThis ? '#10b981' : '#ec4899',
                    background: userBoughtThis ? 'rgba(16, 185, 129, 0.12)' : 'rgba(236, 72, 153, 0.1)',
                    border: `1px solid ${userBoughtThis ? 'rgba(16, 185, 129, 0.3)' : 'rgba(236, 72, 153, 0.3)'}`,
                    borderRadius: 6,
                    padding: '4px 10px',
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: 6,
                    cursor: userBoughtThis ? 'default' : 'pointer',
                    transition: 'all 0.2s ease',
                  }}
                  title="Record that you bought this stock at current price and track Day 1..11 PnL in Excel"
                >
                  {userBoughtThis ? (
                    <>
                      <CheckCircle2 size={14} color="#10b981" />
                      Bought &amp; Tracked (Day 1..11)
                    </>
                  ) : (
                    <>
                      <ShoppingCart size={14} />
                      I Bought @ ₹{(swingTrade.trade_plan?.entry_price || info?.currentPrice || quote?.price || 0).toFixed(2)}
                    </>
                  )}
                </button>

                {/* Download Audit Excel */}
                <button
                  onClick={handleDownloadLatestExcel}
                  disabled={downloadingExcel}
                  style={{
                    fontSize: 12,
                    fontWeight: 600,
                    color: '#38bdf8',
                    textDecoration: 'none',
                    background: 'rgba(56, 189, 248, 0.1)',
                    border: '1px solid rgba(56, 189, 248, 0.25)',
                    borderRadius: 6,
                    padding: '4px 10px',
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: 6,
                    cursor: downloadingExcel ? 'not-allowed' : 'pointer',
                    transition: 'all 0.2s ease',
                  }}
                  title="Download institutional multi-sheet Excel spreadsheet tracking Day 1..11 performance, PnL & booked trades"
                >
                  <Download size={14} className={downloadingExcel ? 'spin' : ''} />
                  {downloadingExcel ? 'Downloading...' : 'Audit Excel (.xlsx)'}
                </button>

                <span className={`badge ${swingTrade.action === 'BUY' ? 'badge-buy' : swingTrade.action === 'SELL' ? 'badge-sell' : 'badge-hold'}`} style={{ fontSize: 14, padding: '4px 12px' }}>
                  {swingTrade.action || 'HOLD'} (Score: {(swingTrade.total_score ?? 50).toFixed(1)})
                </span>
              </div>
            </div>

            {/* Actionable Guidance Banner */}
            <div style={{ 
              marginBottom: 16, 
              padding: '10px 14px', 
              borderRadius: 8, 
              display: 'flex', 
              alignItems: 'center', 
              gap: 10,
              fontSize: 13,
              lineHeight: 1.4,
              background: swingTrade.action === 'BUY' 
                ? 'rgba(16, 185, 129, 0.1)' 
                : swingTrade.action === 'SELL' 
                  ? 'rgba(239, 68, 68, 0.1)' 
                  : 'rgba(245, 158, 11, 0.1)',
              border: `1px solid ${
                swingTrade.action === 'BUY' 
                  ? 'rgba(16, 185, 129, 0.3)' 
                  : swingTrade.action === 'SELL' 
                    ? 'rgba(239, 68, 68, 0.3)' 
                    : 'rgba(245, 158, 11, 0.3)'
              }`,
              color: swingTrade.action === 'BUY' 
                ? 'var(--color-bullish)' 
                : swingTrade.action === 'SELL' 
                  ? 'var(--color-bearish)' 
                  : '#f59e0b'
            }}>
              <Info size={18} style={{ flexShrink: 0 }} />
              <div>
                {swingTrade.action === 'BUY' && (
                  <span><strong>Bullish Signal:</strong> High conviction score ({(swingTrade.total_score ?? 60).toFixed(1)}/100). Favorable reward-to-risk setup. Target is ₹{(swingTrade.trade_plan?.target_price ?? 0).toFixed(2)} (+{(swingTrade.trade_plan?.expected_gain_pct ?? 0).toFixed(2)}% from Best Buy ₹{(swingTrade.trade_plan?.best_buy_price || swingTrade.trade_plan?.entry_price || 0).toFixed(2)}) with Stop Loss at ₹{(swingTrade.trade_plan?.stop_loss ?? 0).toFixed(2)}.</span>
                )}
                {swingTrade.action === 'SELL' && (
                  <span><strong>Bearish Signal:</strong> Low conviction score ({(swingTrade.total_score ?? 40).toFixed(1)}/100). Downward momentum detected. Expected drop to ₹{(swingTrade.trade_plan?.target_price ?? 0).toFixed(2)} (-{(swingTrade.trade_plan?.expected_gain_pct ?? 0).toFixed(2)}% from Best Entry ₹{(swingTrade.trade_plan?.best_buy_price || swingTrade.trade_plan?.entry_price || 0).toFixed(2)}). Capital preservation recommended.</span>
                )}
                {swingTrade.action === 'HOLD' && (
                  <span><strong>Neutral / Consolidation (Neither Buy Nor Sell):</strong> The stock is range-bound between Calculated Support ₹{(swingTrade.trade_plan?.stop_loss ?? 0).toFixed(2)} (-{(swingTrade.trade_plan?.risk_pct ?? 0).toFixed(2)}%) and Calculated Resistance ₹{(swingTrade.trade_plan?.target_price ?? 0).toFixed(2)} (+{(swingTrade.trade_plan?.expected_gain_pct ?? 0).toFixed(2)}% from Base). <em>Action: Do not buy blindly in mid-channel; wait for a confirmed breakout above ₹{(swingTrade.trade_plan?.target_price ?? 0).toFixed(2)} or look for reversal accumulation near Support ₹{(swingTrade.trade_plan?.stop_loss ?? 0).toFixed(2)}.</em></span>
                )}
              </div>
            </div>
            
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))', gap: 16 }}>
              <div style={{ padding: 12, background: 'rgba(255,255,255,0.02)', borderRadius: 8 }}>
                <div style={{ fontSize: 12, color: 'var(--color-text-muted)', marginBottom: 4 }}>Expected Duration</div>
                <div style={{ fontSize: 16, fontWeight: 600, color: 'var(--color-text-primary)' }}>{swingTrade.trade_plan?.estimated_hold_time || '3 to 4 Days'}</div>
              </div>
              <div style={{ padding: 12, background: 'rgba(255,255,255,0.02)', borderRadius: 8 }}>
                <div style={{ fontSize: 12, color: 'var(--color-text-muted)', marginBottom: 4 }}>
                  {swingTrade.action === 'SELL' ? 'Expected Drop' : (swingTrade.action === 'HOLD' ? 'Upper Resistance' : 'Potential Gain (Target)')}
                </div>
                <div style={{ fontSize: 16, fontWeight: 600, color: swingTrade.action === 'SELL' ? 'var(--color-bearish)' : (swingTrade.action === 'HOLD' ? 'var(--color-text-primary)' : 'var(--color-bullish)') }}>
                  {swingTrade.action === 'SELL' ? '-' : '+'}{(swingTrade.trade_plan?.expected_gain_pct ?? 15).toFixed(2)}%
                </div>
                <div style={{ fontSize: 10, color: 'var(--color-text-muted)', marginTop: 2 }}>from Best Buy</div>
              </div>
              <div style={{ padding: 12, background: 'rgba(255,255,255,0.02)', borderRadius: 8 }}>
                <div style={{ fontSize: 12, color: 'var(--color-text-muted)', marginBottom: 4 }}>
                  {swingTrade.action === 'HOLD' ? 'Lower Support' : 'Max Risk (Stop Loss)'}
                </div>
                <div style={{ fontSize: 16, fontWeight: 600, color: swingTrade.action === 'HOLD' ? 'var(--color-text-primary)' : 'var(--color-bearish)' }}>
                  -{(swingTrade.trade_plan?.risk_pct ?? 7).toFixed(2)}%
                </div>
                <div style={{ fontSize: 10, color: 'var(--color-text-muted)', marginTop: 2 }}>from Best Buy</div>
              </div>
              <div style={{ padding: 12, background: 'rgba(255,255,255,0.02)', borderRadius: 8 }}>
                <div style={{ fontSize: 12, color: 'var(--color-text-muted)', marginBottom: 4 }}>
                  {swingTrade.action === 'HOLD' ? 'Accumulation Base' : 'Best Buy / Entry Price'}
                </div>
                <div style={{ fontSize: 16, fontWeight: 700, color: '#38bdf8' }}>₹{(swingTrade.trade_plan?.best_buy_price || swingTrade.trade_plan?.entry_price || 0).toFixed(2)}</div>
                <div style={{ fontSize: 10, color: 'var(--color-text-muted)', marginTop: 2 }}>
                  CMP: ₹{(quote?.price || swingTrade.trade_plan?.current_price || swingTrade.trade_plan?.cmp || 0).toFixed(2)}
                </div>
              </div>
              <div style={{ padding: 12, background: 'rgba(255,255,255,0.02)', borderRadius: 8 }}>
                <div style={{ fontSize: 12, color: 'var(--color-text-muted)', marginBottom: 4 }}>
                  {swingTrade.action === 'HOLD' ? 'Support Price' : 'Stop Loss Level'}
                </div>
                <div style={{ fontSize: 16, fontWeight: 600, color: 'var(--color-text-primary)' }}>₹{(swingTrade.trade_plan?.stop_loss ?? 1400).toFixed(2)}</div>
              </div>
              <div style={{ padding: 12, background: 'rgba(255,255,255,0.02)', borderRadius: 8 }}>
                <div style={{ fontSize: 12, color: 'var(--color-text-muted)', marginBottom: 4 }}>
                  {swingTrade.action === 'HOLD' ? 'Resistance Price' : 'Target Price (T2)'}
                </div>
                <div style={{ fontSize: 16, fontWeight: 600, color: 'var(--color-text-primary)' }}>₹{(swingTrade.trade_plan?.target_price ?? 1700).toFixed(2)}</div>
                <div style={{ fontSize: 10, color: 'var(--color-text-muted)', marginTop: 2 }}>
                  {swingTrade.trade_plan?.cmp_gain_pct !== undefined ? `(${swingTrade.trade_plan.cmp_gain_pct >= 0 ? '+' : ''}${swingTrade.trade_plan.cmp_gain_pct.toFixed(1)}% from CMP)` : ''}
                </div>
              </div>
            </div>

            {/* Staged Multi-Tier Targets Breakdown */}
            {swingTrade.trade_plan?.targets && swingTrade.trade_plan.targets.length > 0 && swingTrade.action !== 'HOLD' && (
              <div style={{ marginTop: 14, paddingTop: 14, borderTop: '1px solid rgba(255,255,255,0.06)' }}>
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 8, flexWrap: 'wrap', gap: 6 }}>
                  <div style={{ fontSize: 12, fontWeight: 600, color: 'var(--color-text-secondary)' }}>
                    Multi-Tier Price Targets (Dynamic Milestones Anchored to Best Buy)
                  </div>
                  <div style={{ fontSize: 11, color: 'var(--color-text-muted)' }}>
                    Derived from calculated optimal entry & ATR
                  </div>
                </div>
                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))', gap: 10 }}>
                  {swingTrade.trade_plan.targets.map((tgt: any, idx: number) => {
                    const isOptimal = idx === 1;
                    return (
                      <div 
                        key={idx}
                        style={{ 
                          padding: '10px 12px', 
                          borderRadius: 8, 
                          background: isOptimal ? 'rgba(16, 185, 129, 0.08)' : 'rgba(255,255,255,0.02)',
                          border: `1px solid ${isOptimal ? 'rgba(16, 185, 129, 0.25)' : 'rgba(255,255,255,0.05)'}`,
                        }}
                      >
                        <div style={{ fontSize: 11, color: isOptimal ? 'var(--color-bullish)' : 'var(--color-text-muted)', fontWeight: 600, marginBottom: 2 }}>
                          {tgt.level || `Target ${idx + 1}`}
                        </div>
                        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline' }}>
                          <span style={{ fontSize: 16, fontWeight: 700, color: 'var(--color-text-primary)' }}>
                            ₹{Number(tgt.price || 0).toFixed(2)}
                          </span>
                          <span style={{ fontSize: 12, fontWeight: 600, color: swingTrade.action === 'SELL' ? 'var(--color-bearish)' : 'var(--color-bullish)' }}>
                            {swingTrade.action === 'SELL' ? '-' : '+'}{Number(tgt.gain_pct || 0).toFixed(1)}%
                          </span>
                        </div>
                        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginTop: 3 }}>
                          <span style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>from Best Buy</span>
                          {tgt.cmp_gain_pct !== undefined && (
                            <span style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>
                              ({tgt.cmp_gain_pct >= 0 ? '+' : ''}{Number(tgt.cmp_gain_pct || 0).toFixed(1)}% CMP)
                            </span>
                          )}
                        </div>
                        {tgt.reward_to_risk > 0 && (
                          <div style={{ fontSize: 10, color: 'var(--color-text-muted)', marginTop: 4 }}>
                            Reward-to-Risk: <strong style={{ color: 'var(--color-text-secondary)' }}>{tgt.reward_to_risk}:1</strong>
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              </div>
            )}

            {/* Strategy & Volatility Advice */}
            {swingTrade.trade_plan?.entry_advice && (
              <div style={{ 
                marginTop: 12, 
                padding: '10px 12px', 
                borderRadius: 8, 
                background: 'rgba(59, 130, 246, 0.06)', 
                border: '1px solid rgba(59, 130, 246, 0.2)',
                fontSize: 12,
                lineHeight: 1.4,
                color: 'var(--color-text-secondary)'
              }}>
                <div style={{ fontWeight: 600, color: '#60a5fa', marginBottom: 2 }}>
                  Execution Strategy &amp; Target Mechanics
                </div>
                <div>{swingTrade.trade_plan.entry_advice}</div>
                <div style={{ fontSize: 11, color: 'var(--color-text-muted)', marginTop: 4 }}>
                  Target percentages are measured from current price; conservative milestone T1 sits near 11%.
                </div>
              </div>
            )}
            
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, minmax(0, 1fr))', gap: 12, marginTop: 16, paddingTop: 16, borderTop: '1px solid var(--color-border)' }}>
               <div style={{ textAlign: 'center' }}>
                 <div style={{ fontSize: 12, color: 'var(--color-text-muted)' }}>Technical Score</div>
                 <div style={{ fontSize: 14, fontWeight: 500 }}>{swingTrade.scores?.technical != null ? Number(swingTrade.scores.technical).toFixed(1) : '50.0'} / 100</div>
               </div>
               <div style={{ textAlign: 'center', borderLeft: '1px solid var(--color-border)', borderRight: '1px solid var(--color-border)' }}>
                 <div style={{ fontSize: 12, color: 'var(--color-text-muted)' }}>Fundamental Score</div>
                 <div style={{ fontSize: 14, fontWeight: 500 }}>{swingTrade.scores?.fundamental != null ? Number(swingTrade.scores.fundamental).toFixed(1) : '50.0'} / 100</div>
               </div>
               <div style={{ textAlign: 'center' }}>
                 <div style={{ fontSize: 12, color: 'var(--color-text-muted)' }}>News Sentiment</div>
                 <div style={{ fontSize: 14, fontWeight: 500 }}>{swingTrade.scores?.sentiment != null ? Number(swingTrade.scores.sentiment).toFixed(1) : '50.0'} / 100</div>
               </div>
            </div>
          </div>
        )}

      </div>

      {/* Zerodha Kite Market Depth Modal */}
      {showDepthModal && (
        <MarketDepthModal
          isOpen={showDepthModal}
          symbol={symbol}
          onClose={() => setShowDepthModal(false)}
          onTrade={(direction, price) => {
            setShowDepthModal(false)
            navigate('/paper-trading', { state: { symbol, direction, price } })
          }}
        />
      )}

    </div>
  )
}

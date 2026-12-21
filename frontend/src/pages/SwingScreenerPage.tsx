import { useEffect, useState, useMemo, useRef } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { marketApi, paperTradingApi, alertsApi, swingAuditApi, scannerApi } from '../services/api'
import { useAuth } from '../AuthContext'
import { 
  TrendingUp, TrendingDown, Minus, RefreshCw, Search, Filter, 
  ExternalLink, Briefcase, Bell, CheckCircle2, ShieldAlert, 
  ArrowUpRight, ArrowDownRight, Layers, LayoutGrid, List, Sparkles, AlertCircle, Target, Download,
  FileSpreadsheet, History, Calendar, X, Activity, ShieldCheck
} from 'lucide-react'
import { toast } from '../components/Toast'
import ZerodhaOrderModal from '../components/ZerodhaOrderModal'
import { extractConciseVetoAdvice, formatAdvisoryLabels, selectDefaultScreenerTab } from '../utils/screenerDisplay'

interface TargetLevel {
  level: string
  price: number
  gain_pct: number
  cmp_gain_pct?: number
  reward_to_risk: number
}

interface TradePlan {
  entry_price: number
  current_price?: number
  cmp?: number
  best_buy_price?: number
  optimal_entry_price?: number
  entry_type?: 'PULLBACK_DIP' | 'BREAKOUT' | 'MARKET_CMP' | 'RALLY_SELL' | 'BREAKDOWN' | 'CONSOLIDATION' | 'BREAKOUT_CONFIRMATION' | string
  breakout_watch_status?: 'WATCHING_BREAKOUT' | 'CONFIRMED_BREAKOUT' | string | null
  entry_zone?: string
  entry_advice?: string
  optimal_expected_gain_pct?: number
  optimal_reward_to_risk?: number
  stop_loss: number
  target_price: number
  target_1?: number
  target_2?: number
  target_3?: number
  expected_gain_pct: number
  risk_pct: number
  reward_to_risk: number
  cmp_gain_pct?: number
  cmp_risk_pct?: number
  estimated_hold_time: string
  targets?: TargetLevel[]
}

interface SwingStock {
  symbol: string
  name: string
  action: 'BUY' | 'SELL' | 'HOLD'
  total_score: number
  scores: {
    technical: number
    fundamental: number
    sentiment: number
  }
  market_regime?: string
  market_defense_active?: boolean
  cap_segment?: string
  is_fast_growth?: boolean
  is_below_best_buy?: boolean
  best_buy_gap_pct?: number
  entry_timing_status?: string
  expected_value_pct?: number
  calibrated_win_prob?: number
  best_buy_reach_prob?: number
  t2_hit_prob_at_best_buy?: number
  position_size_pct?: number
  risk_normalized_capital_inr?: number
  macro_regime?: string
  high_profit_rank_score?: number
  qualitative_summary?: string[]
  professional_advisory?: {
    consensus?: string
    ca_forensic?: { verdict?: string; grade?: string; score?: number; status?: string; notes?: string[] }
    cfa_valuation?: { verdict?: string; style_tag?: string; score?: number; status?: string; notes?: string[] }
    risk_analyst?: { risk_tier?: string; var_95_daily_pct?: number; cvar_95_expected_shortfall_pct?: number; var_95_pct?: number; cvar_95_pct?: number; stress_drawdown_pct?: number; risk_grade?: string }
    security_analyst?: { clean_clearance?: boolean; verdict?: string; score?: number; status?: string; flags?: string[] }
  }
  corporate_action?: {
    adjusted?: boolean
    cumulative_factor?: number
    event_types?: string[]
    badges?: string[]
    risk_note?: string | null
  }
  trade_plan: TradePlan | null
  news_sentiment?: string
  error?: string
}

interface ScreenerResponse {
  timestamp: string
  sector: string
  macro_regime?: string
  quant_regime?: string
  stocks_scanned: number
  setups_found: number
  summary: {
    total_scanned: number
    sector_universe_total?: number
    stage2_shortlisted?: number
    raw_buy_candidates?: number
    buy_shortlist_cap?: number
    valid_results: number
    buy_count: number
    sell_count: number
    hold_count: number
    avg_buy_gain_pct: number
    avg_buy_rr: number
    avg_sell_drop_pct: number
    top_buy_pick: string | null
    top_sell_pick: string | null
    macro_regime?: string
    quant_regime?: string
    crash_lock_active?: boolean
    zero_stock_reason?: string | null
    veto_breakdown?: Record<string, number>
  }
  buy_stocks: SwingStock[]
  sell_stocks: SwingStock[]
  hold_stocks: SwingStock[]
  top_setups: SwingStock[]
  all_results: SwingStock[]
}

const VETO_BUCKET_LABELS: Record<string, string> = {
  CHOP_MACRO: 'Macro / Chop',
  SECTOR_RRG: 'Sector RRG',
  CHARTIST: 'Chartist',
  OVERBOUGHT_EXTENDED: 'Overbought',
  EV_WINPROB_RR: 'EV / Win% / R:R',
  NO_CHASE: 'No-Chase',
  TREND_EMA: 'EMA Trend',
  FUNDAMENTAL_ADVISORY: 'Advisory / Surv.',
  EARNINGS_BLACKOUT: 'Earnings',
  DATA_HYGIENE: 'Data / Liquidity',
  LOW_CONVICTION: 'Low Conviction',
}

const SECTOR_OPTIONS = [
  { id: 'ALL_INDIA_STRICT_PRETRIGGER', label: 'Pre-Trigger Best Buy Strict (All India → Top 5)' },
  { id: 'ALL_INDIA_HIGH_PROFIT', label: 'Best Entry & High Profit (All India → Top 5)' },
  { id: 'ALL_LIQUID_INDIA', label: 'All NSE & BSE Liquid (Funnel → Top 5)' },
  { id: 'NIFTY_50', label: 'Nifty 50 (50 → Top 5)' },
  { id: 'BANKING', label: 'Banking & Financials (All → Top 5)' },
  { id: 'IT', label: 'IT & Technology (All → Top 5)' },
  { id: 'AUTO', label: 'Automotive & Ancillaries (All → Top 5)' },
  { id: 'PHARMA', label: 'Pharma & Healthcare (All → Top 5)' },
  { id: 'ENERGY', label: 'Energy & Utilities (All → Top 5)' },
  { id: 'FMCG', label: 'FMCG & Consumer (All → Top 5)' },
  { id: 'METAL', label: 'Metals & Mining (All → Top 5)' },
  { id: 'MID_CAP', label: 'Midcap Growth (All → Top 5)' },
  { id: 'SMALL_CAP', label: 'Smallcap Momentum (All → Top 5)' },
  { id: 'MICRO_CAP', label: 'Microcap Selective (>= ₹1 Cr → Top 5)' },
]

export default function SwingScreenerPage() {
  const navigate = useNavigate()
  const { user } = useAuth()
  const isAdmin = Boolean(user?.is_admin)
  const [activeCategory, setActiveCategory] = useState<'EQUITY' | 'INTRADAY' | 'FUTURES' | 'OPTIONS'>('EQUITY')
  const [categoryPayload, setCategoryPayload] = useState<any>(null)
  const [loadingCategory, setLoadingCategory] = useState(false)
  const [sector, setSector] = useState('NIFTY_50')
  const [activeTab, setActiveTab] = useState<'BUY' | 'SELL' | 'HOLD' | 'ALL'>('BUY')
  const [expandedCards, setExpandedCards] = useState<Record<string, boolean>>({})
  const [viewMode, setViewMode] = useState<'cards' | 'table'>('cards')
  const [searchQuery, setSearchQuery] = useState('')
  const [minScore, setMinScore] = useState<number>(0)
  const [belowBestBuyOnly, setBelowBestBuyOnly] = useState<boolean>(false)
  const [topCap, setTopCap] = useState<number>(0) // 0 = All, 25 = Top 25, 50 = Top 50
  
  const [data, setData] = useState<ScreenerResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [refreshing, setRefreshing] = useState(false)
  const [scanProgress, setScanProgress] = useState<number | null>(null)
  const [scanMeta, setScanMeta] = useState<{ stage?: string; completed?: number; total?: number; elapsedSec?: number }>({})
  const scanGenerationRef = useRef(0)
  const userSelectedTabRef = useRef(false)
  const [syncingAudit, setSyncingAudit] = useState(false)
  const [tradingSymbol, setTradingSymbol] = useState<string | null>(null)
  const [showArchiveModal, setShowArchiveModal] = useState(false)
  const [archiveFiles, setArchiveFiles] = useState<any[]>([])
  const [loadingArchives, setLoadingArchives] = useState(false)
  const [downloadingExcel, setDownloadingExcel] = useState(false)
  const [rollingOver, setRollingOver] = useState(false)
  const [cycleData, setCycleData] = useState<any>(null)
  const [orderModalStock, setOrderModalStock] = useState<SwingStock | null>(null)
  const [orderModalOpen, setOrderModalOpen] = useState(false)
  const [isGttMode, setIsGttMode] = useState(false)

  const fetchCurrentCycle = async () => {
    try {
      const res = await swingAuditApi.getCurrentCycle()
      if (res.data?.cycle) {
        setCycleData(res.data.cycle)
      }
    } catch (e) {
      console.debug('Failed to load current cycle summary:', e)
    }
  }

  const handleDownloadLatestExcel = async () => {
    setDownloadingExcel(true)
    try {
      const filename = await swingAuditApi.downloadLatestExcel()
      toast.success('Audit Excel Downloaded', filename)
    } catch (err: any) {
      console.error('Audit Excel download failed:', err)
      toast.error('Download Failed', err.message || 'Could not download audit Excel spreadsheet')
    } finally {
      setDownloadingExcel(false)
    }
  }

  const handleDownloadArchiveExcel = async (filename: string) => {
    try {
      await swingAuditApi.downloadArchiveExcel(filename)
      toast.success('Archive Downloaded', filename)
    } catch (err: any) {
      console.error('Archive download failed:', err)
      toast.error('Download Failed', err.message || 'Could not download archive file')
    }
  }

  const handleRolloverCycle = async () => {
    const cycleNum = cycleData?.cycle_number || 1
    const confirmMsg = `Finalize and archive Audit Cycle #${cycleNum} (freezing its scorecard into a permanent .xlsx file) and initialize Cycle #${cycleNum + 1}?`
    if (!window.confirm(confirmMsg)) return

    setRollingOver(true)
    try {
      const res = await swingAuditApi.rolloverCycle(true)
      const data = res.data
      toast.success(
        `Cycle #${cycleNum} Finalized!`,
        `Scorecard frozen into ${data?.completed_cycle?.archive_file || 'archive'}. Cycle #${data?.active_cycle?.cycle_number || cycleNum + 1} is now ACTIVE.`
      )
      await fetchCurrentCycle()
      await fetchArchiveFiles()
    } catch (err: any) {
      console.error('Cycle rollover failed:', err)
      toast.error('Rollover Failed', err?.response?.data?.message || err.message)
    } finally {
      setRollingOver(false)
    }
  }

  const fetchArchiveFiles = async () => {
    setLoadingArchives(true)
    try {
      const res = await swingAuditApi.listFiles()
      setArchiveFiles(res.data?.files || [])
    } catch (err: any) {
      console.error('Failed to load audit archives:', err)
      toast.error('Failed to load audit archives', err?.response?.data?.detail || err.message)
    } finally {
      setLoadingArchives(false)
    }
  }

  const handleOpenArchives = () => {
    setShowArchiveModal(true)
    fetchArchiveFiles()
  }

  const handleSyncAudit = async () => {
    setSyncingAudit(true)
    try {
      toast.info('Synchronizing Audit', 'Evaluating 11-day price milestones and ratchet stops...')
      const res = await swingAuditApi.sync(false)
      const cataloged = res.data.cataloged_count || 0
      const updated = res.data.updated_count || 0
      if (res.data.status === 'partial_success' || (updated === 0 && (res.data.total_trades || 0) > 0)) {
        toast.warning(
          'Audit Sync Incomplete',
          res.data.message || `0 active stock prices could be updated. Please verify database columns.`
        )
      } else {
        toast.success(
          '11-Day Audit Synced!',
          `Evaluated ${updated} stocks (${cataloged} new cataloged) | Win Rate: ${res.data.win_rate ?? 0}% | P&L: ₹${res.data.total_pnl_rupees ?? 0}`
        )
      }
      // Refresh screener, cycle summary, and archives to display latest state
      fetchScreener(false)
      fetchCurrentCycle()
      fetchArchiveFiles()
    } catch (err: any) {
      console.error('Audit sync failed:', err)
      toast.error('Audit sync failed', err?.response?.data?.detail || err.message)
    } finally {
      setSyncingAudit(false)
    }
  }

  const handleSelectTab = (tab: 'BUY' | 'SELL' | 'HOLD' | 'ALL') => {
    userSelectedTabRef.current = true
    setActiveTab(tab)
  }

  const applyScreenerResult = (payload: ScreenerResponse, preserveUserTab = false) => {
    setData(payload)
    // Auto-select BUY > SELL > HOLD > ALL whenever a fresh scan runs unless the user explicitly clicked a tab during polling
    const allLen = payload?.all_results?.length ?? 0
    if (allLen > 0 && !(preserveUserTab && userSelectedTabRef.current)) {
      setActiveTab(selectDefaultScreenerTab(payload))
    }
  }

  const fetchScreener = async (forceRefresh = false) => {
    const gen = ++scanGenerationRef.current
    if (forceRefresh) {
      userSelectedTabRef.current = false
      setRefreshing(true)
    } else {
      userSelectedTabRef.current = false
      setLoading(true)
    }
    setScanProgress(null)
    setScanMeta({})
    const scanStartedAt = Date.now()

    try {
      const startRes = await marketApi.startScreenerScan(sector, forceRefresh)
      if (scanGenerationRef.current !== gen) return

      const initialJob = startRes.data
      if (initialJob?.status === 'completed' && initialJob?.result) {
        applyScreenerResult(initialJob.result)
        setScanProgress(null)
        setScanMeta({})
        if (forceRefresh) toast.success('Market scan updated successfully')
        return
      }

      // Immediately show LKG snapshot while background scan progresses if available
      if (initialJob?.cached_data) {
        applyScreenerResult(initialJob.cached_data, false)
        setLoading(false)
      }
      const initPct = typeof initialJob?.progress === 'number' ? initialJob.progress : 5
      setScanProgress(initPct)
      setScanMeta({
        stage: initialJob?.stage || 'Queued for market scan',
        completed: initialJob?.completed ?? 0,
        total: initialJob?.total ?? 0,
        elapsedSec: 0,
      })

      const jobId = initialJob?.job_id
      if (!jobId) {
        const fallbackRes = await marketApi.getScreener(sector, forceRefresh)
        if (scanGenerationRef.current !== gen) return
        applyScreenerResult(fallbackRes.data)
        if (forceRefresh) toast.success('Market scan updated successfully')
        return
      }

      // Poll lightweight status endpoint smoothly (1s initially, 1.5s thereafter; max ~180s)
      let consecutiveErrors = 0
      let lastPct = initPct
      let lastChangedAt = Date.now()

      for (let attempt = 0; attempt < 120; attempt++) {
        const waitMs = attempt < 10 ? 1000 : 1500
        await new Promise((resolve) => setTimeout(resolve, waitMs))
        if (scanGenerationRef.current !== gen) return

        const elapsedSec = Math.max(1, Math.round((Date.now() - scanStartedAt) / 1000))
        setScanMeta((prev) => ({ ...prev, elapsedSec }))

        let pollRes: any = null
        try {
          pollRes = await marketApi.getScreenerScanStatus(jobId)
          consecutiveErrors = 0
        } catch (pollErr: any) {
          consecutiveErrors++
          if (consecutiveErrors >= 4) {
            throw pollErr
          }
          continue
        }

        if (scanGenerationRef.current !== gen) return
        const job = pollRes?.data

        if (typeof job?.progress === 'number') {
          if (job.progress !== lastPct) {
            lastPct = job.progress
            lastChangedAt = Date.now()
          }
          setScanProgress((prev) => (prev === null ? job.progress : Math.max(prev, job.progress)))
        }
        setScanMeta({
          stage: job?.stage || (job?.progress && job.progress > 15 ? 'Analyzing stocks' : 'Waiting for worker'),
          completed: typeof job?.completed === 'number' ? job.completed : undefined,
          total: typeof job?.total === 'number' ? job.total : undefined,
          elapsedSec,
        })

        if (job?.status === 'completed' && job?.result) {
          applyScreenerResult(job.result, true)
          setScanProgress(null)
          setScanMeta({})
          if (forceRefresh) toast.success('Market scan updated successfully')
          return
        }
        if (job?.status === 'failed') {
          throw new Error(job.error || 'Background scan failed')
        }
        // Detect stalled progress (>65s with no movement) so UI never freezes indefinitely at 5%
        if (Date.now() - lastChangedAt > 65000) {
          throw new Error('Scan stalled without worker progress. Please click Run Scan to retry.')
        }
      }

      // If background scan takes longer than 180s, gracefully hydrate latest verified setups rather than failing blank
      try {
        const fallbackRes = await marketApi.getScreener(sector, false)
        if (scanGenerationRef.current !== gen) return
        if (fallbackRes?.data && (fallbackRes.data.buy_stocks?.length || fallbackRes.data.hold_stocks?.length || fallbackRes.data.all_results?.length)) {
          applyScreenerResult(fallbackRes.data)
          toast.info('Market scan is finalizing in the background. Showing latest verified setups.')
          return
        }
      } catch (fallbackErr) {
        console.debug('LKG fallback retrieval skipped:', fallbackErr)
      }

      throw new Error('Market scan timed out after 180s')
    } catch (err: any) {
      if (scanGenerationRef.current !== gen) return
      console.error('Failed to fetch screener:', err)
      toast.error('Failed to load swing trade screener', err?.message || 'Network error')
    } finally {
      if (scanGenerationRef.current === gen) {
        setLoading(false)
        setRefreshing(false)
        setScanProgress(null)
        setScanMeta({})
      }
    }
  }

  useEffect(() => {
    fetchScreener(false)
    fetchCurrentCycle()
    return () => {
      scanGenerationRef.current += 1
    }
  }, [sector])

  const loadCategoryScanner = async (cat: 'INTRADAY' | 'FUTURES' | 'OPTIONS') => {
    setLoadingCategory(true)
    try {
      const res =
        cat === 'INTRADAY'
          ? await scannerApi.getIntraday(12)
          : cat === 'FUTURES'
            ? await scannerApi.getFutures(12)
            : await scannerApi.getOptions(10)
      setCategoryPayload(res.data || null)
    } catch (err: any) {
      toast.error(`Failed to load ${cat} scanner`, err?.response?.data?.detail || err.message)
      setCategoryPayload(null)
    } finally {
      setLoadingCategory(false)
    }
  }

  useEffect(() => {
    if (activeCategory !== 'EQUITY') {
      loadCategoryScanner(activeCategory)
    }
  }, [activeCategory])

  // Interactive Zerodha-style order modal launcher
  const handleOpenOrderModal = (stock: SwingStock) => {
    setOrderModalStock(stock)
    setIsGttMode(false)
    setOrderModalOpen(true)
  }

  // Interactive Zerodha GTT (Good-Till-Triggered) modal launcher
  const handleOpenGttModal = (stock: SwingStock) => {
    setOrderModalStock(stock)
    setIsGttMode(true)
    setOrderModalOpen(true)
  }

  // Quick Coupled Alerts action (Buy Pre-Alert, Target Pre-Alert, and Stop Loss)
  const handleQuickAlert = async (stock: SwingStock) => {
    if (!stock.trade_plan) return
    try {
      const cmp = stock.trade_plan.current_price || stock.trade_plan.cmp || stock.trade_plan.entry_price || 100.0
      await alertsApi.screenerSetup({
        symbol: stock.symbol,
        current_price: cmp,
        best_buy_price: stock.trade_plan.best_buy_price || stock.trade_plan.optimal_entry_price,
        target_price: stock.trade_plan.target_price,
        stop_loss: stock.trade_plan.stop_loss,
        proximity_pct: 1.0,
      })
      toast.success(
        `Coupled Alerts Set: ${stock.symbol}`,
        `Pre-alerts active for Buy Zone, Target (Sell before loss), and Stop Loss!`
      )
    } catch (err: any) {
      toast.error('Failed to set coupled alerts', err?.response?.data?.detail || err.message)
    }
  }

  // Filtered stocks based on tab, query, score, best-buy discount, and top-N cap
  const displayedStocks = useMemo(() => {
    if (!data) return []
    let list: SwingStock[] = []
    if (activeTab === 'BUY') list = data.buy_stocks || []
    else if (activeTab === 'SELL') list = data.sell_stocks || []
    else if (activeTab === 'HOLD') list = data.hold_stocks || []
    else list = data.all_results || []

    const filtered = list.filter(stock => {
      const matchesSearch = 
        stock.symbol.toLowerCase().includes(searchQuery.toLowerCase()) ||
        (stock.name && stock.name.toLowerCase().includes(searchQuery.toLowerCase()))
      const matchesScore = stock.total_score >= minScore
      const plan = stock.trade_plan
      const cmp = plan ? (plan.current_price || plan.cmp || plan.entry_price || 0) : 0
      const bestBuy = plan ? (plan.best_buy_price || plan.optimal_entry_price || plan.entry_price || 0) : 0
      const isBelowOrAtBestBuy = Boolean(stock.is_below_best_buy) || (cmp > 0 && bestBuy > 0 && cmp <= bestBuy)
      const matchesBestBuy = !belowBestBuyOnly || isBelowOrAtBestBuy
      return matchesSearch && matchesScore && matchesBestBuy
    })
    return topCap > 0 ? filtered.slice(0, topCap) : filtered
  }, [data, activeTab, searchQuery, minScore, belowBestBuyOnly, topCap])

  return (
    <div style={{ maxWidth: 1400, margin: '0 auto', paddingBottom: 60 }}>
      {/* Page Header */}
      <div className="page-header" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', flexWrap: 'wrap', gap: 12 }}>
        <div style={{ flex: '1 1 280px', minWidth: 0 }}>
          <h1 className="page-title" style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
            <TrendingUp size={22} style={{ color: 'var(--color-accent-blue)', flexShrink: 0 }} />
            Swing Screener
          </h1>
          <p className="page-subtitle">
            Multi-factor BUY, SELL, and HOLD setups with entry, target tiers, and risk levels.
          </p>
        </div>

        <div className="mobile-w-100" style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          {activeCategory === 'EQUITY' && (
          <select
            className="input"
            value={sector}
            onChange={(e) => {
              const nextSec = e.target.value
              setSector(nextSec)
              if (nextSec === 'ALL_INDIA_HIGH_PROFIT' || nextSec === 'ALL_INDIA_STRICT_PRETRIGGER') {
                if (topCap === 0) setTopCap(50)
              } else {
                setBelowBestBuyOnly(false)
                setTopCap(0)
              }
            }}
            style={{ flex: '1 1 170px', minWidth: 0, fontWeight: 500, padding: '7px 10px' }}
          >
            {SECTOR_OPTIONS.map(opt => (
              <option key={opt.id} value={opt.id}>{opt.label}</option>
            ))}
          </select>
          )}

          <button
            onClick={() => activeCategory === 'EQUITY' ? fetchScreener(true) : loadCategoryScanner(activeCategory)}
            disabled={activeCategory === 'EQUITY' ? (refreshing || loading || scanProgress !== null) : loadingCategory}
            className="btn btn-secondary"
            style={{ gap: 6 }}
            title="Scan selected category"
          >
            <RefreshCw size={14} className={(refreshing || loadingCategory || scanProgress !== null) ? 'spin' : ''} />
            <span>
              {activeCategory !== 'EQUITY'
                ? (loadingCategory ? 'Scanning...' : `Scan ${activeCategory}`)
                : ((refreshing || scanProgress !== null)
                  ? (scanProgress !== null ? `Scanning ${scanProgress}%` : 'Scanning...')
                  : 'Run Scan')}
            </span>
          </button>

          {isAdmin && (
            <button
              onClick={handleSyncAudit}
              disabled={syncingAudit}
              className="btn btn-secondary"
              style={{ gap: 6, color: '#10b981', borderColor: 'rgba(16, 185, 129, 0.35)' }}
              title="Update cycle close prices & P&L"
            >
              <RefreshCw size={14} className={syncingAudit ? 'spin' : ''} />
              <span>{syncingAudit ? 'Syncing…' : 'Sync Prices'}</span>
            </button>
          )}

          <button
            onClick={handleDownloadLatestExcel}
            disabled={downloadingExcel}
            className="btn btn-secondary"
            style={{ gap: 6, color: 'var(--color-accent-blue)' }}
            title="Download current 11-day audit Excel workbook"
          >
            <Download size={14} className={downloadingExcel ? 'spin' : ''} />
            <span>{downloadingExcel ? 'Exporting…' : 'Export Excel'}</span>
          </button>

          <button
            onClick={handleOpenArchives}
            className="btn btn-ghost"
            style={{ gap: 6 }}
            title="View past 11-day audit cycle reports"
          >
            <History size={14} />
            <span>Archives{archiveFiles.length > 0 ? ` (${archiveFiles.length})` : ''}</span>
          </button>
        </div>
      </div>

      {/* Category Switcher Bar: Equity | Intraday | Futures | Options */}
      <div className="mobile-scroll-tabs" style={{ display: 'flex', gap: 8, marginBottom: 14, paddingBottom: 2 }}>
        {([
          { id: 'EQUITY', label: 'Equity Swing', Icon: TrendingUp },
          { id: 'INTRADAY', label: 'Intraday', Icon: Sparkles },
          { id: 'FUTURES', label: 'Futures OI', Icon: Activity },
          { id: 'OPTIONS', label: 'Options CE / PE', Icon: ShieldCheck },
        ] as const).map(({ id, label, Icon }) => {
          const active = activeCategory === id
          return (
            <button
              key={id}
              type="button"
              onClick={() => setActiveCategory(id)}
              className={`btn ${active ? 'btn-primary' : 'btn-secondary'} no-shrink`}
              style={{ gap: 6, fontSize: 12.5, padding: '7px 14px', whiteSpace: 'nowrap' }}
            >
              <Icon size={14} />
              <span>{label}</span>
            </button>
          )
        })}
      </div>

      {activeCategory !== 'EQUITY' && (
        <div style={{ marginBottom: 24 }}>
          {loadingCategory ? (
            <div className="card" style={{ textAlign: 'center', padding: '48px 20px' }}>
              <RefreshCw size={28} className="spin" style={{ color: 'var(--color-accent-blue)', marginBottom: 12 }} />
              <div style={{ fontSize: 15, fontWeight: 600 }}>Evaluating {activeCategory} Models...</div>
            </div>
          ) : !categoryPayload || !categoryPayload.items?.length ? (
            <div className="card" style={{ textAlign: 'center', padding: '40px 20px' }}>
              <AlertCircle size={28} style={{ color: 'var(--color-neutral)', marginBottom: 8 }} />
              <div style={{ fontSize: 15, fontWeight: 600 }}>No {activeCategory} signals available right now</div>
              <button type="button" onClick={() => loadCategoryScanner(activeCategory)} className="btn btn-secondary" style={{ marginTop: 12 }}>
                Refresh {activeCategory}
              </button>
            </div>
          ) : (
            <>
              {activeCategory === 'INTRADAY' && categoryPayload.session_mode === 'NEXT_SESSION_PREP' && (
                <div className="card" style={{ marginBottom: 12, padding: '9px 14px', borderLeft: '3px solid var(--color-accent-blue)', fontSize: 12.5, color: 'var(--color-text-secondary)' }}>
                  Market closed — setups below are prepared from latest closing 15m structure for tomorrow&apos;s session (09:30–14:15 IST).
                </div>
              )}
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(min(100%, 310px), 1fr))', gap: 14 }}>
                {categoryPayload.items.map((item: any) => {
                  const act = item.verdict || item.action || 'HOLD'
                  const isBull = act === 'BUY' || act === 'CALL_CE'
                  const isBear = act === 'SELL' || act === 'PUT_PE'
                  const accent = isBull ? 'var(--color-bullish)' : isBear ? 'var(--color-bearish)' : 'var(--color-neutral)'
                  return (
                    <div key={item.symbol} className="card" style={{ borderTop: `3px solid ${accent}`, padding: 14, display: 'flex', flexDirection: 'column', gap: 10 }}>
                      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8 }}>
                        <div style={{ minWidth: 0 }}>
                          <div className="mono" style={{ fontSize: 15, fontWeight: 700 }}>{String(item.symbol).replace('.NS', '')}</div>
                          <div style={{ fontSize: 11, color: 'var(--color-text-muted)' }}>
                            {item.behavioral_regime || item.sub_category} · {item.active_model || item.model_used || (item.models_used || [])[0]}
                          </div>
                        </div>
                        <span className={`badge ${isBull ? 'badge-buy' : isBear ? 'badge-sell' : 'badge-hold'}`}>{act}</span>
                      </div>

                      {activeCategory === 'INTRADAY' && item.trade_plan && (
                        <>
                          <div className="mono" style={{ display: 'grid', gridTemplateColumns: 'repeat(3, minmax(0, 1fr))', gap: 8, fontSize: 12, background: 'var(--color-bg-secondary)', padding: 10, borderRadius: 8 }}>
                            <div><div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>Entry</div><div>₹{item.trade_plan.entry_price}</div></div>
                            <div><div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>T1 / T2</div><div style={{ color: 'var(--color-bullish)' }}>₹{item.trade_plan.target_1} / ₹{item.trade_plan.target_2}</div></div>
                            <div><div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>Stop</div><div style={{ color: 'var(--color-bearish)' }}>₹{item.trade_plan.stop_loss}</div></div>
                          </div>
                          {item.watch_note && <div style={{ fontSize: 11, color: 'var(--color-text-muted)' }}>{item.watch_note}</div>}
                        </>
                      )}

                      {activeCategory === 'FUTURES' && item.contract_metrics && item.risk_advisor && (
                        <div className="mono" style={{ display: 'grid', gridTemplateColumns: 'repeat(2, minmax(0, 1fr))', gap: 8, fontSize: 12, background: 'var(--color-bg-secondary)', padding: 10, borderRadius: 8 }}>
                          <div><div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>{item.contract_metrics.oi_change_pct ? 'OI Quadrant' : 'Inst. Flow'}</div><div>{item.contract_metrics.oi_change_pct ? item.contract_metrics.oi_quadrant : (item.contract_metrics.flow_label || item.contract_metrics.oi_quadrant)}</div></div>
                          <div>
                            <div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>CoC / vs T-Bill</div>
                            <div>
                              {item.contract_metrics.cost_of_carry_annual_pct}%
                              {item.contract_metrics.cost_of_carry_vs_tbill_pct !== undefined ? ` (${item.contract_metrics.cost_of_carry_vs_tbill_pct >= 0 ? '+' : ''}${item.contract_metrics.cost_of_carry_vs_tbill_pct}%)` : ''}
                            </div>
                          </div>
                          <div><div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>Basis / Rollover</div><div style={{ fontSize: 11 }}>{item.contract_metrics.basis_regime || 'FAIR'} · {item.contract_metrics.rollover_signal || 'NORMAL'}</div></div>
                          <div><div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>3D OI / Intensity</div><div>{item.contract_metrics.oi_3d_pct ?? 0}% · {item.contract_metrics.oi_intensity_ratio ?? 1}x</div></div>
                          <div><div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>Est. Margin</div><div>₹{Number(item.risk_advisor.estimated_margin_inr || 0).toLocaleString('en-IN')}</div></div>
                          <div><div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>MTM Reserve</div><div>₹{Number(item.risk_advisor.recommended_mtm_buffer_inr || 0).toLocaleString('en-IN')}</div></div>
                        </div>
                      )}

                    {activeCategory === 'OPTIONS' && item.strategy && (
                      <div className="mono" style={{ display: 'grid', gridTemplateColumns: 'repeat(2, minmax(0, 1fr))', gap: 8, fontSize: 12, background: 'var(--color-bg-secondary)', padding: 10, borderRadius: 8 }}>
                        <div><div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>PoP Net Theta</div><div>{item.pop_net_theta_pct}%</div></div>
                        <div><div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>Strategy</div><div style={{ fontSize: 11 }}>{item.strategy.name}</div></div>
                        <div><div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>Net Max Profit</div><div style={{ color: 'var(--color-bullish)' }}>₹{Number(item.strategy.net_max_profit_per_lot_inr || 0).toLocaleString('en-IN')}</div></div>
                        <div><div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>Net Max Risk</div><div style={{ color: 'var(--color-bearish)' }}>₹{Number(item.strategy.net_max_loss_per_lot_inr || 0).toLocaleString('en-IN')}</div></div>
                      </div>
                    )}

                    <div style={{ display: 'flex', gap: 8, marginTop: 'auto' }}>
                      <button type="button" onClick={() => navigate('/chart', { state: { symbol: item.symbol } })} className="btn btn-ghost" style={{ flex: 1, fontSize: 12 }}>
                        <ExternalLink size={13} /> Chart
                      </button>
                      {activeCategory === 'OPTIONS' && (
                        <button type="button" onClick={() => navigate('/options', { state: { symbol: item.symbol } })} className="btn btn-secondary" style={{ flex: 1, fontSize: 12 }}>
                          Chain
                        </button>
                      )}
                    </div>
                  </div>
                )
              })}
              </div>
            </>
          )}
        </div>
      )}

      {activeCategory === 'EQUITY' && (
      <>

      {(data?.macro_regime || data?.summary?.macro_regime) && (() => {
        const activeMacro = data?.quant_regime || data?.summary?.quant_regime || data?.macro_regime || data?.summary?.macro_regime || ''
        const universeTotal = data?.summary?.sector_universe_total ?? data?.summary?.total_scanned ?? 0
        const stage2Cnt = data?.summary?.stage2_shortlisted ?? data?.summary?.total_scanned ?? 0
        const rawBuys = data?.summary?.raw_buy_candidates ?? data?.summary?.buy_count ?? 0
        const finalCap = data?.summary?.buy_shortlist_cap ?? 5
        const vetoEntries = Object.entries(data?.summary?.veto_breakdown || {}).filter(([, c]) => c > 0).slice(0, 5)
        return (
          <div
            className="card"
            style={{
              marginBottom: 12,
              padding: '9px 14px',
              borderLeft: `3px solid ${String(activeMacro).includes('BEAR') || String(activeMacro).includes('CRASH') ? 'var(--color-bearish)' : String(activeMacro).includes('BULL') ? 'var(--color-bullish)' : 'var(--color-neutral)'}`,
              display: 'flex',
              justifyContent: 'space-between',
              alignItems: 'center',
              flexWrap: 'wrap',
              gap: 8,
              fontSize: 12,
            }}
          >
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
              <span style={{ fontWeight: 700, color: 'var(--color-text-primary)' }}>Macro Gate:</span>
              <span className="mono" style={{ fontWeight: 700, padding: '2px 8px', borderRadius: 6, background: 'var(--color-bg-secondary)', border: '1px solid var(--color-border)' }}>
                {activeMacro}
              </span>
              <span style={{ color: 'var(--color-text-muted)' }}>
                Funnel: <strong className="mono" style={{ color: 'var(--color-text-primary)' }}>{universeTotal}</strong> → Stage-2 <strong className="mono" style={{ color: 'var(--color-text-primary)' }}>{stage2Cnt}</strong> → Qualified <strong className="mono" style={{ color: 'var(--color-text-primary)' }}>{rawBuys}</strong> → Top <strong className="mono" style={{ color: 'var(--color-bullish)' }}>{data?.summary?.buy_count ?? 0}/{finalCap}</strong>
              </span>
            </div>
            {vetoEntries.length > 0 && (
              <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                <span style={{ color: 'var(--color-text-muted)', fontSize: 11 }}>Vetoed:</span>
                {vetoEntries.map(([k, cnt]) => (
                  <span
                    key={k}
                    className="mono"
                    style={{
                      fontSize: 11,
                      padding: '1px 6px',
                      borderRadius: 5,
                      background: 'var(--color-bg-secondary)',
                      border: '1px solid var(--color-border)',
                      color: 'var(--color-text-secondary)',
                    }}
                  >
                    {VETO_BUCKET_LABELS[k] || k}: {cnt}
                  </span>
                ))}
              </div>
            )}
          </div>
        )
      })()}

      {/* Live Scan Progress Strip (shows real-time worker stage, stock counter & elapsed timer) */}
      {scanProgress !== null && (
        <div
          className="card"
          role="status"
          aria-live="polite"
          style={{
            marginBottom: 12,
            padding: '10px 14px',
            display: 'flex',
            flexDirection: 'column',
            gap: 6,
            borderColor: 'rgba(59, 130, 246, 0.35)',
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10, flexWrap: 'wrap', fontSize: 12 }}>
            <span style={{ color: 'var(--color-text-primary)', fontWeight: 600 }}>
              {scanMeta.stage || 'Scanning sector'}
            </span>
            <span className="mono" style={{ color: 'var(--color-text-secondary)' }}>
              {typeof scanMeta.total === 'number' && scanMeta.total > 0
                ? `${scanMeta.completed ?? 0}/${scanMeta.total} symbols · `
                : ''}
              {scanProgress}%
              {typeof scanMeta.elapsedSec === 'number' && scanMeta.elapsedSec > 0 ? ` · ${scanMeta.elapsedSec}s` : ''}
            </span>
          </div>
          <div style={{ width: '100%', height: 5, borderRadius: 999, background: 'var(--color-bg-secondary)', overflow: 'hidden' }}>
            <div
              style={{
                width: `${Math.max(5, Math.min(100, scanProgress))}%`,
                height: '100%',
                background: 'var(--color-accent-blue)',
                borderRadius: 999,
                transition: 'width 250ms ease',
              }}
            />
          </div>
        </div>
      )}

      {/* Active Audit Cycle Summary Bar */}
      {cycleData && (
        <div className="card" style={{
          marginBottom: 14,
          padding: '12px 16px',
          borderLeft: '3px solid var(--color-accent-blue)',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          flexWrap: 'wrap',
          gap: 10
        }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap', fontSize: 12.5 }}>
            <span style={{
              background: 'rgba(59, 130, 246, 0.14)',
              color: 'var(--color-accent-blue)',
              padding: '3px 8px',
              borderRadius: 6,
              fontWeight: 700,
              fontSize: 11,
              textTransform: 'uppercase'
            }}>
              Cycle #{cycleData.cycle_number} · {cycleData.status}
            </span>
            <span style={{ color: 'var(--color-text-primary)', fontWeight: 600 }}>
              {cycleData.from_date} – {cycleData.to_date}
            </span>
            <span style={{ color: 'var(--color-text-muted)' }}>
              Tracked <strong className="mono" style={{ color: 'var(--color-text-primary)' }}>{cycleData.total_trades || 0}</strong>
              {cycleData.closed_trades !== undefined && ` · ${cycleData.closed_trades} closed / ${cycleData.in_progress_trades ?? 0} open`}
            </span>
            <span style={{ color: 'var(--color-text-muted)' }}>
              Win <strong className="mono" style={{ color: (cycleData.win_rate || 0) >= 50 ? 'var(--color-bullish)' : 'var(--color-neutral)' }}>{cycleData.win_rate || 0}%</strong>
              {cycleData.profit_factor !== undefined && (
                <> · PF <strong className="mono">{cycleData.profit_factor}x</strong></>
              )}
            </span>
            <span style={{ color: 'var(--color-text-muted)' }}>
              Gross P&amp;L <strong className="mono" style={{ color: (cycleData.total_pnl_rupees || 0) >= 0 ? 'var(--color-bullish)' : 'var(--color-bearish)' }}>₹{(cycleData.total_pnl_rupees || 0).toLocaleString('en-IN')}</strong>
              {cycleData.user_executed_trades > 0 && (
                <> · My Buys <strong className="mono">{cycleData.user_executed_trades}</strong></>
              )}
            </span>
          </div>

          {isAdmin && (
            <button
              onClick={handleRolloverCycle}
              disabled={rollingOver}
              className="btn btn-secondary"
              style={{
                gap: 6,
                fontSize: 12,
                padding: '6px 12px',
                borderColor: 'rgba(16, 185, 129, 0.35)',
                color: '#10b981',
              }}
              title="Finalize current cycle and start the next 11-day cycle"
            >
              <RefreshCw size={13} className={rollingOver ? 'spin' : ''} />
              <span>{rollingOver ? 'Rolling Over…' : `Start Cycle #${(cycleData?.cycle_number || 1) + 1}`}</span>
            </button>
          )}
        </div>
      )}

      {/* Institutional Summary Strip */}
      {data && data.summary && (
        <div className="responsive-grid-summary" style={{ marginBottom: 16 }}>
          <div
            className="card"
            style={{
              padding: '12px 14px',
              borderLeft: '3px solid var(--color-bullish)',
              cursor: 'pointer',
              background: activeTab === 'BUY' ? 'var(--color-bullish-dim)' : undefined
            }}
            onClick={() => handleSelectTab('BUY')}
          >
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 4 }}>
              <span style={{ fontSize: 12, color: 'var(--color-bullish)', fontWeight: 700, display: 'flex', alignItems: 'center', gap: 5 }}>
                <TrendingUp size={14} /> BUY
              </span>
              <span className="badge badge-buy">{data.summary.buy_count} {data.summary.buy_count === 1 ? 'Stock' : 'Stocks'}</span>
            </div>
            <div className="mono" style={{ fontSize: 21, fontWeight: 700, color: 'var(--color-bullish)' }}>
              +{data.summary.avg_buy_gain_pct}% <span style={{ fontSize: 11.5, fontWeight: 400, color: 'var(--color-text-muted)' }}>Avg Target</span>
            </div>
            <div style={{ fontSize: 11.5, color: 'var(--color-text-muted)', marginTop: 2 }}>
              Avg R:R <strong>{data.summary.avg_buy_rr}:1</strong> · Top <strong>{data.summary.top_buy_pick || '—'}</strong>
            </div>
          </div>

          <div
            className="card"
            style={{
              padding: '12px 14px',
              borderLeft: '3px solid var(--color-bearish)',
              cursor: 'pointer',
              background: activeTab === 'SELL' ? 'var(--color-bearish-dim)' : undefined
            }}
            onClick={() => handleSelectTab('SELL')}
          >
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 4 }}>
              <span style={{ fontSize: 12, color: 'var(--color-bearish)', fontWeight: 700, display: 'flex', alignItems: 'center', gap: 5 }}>
                <TrendingDown size={14} /> SELL / SHORT
              </span>
              <span className="badge badge-sell">{data.summary.sell_count} {data.summary.sell_count === 1 ? 'Stock' : 'Stocks'}</span>
            </div>
            <div className="mono" style={{ fontSize: 21, fontWeight: 700, color: 'var(--color-bearish)' }}>
              -{data.summary.avg_sell_drop_pct}% <span style={{ fontSize: 11.5, fontWeight: 400, color: 'var(--color-text-muted)' }}>Avg Drop</span>
            </div>
            <div style={{ fontSize: 11.5, color: 'var(--color-text-muted)', marginTop: 2 }}>
              Top <strong>{data.summary.top_sell_pick || '—'}</strong>
            </div>
          </div>

          <div
            className="card"
            style={{
              padding: '12px 14px',
              borderLeft: '3px solid var(--color-neutral)',
              cursor: 'pointer',
              background: activeTab === 'HOLD' ? 'var(--color-neutral-dim)' : undefined
            }}
            onClick={() => handleSelectTab('HOLD')}
          >
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 4 }}>
              <span style={{ fontSize: 12, color: 'var(--color-neutral)', fontWeight: 700, display: 'flex', alignItems: 'center', gap: 5 }}>
                <Minus size={14} /> HOLD
              </span>
              <span className="badge badge-hold">{data.summary.hold_count} {data.summary.hold_count === 1 ? 'Stock' : 'Stocks'}</span>
            </div>
            <div style={{ fontSize: 18, fontWeight: 700, color: 'var(--color-neutral)', marginTop: 2 }}>
              Consolidation
            </div>
            <div style={{ fontSize: 11.5, color: 'var(--color-text-muted)', marginTop: 2 }}>
              Neutral trading range
            </div>
          </div>

          <div className="card" style={{ padding: '12px 14px' }}>
            <div style={{ fontSize: 12, color: 'var(--color-text-muted)', fontWeight: 700, marginBottom: 8, display: 'flex', justifyContent: 'space-between' }}>
              <span>BREADTH</span>
              <span className="mono">{data.summary.valid_results} / {data.summary.total_scanned}</span>
            </div>
            <div style={{ height: 8, background: 'var(--color-bg-secondary)', borderRadius: 4, overflow: 'hidden', display: 'flex', marginBottom: 10 }}>
              <div style={{ width: `${(data.summary.buy_count / (data.summary.valid_results || 1)) * 100}%`, background: 'var(--color-bullish)' }} />
              <div style={{ width: `${(data.summary.hold_count / (data.summary.valid_results || 1)) * 100}%`, background: 'var(--color-neutral)' }} />
              <div style={{ width: `${(data.summary.sell_count / (data.summary.valid_results || 1)) * 100}%`, background: 'var(--color-bearish)' }} />
            </div>
            <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 11.5, color: 'var(--color-text-secondary)' }}>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                <span style={{ width: 7, height: 7, borderRadius: '50%', background: 'var(--color-bullish)' }} /> {data.summary.buy_count} Buy
              </span>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                <span style={{ width: 7, height: 7, borderRadius: '50%', background: 'var(--color-neutral)' }} /> {data.summary.hold_count} Hold
              </span>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                <span style={{ width: 7, height: 7, borderRadius: '50%', background: 'var(--color-bearish)' }} /> {data.summary.sell_count} Sell
              </span>
            </div>
          </div>
        </div>
      )}

      {/* Tabs & View Controls */}
      <div className="card" style={{ marginBottom: 16, padding: '10px 14px' }}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 10 }}>
          <div className="mobile-scroll-tabs" style={{ display: 'flex', gap: 6, maxWidth: '100%' }}>
            <button
              onClick={() => handleSelectTab('BUY')}
              className={`btn ${activeTab === 'BUY' ? 'btn-primary' : 'btn-ghost'} no-shrink`}
              style={{ fontSize: 12.5, padding: '6px 12px', whiteSpace: 'nowrap' }}
            >
              <TrendingUp size={14} /> BUY ({data?.summary?.buy_count ?? 0})
            </button>
            <button
              onClick={() => handleSelectTab('SELL')}
              className={`btn ${activeTab === 'SELL' ? 'btn-primary' : 'btn-ghost'} no-shrink`}
              style={{ fontSize: 12.5, padding: '6px 12px', whiteSpace: 'nowrap' }}
            >
              <TrendingDown size={14} /> SELL ({data?.summary?.sell_count ?? 0})
            </button>
            <button
              onClick={() => handleSelectTab('HOLD')}
              className={`btn ${activeTab === 'HOLD' ? 'btn-primary' : 'btn-ghost'} no-shrink`}
              style={{ fontSize: 12.5, padding: '6px 12px', whiteSpace: 'nowrap' }}
            >
              <Minus size={14} /> HOLD ({data?.summary?.hold_count ?? 0})
            </button>
            <button
              onClick={() => handleSelectTab('ALL')}
              className={`btn ${activeTab === 'ALL' ? 'btn-primary' : 'btn-ghost'} no-shrink`}
              style={{ fontSize: 12.5, padding: '6px 12px', whiteSpace: 'nowrap' }}
            >
              <Layers size={14} /> All ({data?.summary?.valid_results ?? 0})
            </button>
          </div>

          <div className="mobile-w-100" style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
            <div style={{ position: 'relative', flex: '1 1 140px', minWidth: 0 }}>
              <Search size={14} style={{ position: 'absolute', left: 10, top: 10, color: 'var(--color-text-muted)' }} />
              <input
                type="text"
                placeholder="Search symbol..."
                className="input"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                style={{ paddingLeft: 30, height: 34, fontSize: 12.5, width: '100%' }}
              />
            </div>

            <select
              className="input"
              value={minScore}
              onChange={(e) => setMinScore(Number(e.target.value))}
              style={{ flex: '1 1 115px', minWidth: 0, height: 34, fontSize: 12.5, padding: '6px 10px' }}
            >
              <option value={0}>Score: All</option>
              <option value={50}>Score &gt; 50</option>
              <option value={60}>Score &gt; 60</option>
              <option value={70}>Score &gt; 70</option>
            </select>

            <select
              className="input"
              value={topCap}
              onChange={(e) => setTopCap(Number(e.target.value))}
              style={{ flex: '1 1 95px', minWidth: 0, height: 34, fontSize: 12.5, padding: '6px 10px' }}
              title="Limit displayed setups to Top 25 or Top 50 performers"
            >
              <option value={0}>Show: All</option>
              <option value={25}>Top 25</option>
              <option value={50}>Top 50</option>
            </select>

            <button
              type="button"
              onClick={() => setBelowBestBuyOnly(v => !v)}
              className={`btn ${belowBestBuyOnly ? 'btn-primary' : 'btn-ghost'} no-shrink`}
              style={{
                height: 34,
                fontSize: 12,
                padding: '0 10px',
                border: '1px solid var(--color-border)',
                background: belowBestBuyOnly ? 'var(--color-bullish)' : 'var(--color-bg-secondary)',
                color: belowBestBuyOnly ? '#fff' : 'var(--color-text-secondary)',
                whiteSpace: 'nowrap',
              }}
              title="Show only setups where Current Price (CMP) is at or below Best Buy Price"
            >
              CMP &le; Best Buy
            </button>

            <div style={{ display: 'flex', background: 'var(--color-bg-secondary)', border: '1px solid var(--color-border)', borderRadius: 6, padding: 2, flexShrink: 0 }}>
              <button
                onClick={() => setViewMode('cards')}
                className="btn btn-ghost"
                style={{ border: 'none', padding: '4px 8px', minHeight: 28, background: viewMode === 'cards' ? 'var(--color-bg-card-hover)' : 'transparent' }}
                title="Card View"
              >
                <LayoutGrid size={14} />
              </button>
              <button
                onClick={() => setViewMode('table')}
                className="btn btn-ghost"
                style={{ border: 'none', padding: '4px 8px', minHeight: 28, background: viewMode === 'table' ? 'var(--color-bg-card-hover)' : 'transparent' }}
                title="Table View"
              >
                <List size={14} />
              </button>
            </div>
          </div>
        </div>
      </div>

      {/* Loading State */}
      {loading && (
        <div style={{ textAlign: 'center', padding: '60px 20px' }}>
          <RefreshCw size={36} className="spin" style={{ color: 'var(--color-accent-blue)', marginBottom: 16 }} />
          <div style={{ fontSize: 18, fontWeight: 600 }}>Screening Market Stocks...</div>
          <p style={{ color: 'var(--color-text-muted)', fontSize: 14 }}>
            Evaluating Multi-Timeframe Technicals, Corporate Balance Sheets, and Real-Time Sentiment...
          </p>
        </div>
      )}

      {/* Empty State */}
      {!loading && displayedStocks.length === 0 && (
        <div className="card" style={{ textAlign: 'center', padding: '50px 20px' }}>
          <AlertCircle size={36} style={{ color: '#f59e0b', marginBottom: 12, margin: '0 auto' }} />
          <div style={{ fontSize: 16, fontWeight: 600, marginBottom: 6 }}>
            {activeTab === 'BUY' && (data?.summary as any)?.zero_stock_reason
              ? '0 Qualified Profit Setups Today — Capital Preserved'
              : 'No stocks match the current filter'}
          </div>
          <p style={{ color: 'var(--color-text-muted)', fontSize: 13, maxWidth: 520, margin: '0 auto 16px' }}>
            {activeTab === 'BUY' && (data?.summary as any)?.zero_stock_reason
              ? String((data?.summary as any).zero_stock_reason)
              : (
                <>
                  No stocks found in category <strong>{activeTab}</strong> for {sector} with current search or score thresholds.
                </>
              )}
          </p>
          <button onClick={() => { setSearchQuery(''); setMinScore(0); setActiveTab('ALL') }} className="btn btn-secondary">
            Reset Filters
          </button>
        </div>
      )}

      {/* CARDS VIEW */}
      {!loading && viewMode === 'cards' && displayedStocks.length > 0 && (
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(min(100%, 310px), 1fr))', gap: 14 }}>
          {displayedStocks.map((stock) => {
            const isBuy = stock.action === 'BUY'
            const isSell = stock.action === 'SELL'
            const isHold = stock.action === 'HOLD'
            const plan = stock.trade_plan
            const isExpanded = Boolean(expandedCards[stock.symbol])
            const ltpVal = plan ? (plan.current_price || plan.cmp || plan.entry_price) : 0
            const bestBuyVal = plan ? (plan.best_buy_price || plan.optimal_entry_price || plan.entry_price) : 0

            return (
              <div
                key={stock.symbol}
                className="card"
                style={{
                  display: 'flex',
                  flexDirection: 'column',
                  borderTop: `3px solid ${isBuy ? 'var(--color-bullish)' : isSell ? 'var(--color-bearish)' : 'var(--color-neutral)'}`,
                  padding: '14px',
                  width: '100%',
                  boxSizing: 'border-box'
                }}
              >
                {/* Header */}
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', marginBottom: 10, gap: 8 }}>
                  <div style={{ minWidth: 0, flex: 1 }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                      <span
                        onClick={() => navigate('/chart', { state: { symbol: stock.symbol } })}
                        style={{ fontSize: 16, fontWeight: 700, color: 'var(--color-text-primary)', cursor: 'pointer' }}
                      >
                        {stock.symbol.replace(/\.(NS|BO)$/i, '')}
                      </span>
                      {stock.symbol.toUpperCase().endsWith('.BO') && (
                        <span style={{ fontSize: 9.5, background: 'var(--color-bg-secondary)', border: '1px solid var(--color-border)', color: 'var(--color-text-muted)', padding: '1px 5px', borderRadius: 4, fontWeight: 700 }}>
                          BSE
                        </span>
                      )}
                      <span className={`badge ${isBuy ? 'badge-buy' : isSell ? 'badge-sell' : 'badge-hold'}`} style={{ fontSize: 11, padding: '2px 8px' }}>
                        {stock.action}
                      </span>
                      {stock.cap_segment && (
                        <span style={{ fontSize: 10, background: 'var(--color-bg-secondary)', border: '1px solid var(--color-border)', color: 'var(--color-text-muted)', padding: '1px 6px', borderRadius: 4, fontWeight: 600 }}>
                          {stock.cap_segment.replace('_', ' ')}
                        </span>
                      )}
                      {stock.market_defense_active && (
                        <span style={{ fontSize: 10, background: 'var(--color-bearish-dim)', color: 'var(--color-bearish)', padding: '1px 6px', borderRadius: 4, fontWeight: 700 }}>
                          DEFENSIVE
                        </span>
                      )}
                      {(stock.is_below_best_buy || (ltpVal > 0 && bestBuyVal > 0 && ltpVal <= bestBuyVal)) && (
                        <span style={{ fontSize: 10, background: 'var(--color-bullish-dim)', color: 'var(--color-bullish)', padding: '1px 6px', borderRadius: 4, fontWeight: 700 }}>
                          AT / BELOW BEST BUY
                        </span>
                      )}
                      {!(stock.is_below_best_buy || (ltpVal > 0 && bestBuyVal > 0 && ltpVal <= bestBuyVal)) && stock.entry_timing_status === 'PRE_BUY_APPROACHING' && (
                        <span style={{ fontSize: 10, background: 'rgba(59, 130, 246, 0.14)', color: 'var(--color-accent-blue)', padding: '1px 6px', borderRadius: 4, fontWeight: 700 }}>
                          APPROACHING BEST BUY
                        </span>
                      )}
                      {stock.corporate_action?.badges && stock.corporate_action.badges.length > 0 && (
                        <span
                          title={stock.corporate_action.risk_note || stock.corporate_action.badges.join(' | ')}
                          style={{ fontSize: 10, background: 'rgba(59, 130, 246, 0.14)', color: 'var(--color-accent-blue)', padding: '1px 6px', borderRadius: 4, fontWeight: 700 }}
                        >
                          {stock.corporate_action.badges[0]}
                        </span>
                      )}
                    </div>
                    <div style={{ fontSize: 11.5, color: 'var(--color-text-muted)', marginTop: 2, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                      {stock.name}
                    </div>
                  </div>

                  <div style={{ textAlign: 'right', flexShrink: 0 }}>
                    <div className="mono" style={{ fontSize: 17, fontWeight: 700, color: isBuy ? 'var(--color-bullish)' : isSell ? 'var(--color-bearish)' : 'var(--color-neutral)' }}>
                      {stock.total_score.toFixed(1)}
                    </div>
                    <div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>Score</div>
                  </div>
                </div>

                {/* Compact Factor Breakdown */}
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', padding: '5px 8px', background: 'var(--color-bg-secondary)', borderRadius: 6, marginBottom: 8, fontSize: 11, color: 'var(--color-text-muted)' }}>
                  <span>Tech <strong className="mono" style={{ color: 'var(--color-text-primary)' }}>{stock.scores.technical.toFixed(0)}</strong></span>
                  <span>Fund <strong className="mono" style={{ color: 'var(--color-text-primary)' }}>{stock.scores.fundamental.toFixed(0)}</strong></span>
                  <span>Sent <strong className="mono" style={{ color: 'var(--color-text-primary)' }}>{stock.scores.sentiment.toFixed(0)}</strong></span>
                  {stock.is_fast_growth && <span style={{ color: '#eab308', fontWeight: 700 }}>Momentum</span>}
                </div>
                {stock.qualitative_summary && stock.qualitative_summary.length > 0 && (
                  <div style={{ display: 'flex', flexWrap: 'wrap', gap: 4, marginBottom: 8 }}>
                    {stock.qualitative_summary.slice(0, 3).map((note, nIdx) => (
                      <span
                        key={nIdx}
                        style={{
                          fontSize: 10,
                          color: 'var(--color-text-secondary)',
                          background: 'var(--color-bg-secondary)',
                          border: '1px solid var(--color-border)',
                          borderRadius: 4,
                          padding: '1px 6px',
                        }}
                      >
                        {note}
                      </span>
                    ))}
                  </div>
                )}

                {/* Trade Setup Metrics */}
                {plan ? (
                  <div style={{ background: 'var(--color-bg-secondary)', borderRadius: 8, padding: '10px', marginBottom: 12 }}>
                    <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, minmax(0, 1fr))', gap: 6, marginBottom: 8 }}>
                      <div style={{ minWidth: 0 }}>
                        <div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>Best Entry</div>
                        <div className="mono" style={{ fontSize: 13.5, fontWeight: 700, color: 'var(--color-accent-blue)' }}>
                          ₹{bestBuyVal.toFixed(2)}
                        </div>
                        <div className="mono" style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>
                          LTP ₹{ltpVal.toFixed(2)}
                        </div>
                      </div>
                      <div style={{ minWidth: 0 }}>
                        <div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>
                          {isHold ? 'Resistance' : 'Target'}
                        </div>
                        <div className="mono" style={{ fontSize: 13.5, fontWeight: 700, color: isSell ? 'var(--color-bearish)' : isHold ? 'var(--color-text-primary)' : 'var(--color-bullish)' }}>
                          ₹{plan.target_price.toFixed(2)}
                        </div>
                        <div className="mono" style={{ fontSize: 10, fontWeight: 600, color: isSell ? 'var(--color-bearish)' : 'var(--color-bullish)' }}>
                          {isSell ? '-' : '+'}{plan.expected_gain_pct.toFixed(1)}%
                        </div>
                      </div>
                      <div style={{ minWidth: 0 }}>
                        <div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>
                          {isHold ? 'Support' : 'Stop Loss'}
                        </div>
                        <div className="mono" style={{ fontSize: 13.5, fontWeight: 700, color: isHold ? 'var(--color-text-primary)' : 'var(--color-bearish)' }}>
                          ₹{plan.stop_loss.toFixed(2)}
                        </div>
                        <div className="mono" style={{ fontSize: 10, fontWeight: 600, color: 'var(--color-bearish)' }}>
                          -{plan.risk_pct.toFixed(1)}%
                        </div>
                      </div>
                    </div>

                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 6, fontSize: 11, color: 'var(--color-text-secondary)', borderTop: '1px solid var(--color-border)', paddingTop: 7 }}>
                      <span>R:R <strong className="mono" style={{ color: plan.reward_to_risk >= 2 ? 'var(--color-bullish)' : 'inherit' }}>{plan.reward_to_risk}:1</strong></span>
                      <span>Hold <strong>{plan.estimated_hold_time}</strong></span>
                      <button
                        type="button"
                        onClick={() => setExpandedCards(prev => ({ ...prev, [stock.symbol]: !prev[stock.symbol] }))}
                        style={{ background: 'none', border: 'none', color: 'var(--color-accent-blue)', fontSize: 11, fontWeight: 600, cursor: 'pointer', padding: 0 }}
                      >
                        {isExpanded ? 'Hide Notes ▴' : 'Setup Notes ▾'}
                      </button>
                    </div>

                    {/* Staged Targets */}
                    {plan.targets && plan.targets.length > 0 && !isHold && (
                      <div style={{ marginTop: 7, paddingTop: 7, borderTop: '1px solid var(--color-border)', display: 'flex', justifyContent: 'space-between', flexWrap: 'wrap', gap: 6, fontSize: 10.5, color: 'var(--color-text-muted)' }}>
                        {plan.targets.map((tgt, i) => (
                          <span key={i} className="mono">
                            T{i+1}: <strong style={{ color: 'var(--color-text-primary)' }}>₹{tgt.price}</strong> (+{tgt.gain_pct}%)
                          </span>
                        ))}
                      </div>
                    )}

                    {/* Concise Veto / Hold Explanation on Card Surface */}
                    {isHold && !isExpanded && plan.entry_advice && (plan.entry_advice.startsWith('Precision Veto') || plan.entry_advice.startsWith('Expectancy Gate')) && (
                      <div style={{ marginTop: 6, paddingTop: 6, borderTop: '1px dashed var(--color-border)', fontSize: 10.5, color: 'var(--color-text-muted)' }}>
                        {extractConciseVetoAdvice(plan.entry_advice)}
                      </div>
                    )}

                    {/* Expandable Strategy Advice & Quant Committee Metrics */}
                    {isExpanded && (plan.entry_zone || plan.entry_advice || stock.expected_value_pct !== undefined) && (
                      <div style={{ marginTop: 8, paddingTop: 8, borderTop: '1px solid var(--color-border)', fontSize: 11, color: 'var(--color-text-muted)', lineHeight: 1.45 }}>
                        {stock.expected_value_pct !== undefined && (
                          <div className="mono" style={{ color: 'var(--color-text-secondary)', marginBottom: 4 }}>
                            Win Prob: {((stock.calibrated_win_prob ?? 0) * 100).toFixed(0)}% | Direct T2 Hit: {((stock.t2_hit_prob_at_best_buy ?? stock.calibrated_win_prob ?? 0) * 100).toFixed(0)}% | Pre-Buy Fill: {((stock.best_buy_reach_prob ?? 0) * 100).toFixed(0)}% | Net EV: {stock.expected_value_pct >= 0 ? '+' : ''}{stock.expected_value_pct.toFixed(2)}% | Size: {(stock.position_size_pct ?? 5).toFixed(1)}%
                            {typeof stock.risk_normalized_capital_inr === 'number' && stock.risk_normalized_capital_inr > 0
                              ? ` | 1% Risk Cap: ₹${Math.round(stock.risk_normalized_capital_inr).toLocaleString('en-IN')}`
                              : ''}
                          </div>
                        )}
                        {plan.entry_zone && <div><strong style={{ color: 'var(--color-text-secondary)' }}>Zone:</strong> {plan.entry_zone}</div>}
                        {plan.entry_advice && <div style={{ marginTop: 2 }}>{plan.entry_advice}</div>}
                        {stock.professional_advisory && (() => {
                          const advLabels = formatAdvisoryLabels(stock.professional_advisory)
                          return (
                            <div style={{ marginTop: 6, paddingTop: 6, borderTop: '1px dashed var(--color-border)', display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 140px), 1fr))', gap: 4 }}>
                              <span><strong>CA:</strong> {advLabels.ca}</span>
                              <span><strong>CFA:</strong> {advLabels.cfa}</span>
                              <span><strong>Risk:</strong> {advLabels.risk}</span>
                              <span><strong>Security:</strong> {advLabels.security}</span>
                            </div>
                          )
                        })()}
                      </div>
                    )}
                  </div>
                ) : (
                  <div style={{ padding: 10, background: 'var(--color-bg-secondary)', borderRadius: 8, marginBottom: 12, fontSize: 12, color: 'var(--color-text-muted)' }}>
                    Insufficient price history for setup calculation.
                  </div>
                )}

                {/* Bottom Actions */}
                <div style={{ marginTop: 'auto', display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                  <button
                    onClick={() => navigate('/chart', { state: { symbol: stock.symbol } })}
                    className="btn btn-ghost"
                    style={{ flex: '1 1 68px', fontSize: 12, padding: '6px 8px', minHeight: 34 }}
                  >
                    <ExternalLink size={13} /> Chart
                  </button>

                  {plan && !isHold && (
                    <>
                      <button
                        onClick={() => handleOpenGttModal(stock)}
                        className="btn btn-secondary"
                        style={{ flex: '1 1 64px', fontSize: 12, padding: '6px 8px', minHeight: 34, borderColor: 'rgba(59, 130, 246, 0.35)', color: 'var(--color-accent-blue)' }}
                      >
                        <Target size={13} /> GTT
                      </button>
                      <button
                        onClick={() => handleOpenOrderModal(stock)}
                        className={`btn ${isBuy ? 'btn-primary' : 'btn-danger'}`}
                        style={{ flex: '1.3 1 80px', fontSize: 12, padding: '6px 10px', minHeight: 34 }}
                      >
                        <Briefcase size={13} /> {stock.action}
                      </button>
                    </>
                  )}

                  {plan && (
                    <button
                      onClick={() => handleQuickAlert(stock)}
                      className="btn btn-ghost"
                      style={{ padding: '6px 9px', minHeight: 34, flex: '0 0 auto' }}
                      title="Create target alert"
                    >
                      <Bell size={13} />
                    </button>
                  )}
                </div>
              </div>
            )
          })}
        </div>
      )}

      {/* TABLE MATRIX VIEW */}
      {!loading && viewMode === 'table' && displayedStocks.length > 0 && (
        <div className="card table-container" style={{ padding: 0 }}>
          <table className="table" style={{ width: '100%', minWidth: 880, fontSize: 13 }}>
            <thead>
              <tr>
                <th>Stock</th>
                <th>Signal</th>
                <th>Score</th>
                <th>LTP</th>
                <th>Best Entry</th>
                <th>Target</th>
                <th>Stop Loss</th>
                <th>R:R</th>
                <th>Hold</th>
                <th>T / F / S</th>
                <th style={{ textAlign: 'right' }}>Actions</th>
              </tr>
            </thead>
            <tbody>
              {displayedStocks.map((stock) => {
                const isBuy = stock.action === 'BUY'
                const isSell = stock.action === 'SELL'
                const plan = stock.trade_plan

                return (
                  <tr key={stock.symbol} style={{ borderBottom: '1px solid var(--color-border)' }}>
                    <td style={{ padding: '12px 16px' }}>
                      <span 
                        onClick={() => navigate('/chart', { state: { symbol: stock.symbol } })} 
                        style={{ fontWeight: 600, color: 'var(--color-text-primary)', cursor: 'pointer' }}
                        title="Open interactive chart"
                      >
                        {stock.symbol.replace('.NS', '')}
                      </span>
                      <div style={{ fontSize: 11, color: 'var(--color-text-muted)' }}>{stock.name}</div>
                    </td>
                    <td style={{ padding: '12px 16px' }}>
                      <span className={`badge ${isBuy ? 'badge-buy' : isSell ? 'badge-sell' : 'badge-hold'}`}>
                        {stock.action}
                      </span>
                    </td>
                    <td style={{ padding: '12px 16px', fontWeight: 600, color: isBuy ? 'var(--color-bullish)' : isSell ? 'var(--color-bearish)' : '#f59e0b' }}>
                      {stock.total_score.toFixed(1)}
                    </td>
                    <td style={{ padding: '12px 16px', fontWeight: 500 }}>
                      ₹{plan ? (plan.current_price || plan.cmp || plan.entry_price).toFixed(2) : '—'}
                    </td>
                    <td style={{ padding: '12px 16px' }}>
                      {plan ? (
                        <div>
                          <div style={{ fontWeight: 600, color: '#38bdf8' }}>
                            ₹{(plan.best_buy_price || plan.optimal_entry_price || plan.entry_price).toFixed(2)}
                          </div>
                          <div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>
                            {plan.breakout_watch_status === 'WATCHING_BREAKOUT' ? 'Watching Breakout' :
                             plan.breakout_watch_status === 'CONFIRMED_BREAKOUT' ? 'Breakout Confirmed' :
                             plan.entry_type === 'PULLBACK_DIP_BUY' || plan.entry_type === 'PULLBACK_DIP' ? 'Dip to 21-EMA' :
                             plan.entry_type === 'BREAKOUT_CONFIRMATION' || plan.entry_type === 'BREAKOUT' ? 'Breakout' :
                             plan.entry_type === 'RALLY_SELL' ? 'Rally Short' :
                             plan.entry_type === 'BREAKDOWN' ? 'Breakdown' : 'Support Base'}
                          </div>
                        </div>
                      ) : (
                        '—'
                      )}
                    </td>
                    <td style={{ padding: '12px 16px', color: isSell ? 'var(--color-bearish)' : (isBuy ? 'var(--color-bullish)' : 'inherit'), fontWeight: 500 }}>
                      {plan ? (
                        <div>
                          <div style={{ fontWeight: 600 }}>₹{plan.target_price.toFixed(2)}</div>
                          <div style={{ fontSize: 10, color: isSell ? 'var(--color-bearish)' : (isBuy ? 'var(--color-bullish)' : 'var(--color-text-muted)') }}>
                            {isSell ? '-' : '+'}{plan.expected_gain_pct.toFixed(1)}% from Best Buy
                          </div>
                          {plan.cmp_gain_pct !== undefined && Math.abs((plan.best_buy_price || plan.entry_price) - (plan.current_price || plan.cmp || 0)) > 0.05 && (
                            <div style={{ fontSize: 9, color: 'var(--color-text-muted)' }}>
                              ({plan.cmp_gain_pct >= 0 ? '+' : ''}{plan.cmp_gain_pct.toFixed(1)}% from CMP)
                            </div>
                          )}
                        </div>
                      ) : (
                        '—'
                      )}
                    </td>
                    <td style={{ padding: '12px 16px', color: isBuy ? 'var(--color-bearish)' : 'inherit', fontWeight: 500 }}>
                      {plan ? `₹${plan.stop_loss.toFixed(2)} (-${plan.risk_pct.toFixed(1)}%)` : '—'}
                    </td>
                    <td style={{ padding: '12px 16px', fontWeight: 600 }}>
                      {plan ? `${plan.reward_to_risk}:1` : '—'}
                    </td>
                    <td style={{ padding: '12px 16px', color: 'var(--color-text-secondary)' }}>
                      {plan ? plan.estimated_hold_time : '—'}
                    </td>
                    <td style={{ padding: '12px 16px', fontSize: 12, color: 'var(--color-text-muted)' }}>
                      {stock.scores.technical.toFixed(0)} / {stock.scores.fundamental.toFixed(0)} / {stock.scores.sentiment.toFixed(0)}
                    </td>
                    <td style={{ padding: '12px 16px', textAlign: 'right' }}>
                      <div style={{ display: 'flex', gap: 6, justifyContent: 'flex-end' }}>
                        <button 
                          onClick={() => navigate('/chart', { state: { symbol: stock.symbol } })} 
                          className="btn btn-ghost" 
                          style={{ padding: '4px 8px', height: 28, cursor: 'pointer' }} 
                          title="Chart"
                        >
                          <ExternalLink size={13} />
                        </button>
                        {plan && stock.action !== 'HOLD' && (
                          <>
                            <button 
                              onClick={() => handleOpenGttModal(stock)}
                              className="btn btn-secondary"
                              style={{ padding: '4px 8px', height: 28, fontSize: 11, borderColor: 'rgba(56, 189, 248, 0.4)', color: '#38bdf8' }}
                              title="Set automated GTT bracket order"
                            >
                              GTT
                            </button>
                            <button 
                              onClick={() => handleOpenOrderModal(stock)}
                              className={`btn ${isBuy ? 'btn-primary' : 'btn-secondary'}`}
                              style={{ padding: '4px 10px', height: 28, fontSize: 11 }}
                              title="Open virtual paper trade order ticket"
                            >
                              Trade
                            </button>
                          </>
                        )}
                        {plan && (
                          <button 
                            onClick={() => handleQuickAlert(stock)}
                            className="btn btn-ghost" 
                            style={{ padding: '4px 8px', height: 28 }}
                            title="Set Target Alert"
                          >
                            <Bell size={13} />
                          </button>
                        )}
                      </div>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
      </>
      )}

      {/* 11-Day Swing Audit Archives Modal */}
      {showArchiveModal && (
        <div 
          style={{
            position: 'fixed',
            inset: 0,
            background: 'rgba(0, 0, 0, 0.75)',
            backdropFilter: 'blur(4px)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            zIndex: 9999,
            padding: 16
          }}
          onClick={() => setShowArchiveModal(false)}
        >
          <div 
            style={{
              background: '#0f172a',
              border: '1px solid rgba(148, 163, 184, 0.2)',
              borderRadius: 12,
              width: '100%',
              maxWidth: 780,
              maxHeight: '85vh',
              display: 'flex',
              flexDirection: 'column',
              boxShadow: '0 25px 50px -12px rgba(0, 0, 0, 0.5)',
              overflow: 'hidden'
            }}
            onClick={(e) => e.stopPropagation()}
          >
            {/* Modal Header */}
            <div style={{
              padding: '16px 20px',
              borderBottom: '1px solid rgba(148, 163, 184, 0.1)',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              background: 'rgba(30, 41, 59, 0.5)'
            }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                <FileSpreadsheet size={20} style={{ color: '#38bdf8' }} />
                <div>
                  <h3 style={{ margin: 0, fontSize: 16, fontWeight: 700, color: '#f8fafc' }}>
                    11-Day Swing Trade Audit Workbooks & Archives
                  </h3>
                  <p style={{ margin: 0, fontSize: 12, color: '#94a3b8' }}>
                    Download current & historical Excel reports with full price ledgers and P&L journals
                  </p>
                </div>
              </div>
              <button 
                onClick={() => setShowArchiveModal(false)}
                className="btn btn-ghost"
                style={{ padding: 6, borderRadius: 6, color: '#94a3b8' }}
              >
                <X size={18} />
              </button>
            </div>

            {/* Modal Actions */}
            <div style={{
              padding: '12px 20px',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              background: 'rgba(15, 23, 42, 0.8)',
              borderBottom: '1px solid rgba(148, 163, 184, 0.1)',
              flexWrap: 'wrap',
              gap: 10
            }}>
              <button 
                onClick={handleDownloadLatestExcel} 
                disabled={downloadingExcel}
                className="btn btn-primary"
                style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 13, height: 34 }}
              >
                <Download size={14} className={downloadingExcel ? 'spin' : ''} />
                <span>{downloadingExcel ? 'Downloading...' : 'Download Current Active Cycle (.xlsx)'}</span>
              </button>
              <button 
                onClick={fetchArchiveFiles} 
                disabled={loadingArchives}
                className="btn btn-secondary"
                style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 12, height: 34 }}
              >
                <RefreshCw size={13} className={loadingArchives ? 'spin' : ''} />
                <span>Refresh List</span>
              </button>
            </div>

            {/* Modal Body */}
            <div style={{ padding: 20, overflowY: 'auto', flex: 1 }}>
              {loadingArchives ? (
                <div style={{ padding: 40, textAlign: 'center', color: '#94a3b8' }}>
                  <RefreshCw size={24} className="spin" style={{ margin: '0 auto 12px' }} />
                  <div>Loading audit archive workbooks...</div>
                </div>
              ) : archiveFiles.length === 0 ? (
                <div style={{ padding: 40, textAlign: 'center', color: '#94a3b8' }}>
                  <FileSpreadsheet size={32} style={{ margin: '0 auto 12px', opacity: 0.5 }} />
                  <div>No archived audit files found. Click "Sync 11-Day Prices" to generate the first workbook!</div>
                </div>
              ) : (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
                  {archiveFiles.map((file, idx) => (
                    <div 
                      key={idx}
                      style={{
                        padding: '14px 16px',
                        background: 'rgba(30, 41, 59, 0.6)',
                        border: '1px solid rgba(148, 163, 184, 0.15)',
                        borderRadius: 8,
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 16,
                        flexWrap: 'wrap'
                      }}
                    >
                      <div style={{ display: 'flex', alignItems: 'center', gap: 12, flex: '1 1 300px' }}>
                        <div style={{
                          width: 36,
                          height: 36,
                          borderRadius: 8,
                          background: file.status === 'ACTIVE' ? 'rgba(52, 211, 153, 0.15)' : 'rgba(56, 189, 248, 0.15)',
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'center',
                          color: file.status === 'ACTIVE' ? '#34d399' : '#38bdf8'
                        }}>
                          <FileSpreadsheet size={18} />
                        </div>
                        <div>
                          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                            <span style={{ fontWeight: 700, fontSize: 14, color: '#f8fafc' }}>
                              Cycle #{file.cycle_number > 0 ? file.cycle_number : 'Archive'}
                            </span>
                            <span style={{
                              fontSize: 10,
                              padding: '2px 8px',
                              borderRadius: 4,
                              fontWeight: 600,
                              textTransform: 'uppercase',
                              background: file.status === 'ACTIVE' ? 'rgba(52, 211, 153, 0.2)' : 'rgba(148, 163, 184, 0.2)',
                              color: file.status === 'ACTIVE' ? '#34d399' : '#94a3b8'
                            }}>
                              {file.status}
                            </span>
                            <span style={{ fontSize: 12, color: '#94a3b8' }}>
                              {file.from_date} to {file.to_date}
                            </span>
                          </div>
                          <div style={{ fontSize: 12, color: '#64748b', marginTop: 4, display: 'flex', gap: 12, flexWrap: 'wrap' }}>
                            <span>Trades: <strong style={{ color: '#e2e8f0' }}>{file.total_trades}</strong></span>
                            <span>Win Rate: <strong style={{ color: file.win_rate >= 50 ? '#34d399' : '#f87171' }}>{file.win_rate}%</strong></span>
                            <span>Return: <strong style={{ color: file.total_gain_loss_pct >= 0 ? '#34d399' : '#f87171' }}>{file.total_gain_loss_pct > 0 ? `+${file.total_gain_loss_pct}` : file.total_gain_loss_pct}%</strong></span>
                            <span>Realized P&L: <strong style={{ color: file.total_pnl_rupees >= 0 ? '#34d399' : '#f87171' }}>₹{file.total_pnl_rupees.toLocaleString('en-IN')}</strong></span>
                          </div>
                        </div>
                      </div>

                      <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                        <span style={{ fontSize: 11, color: '#64748b' }}>
                          {file.size_bytes ? `${(file.size_bytes / 1024).toFixed(1)} KB` : ''}
                        </span>
                        <button 
                          onClick={() => handleDownloadArchiveExcel(file.filename)} 
                          className="btn btn-secondary"
                          style={{
                            display: 'flex',
                            alignItems: 'center',
                            gap: 6,
                            height: 32,
                            fontSize: 12,
                            color: '#38bdf8',
                            borderColor: 'rgba(56, 189, 248, 0.3)',
                            background: 'rgba(56, 189, 248, 0.08)',
                            cursor: 'pointer'
                          }}
                        >
                          <Download size={13} />
                          <span>Download .xlsx</span>
                        </button>
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>
        </div>
      )}
      {orderModalStock && (
        <ZerodhaOrderModal
          isOpen={orderModalOpen}
          onClose={() => setOrderModalOpen(false)}
          symbol={orderModalStock.symbol}
          name={orderModalStock.name}
          currentPrice={orderModalStock.trade_plan?.current_price || orderModalStock.trade_plan?.cmp || orderModalStock.trade_plan?.entry_price || 100}
          bestBuyPrice={orderModalStock.trade_plan?.best_buy_price || orderModalStock.trade_plan?.optimal_entry_price}
          targetPrice={orderModalStock.trade_plan?.target_price}
          target1={orderModalStock.trade_plan?.target_1}
          target2={orderModalStock.trade_plan?.target_2 || orderModalStock.trade_plan?.target_price}
          target3={orderModalStock.trade_plan?.target_3}
          stopLoss={orderModalStock.trade_plan?.stop_loss}
          defaultDirection={orderModalStock.action === 'SELL' ? 'SELL' : 'BUY'}
          isGttMode={isGttMode}
          onOrderSuccess={async (tradeData) => {
            if (String(tradeData?.direction || orderModalStock.action).toUpperCase() === 'BUY') {
              try {
                await swingAuditApi.track({
                  symbol: orderModalStock.symbol,
                  buy_price: Number(orderModalStock.trade_plan?.best_buy_price || orderModalStock.trade_plan?.current_price || tradeData?.entry_price || 0),
                  target_price: Number(orderModalStock.trade_plan?.target_price || 0),
                  stop_loss: Number(orderModalStock.trade_plan?.stop_loss || 0),
                  target_1: orderModalStock.trade_plan?.target_1,
                  target_2: orderModalStock.trade_plan?.target_2,
                  target_3: orderModalStock.trade_plan?.target_3,
                  reward_to_risk: orderModalStock.trade_plan?.reward_to_risk,
                  total_score: orderModalStock.total_score,
                  company_name: orderModalStock.name,
                  user_bought: true,
                  user_buy_price: Number(tradeData?.entry_price || orderModalStock.trade_plan?.current_price || 0),
                  notes: 'Executed via Swing Screener Coupled Ratchet modal',
                })
                const cycleRes = await swingAuditApi.getCurrentCycle()
                if (cycleRes.data?.cycle) setCycleData(cycleRes.data.cycle)
              } catch {
                // Non-blocking audit sync
              }
            }
          }}
        />
      )}
    </div>
  )
}

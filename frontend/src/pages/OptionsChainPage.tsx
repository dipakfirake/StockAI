import { useEffect, useState } from 'react'
import { useLocation, useParams, useNavigate } from 'react-router-dom'
import { marketApi, paperTradingApi } from '../services/api'
import { Activity, Target, ShieldAlert, Zap, Layers, TrendingUp, Briefcase, Plus, Trash2 } from 'lucide-react'
import StockSearchBox from '../components/StockSearchBox'
import { deobfuscateTicker, sanitizeBrowserUrl } from '../utils/urlSecurity'
import { formatINR } from '../utils/formatters'

interface OptionsChainPageProps {
  initialView?: 'OPTIONS' | 'FUTURES'
}

export default function OptionsChainPage({ initialView }: OptionsChainPageProps = {}) {
  const location = useLocation()
  const navigate = useNavigate()
  const { symbol: routeSymbol } = useParams()
  // Symbol is passed via route param or navigate state
  const initialSymbol = routeSymbol || (location.state as any)?.symbol || 'NIFTY.NS'
  const [data, setData] = useState<any>(null)
  const [gexData, setGexData] = useState<any>(null)
  const [selectedExpiry, setSelectedExpiry] = useState<string>('')
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [viewGreeks, setViewGreeks] = useState(false)
  const [activeView, setActiveView] = useState<'OPTIONS' | 'FUTURES'>(initialView || 'OPTIONS')
  const [futuresData, setFuturesData] = useState<any>(null)
  const [futuresLoading, setFuturesLoading] = useState(false)
  const [futuresError, setFuturesError] = useState('')
  const [basketLegs, setBasketLegs] = useState<Array<{ action: 'BUY' | 'SELL'; type: 'CE' | 'PE'; strike: number; price: number; ratio: number }>>([])
  const [basketLots, setBasketLots] = useState(1)
  const [payoffData, setPayoffData] = useState<any>(null)
  const [payoffLoading, setPayoffLoading] = useState(false)
  const [basketSubmitting, setBasketSubmitting] = useState(false)
  const [basketFeedback, setBasketFeedback] = useState('')

  // Use a simple local input to change symbol
  const [inputSymbol, setInputSymbol] = useState(initialSymbol)
  const [activeSymbol, setActiveSymbol] = useState(initialSymbol)

  useEffect(() => {
    if (initialView && initialView !== activeView) {
      setActiveView(initialView)
    }
  }, [initialView])

  useEffect(() => {
    fetchOptions(activeSymbol, selectedExpiry || undefined)
    if (activeView === 'FUTURES') {
      fetchFutures(activeSymbol, data?.days_to_expiry || 15)
    }
  }, [activeSymbol, selectedExpiry])

  useEffect(() => {
    if (activeView === 'FUTURES') {
      fetchFutures(activeSymbol, data?.days_to_expiry || 15)
    }
  }, [activeView])

  useEffect(() => {
    const locSym = (location.state as any)?.symbol
    if (locSym && locSym !== activeSymbol) {
      setActiveSymbol(locSym)
      setInputSymbol(locSym)
    }
  }, [location.state])

  useEffect(() => {
    if (typeof window !== 'undefined') {
      const searchParams = new URLSearchParams(window.location.search)
      const encToken = searchParams.get('token') || searchParams.get('s') || searchParams.get('q')
      if (encToken) {
        const dec = deobfuscateTicker(encToken)
        if (dec && dec !== activeSymbol) {
          setActiveSymbol(dec)
          setInputSymbol(dec)
        }
      }
      sanitizeBrowserUrl(initialView === 'FUTURES' ? '/futures' : '/options')
    }
  }, [])

  async function fetchOptions(sym: string, expiry?: string) {
    setLoading(true)
    setError('')
    try {
      const [optRes, gexRes] = await Promise.allSettled([
        marketApi.getOptions(sym, expiry),
        marketApi.getOptionsGex(sym, expiry),
      ])
      if (optRes.status === 'fulfilled') {
        const d = optRes.value.data
        setData(d)
        if (d?.ai_strategy?.legs?.length && basketLegs.length === 0) {
          setBasketLegs(
            d.ai_strategy.legs.map((l: any) => ({
              action: l.action === 'SELL' ? 'SELL' : 'BUY',
              type: l.type === 'PE' ? 'PE' : 'CE',
              strike: Number(l.strike || d.spot_price || 0),
              price: Number(l.price || 1),
              ratio: Number(l.ratio || 1),
            })),
          )
        }
      } else {
        throw optRes.reason
      }
      if (gexRes.status === 'fulfilled') {
        setGexData(gexRes.value.data)
      } else {
        setGexData(null)
      }
    } catch (err: any) {
      setError(err?.response?.data?.detail || `Failed to fetch live options chain for ${sym}.`)
      setData(null)
    } finally {
      setLoading(false)
    }
  }

  async function runPayoffPreview(legsToRun = basketLegs) {
    if (!data || !legsToRun.length) return
    setPayoffLoading(true)
    try {
      const res = await marketApi.computeOptionsPayoff({
        symbol: data.symbol || activeSymbol,
        spot_price: Number(data.spot_price || 0),
        legs: legsToRun,
        days_to_expiry: Number(data.days_to_expiry || 7),
        iv_pct: Number(data.effective_iv ?? data.india_vix ?? 16),
        lot_size: Number(data.lot_size || 25),
        lots: basketLots,
      })
      setPayoffData(res.data)
    } catch {
      setPayoffData(null)
    } finally {
      setPayoffLoading(false)
    }
  }

  async function handlePlaceBasket(strategyName = 'CUSTOM_OPTIONS_BASKET') {
    if (!data || !basketLegs.length) return
    setBasketSubmitting(true)
    setBasketFeedback('')
    try {
      const res = await paperTradingApi.placeBasketOrder({
        underlying: data.symbol || activeSymbol,
        strategy_name: strategyName,
        legs: basketLegs.map((l) => ({
          action: l.action,
          type: l.type,
          strike: l.strike,
          price: l.price,
          ratio: l.ratio,
        })),
        lots: basketLots,
        product_type: 'NRML',
        expiry_date: data.expiry_date,
      })
      const count = res.data?.trades?.length || basketLegs.length
      setBasketFeedback(`Executed ${count}-leg paper basket (${res.data?.basket_id || 'OK'}).`)
    } catch (err: any) {
      setBasketFeedback(err?.response?.data?.detail || 'Failed to place basket order.')
    } finally {
      setBasketSubmitting(false)
    }
  }

  async function fetchFutures(sym: string, dte = 15) {
    setFuturesLoading(true)
    setFuturesError('')
    try {
      const res = await marketApi.getFutures(sym, dte)
      setFuturesData(res.data || null)
    } catch (err: any) {
      setFuturesError(err?.response?.data?.detail || `Failed to load futures analytics for ${sym}.`)
      setFuturesData(null)
    } finally {
      setFuturesLoading(false)
    }
  }

  function handleSearch(e: React.FormEvent) {
    e.preventDefault()
    if (inputSymbol.trim()) {
      // Update activeSymbol which triggers the useEffect — NO symbol written to URL
      setSelectedExpiry('')
      setBasketLegs([])
      setPayoffData(null)
      setActiveSymbol(inputSymbol.trim().toUpperCase())
    }
  }

  return (
    <div>
      <div className="page-header" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 12 }}>
        <div style={{ minWidth: 0 }}>
          <h1 className="page-title">F&amp;O Analytics &amp; Chain</h1>
          <p className="page-subtitle">Option chain, Black-Scholes Greeks &amp; futures rollover / T-Bill basis</p>
        </div>
        
        <form onSubmit={handleSearch} style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap', maxWidth: '100%' }}>
          <StockSearchBox 
            placeholder="NIFTY.NS, RELIANCE.NS..." 
            width={220} 
            autoNavigate={false} 
            clearOnSelect={false}
            value={inputSymbol} 
            onChange={(val) => setInputSymbol(val)} 
          />
          <button className="btn btn-primary" type="submit" style={{ padding: '0 16px', minHeight: 38 }}>Load</button>
        </form>
      </div>

      {/* Mode Switcher: Options Chain | Futures & Basis */}
      <div className="mobile-scroll-tabs" style={{ display: 'flex', gap: 8, marginBottom: 16, alignItems: 'center', flexWrap: 'wrap' }}>
        <button
          type="button"
          onClick={() => setActiveView('OPTIONS')}
          className={`btn ${activeView === 'OPTIONS' ? 'btn-primary' : 'btn-secondary'} no-shrink`}
          style={{ gap: 6, fontSize: 12.5, padding: '7px 14px', whiteSpace: 'nowrap' }}
        >
          <Layers size={14} /> Option Chain &amp; Greeks
        </button>
        <button
          type="button"
          onClick={() => setActiveView('FUTURES')}
          className={`btn ${activeView === 'FUTURES' ? 'btn-primary' : 'btn-secondary'} no-shrink`}
          style={{ gap: 6, fontSize: 12.5, padding: '7px 14px', whiteSpace: 'nowrap' }}
        >
          <TrendingUp size={14} /> Futures Basis &amp; Rollover
        </button>
        {Array.isArray(data?.available_expiries) && data.available_expiries.length > 0 && (
          <select
            className="input"
            aria-label="Select Option Expiry"
            value={selectedExpiry || data.expiry_date || ''}
            onChange={(e) => setSelectedExpiry(e.target.value)}
            style={{ width: 'auto', minWidth: 140, padding: '6px 10px', fontSize: 12.5 }}
          >
            {data.available_expiries.map((exp: string) => (
              <option key={exp} value={exp}>Exp: {exp}</option>
            ))}
          </select>
        )}
        {data?.fno_ban_active && (
          <span className="badge badge-sell" style={{ fontSize: 11 }}>
            F&amp;O BAN · MWPL {Number(data.mwpl_used_pct || 0).toFixed(0)}%
          </span>
        )}
      </div>

      {loading ? (
        <div style={{ textAlign: 'center', padding: '40px 0', color: 'var(--color-text-muted)' }}>
          <Activity size={32} className="spinner" style={{ marginBottom: 16, opacity: 0.5 }} />
          <p>Generating Options Chain...</p>
        </div>
      ) : error ? (
        <div style={{ color: 'var(--color-bearish)', padding: 20 }}>{error}</div>
      ) : data ? (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
          
          {/* Summary Dashboard */}
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 155px), 1fr))', gap: 12 }}>
            <div className="card" style={{ padding: 14, display: 'flex', alignItems: 'center', gap: 12 }}>
              <div style={{ background: 'var(--color-bg-secondary)', padding: 10, borderRadius: 8, flexShrink: 0 }}><Target color="var(--primary-color)" size={18} /></div>
              <div style={{ minWidth: 0 }}>
                <div style={{ fontSize: 11.5, color: 'var(--color-text-muted)' }}>Spot · {data.symbol}</div>
                <div style={{ fontSize: 18, fontWeight: 700 }} className="mono">{(data.spot_price || 0).toFixed(2)}</div>
              </div>
            </div>
            <div className="card" style={{ padding: 14, display: 'flex', alignItems: 'center', gap: 12 }}>
              <div style={{ background: 'var(--color-bg-secondary)', padding: 10, borderRadius: 8, flexShrink: 0 }}><Zap color="var(--color-bullish)" size={18} /></div>
              <div style={{ minWidth: 0 }}>
                <div style={{ fontSize: 11.5, color: 'var(--color-text-muted)' }}>Put-Call Ratio</div>
                <div style={{ fontSize: 18, fontWeight: 700, color: data.pcr > 1 ? 'var(--color-bullish)' : 'var(--color-bearish)' }} className="mono">{(data.pcr || 0).toFixed(2)}</div>
              </div>
            </div>
            <div className="card" style={{ padding: 14, display: 'flex', alignItems: 'center', gap: 12 }}>
              <div style={{ background: 'var(--color-bg-secondary)', padding: 10, borderRadius: 8, flexShrink: 0 }}><ShieldAlert color="var(--color-accent)" size={18} /></div>
              <div style={{ minWidth: 0 }}>
                <div style={{ fontSize: 11.5, color: 'var(--color-text-muted)' }}>Max Pain Strike</div>
                <div style={{ fontSize: 18, fontWeight: 700 }} className="mono">{data.max_pain}</div>
              </div>
            </div>
            <div className="card" style={{ padding: 14, display: 'flex', alignItems: 'center', gap: 12 }}>
              <div style={{ background: 'var(--color-bg-secondary)', padding: 10, borderRadius: 8, flexShrink: 0 }}>
                <span style={{ fontSize: 13, fontWeight: 700 }}>EXP</span>
              </div>
              <div style={{ minWidth: 0 }}>
                <div style={{ fontSize: 11.5, color: 'var(--color-text-muted)' }}>Expiry Date</div>
                <div style={{ fontSize: 14.5, fontWeight: 700 }} className="mono">{data.expiry_date} · {data.days_to_expiry}d left</div>
                <div style={{ fontSize: 11, color: 'var(--color-text-muted)', marginTop: 2 }}>
                  Lot {data.lot_size ?? '—'} · IV {Number(data.effective_iv ?? data.india_vix ?? 0).toFixed(1)}%
                </div>
              </div>
            </div>
          </div>

          {activeView === 'FUTURES' && (() => {
            const fm = futuresData?.contract_metrics || futuresData
            const ra = futuresData?.risk_advisor || {}
            return (
            <div className="card" style={{ padding: 16 }}>
              <div className="card-header" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 8 }}>
                <span className="card-title">Futures Carry, T-Bill Spread &amp; OI Velocity · {activeSymbol}</span>
                {fm?.is_expiry_week && (
                  <span style={{ fontSize: 11, fontWeight: 700, padding: '2px 8px', borderRadius: 6, background: 'rgba(245,158,11,0.18)', color: 'var(--color-neutral)' }}>
                    EXPIRY WEEK
                  </span>
                )}
              </div>
              {futuresLoading ? (
                <div style={{ padding: 24, textAlign: 'center', color: 'var(--color-text-muted)' }}>Loading futures metrics...</div>
              ) : futuresError ? (
                <div style={{ padding: 16, color: 'var(--color-bearish)', fontSize: 13 }}>{futuresError}</div>
              ) : fm ? (
                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 175px), 1fr))', gap: 12 }}>
                  <div style={{ padding: 12, borderRadius: 8, background: 'var(--color-bg-secondary)' }}>
                    <div style={{ fontSize: 11, color: 'var(--color-text-muted)' }}>Futures / Dividend Fair Value</div>
                    <div className="mono" style={{ fontSize: 16, fontWeight: 700 }}>{Number(fm.futures_price || data.spot_price || 0).toFixed(2)}</div>
                    <div className="mono" style={{ fontSize: 11, color: 'var(--color-text-secondary)' }}>
                      Fair {Number(fm.fair_futures_price || fm.futures_price || 0).toFixed(2)} · Basis {Number(fm.basis_pct || 0).toFixed(2)}%
                    </div>
                    {fm.arbitrage_flag && fm.arbitrage_flag !== 'FAIR_VALUE' && (
                      <div style={{ fontSize: 10.5, fontWeight: 700, color: 'var(--color-accent-blue)', marginTop: 2 }}>{fm.arbitrage_flag}</div>
                    )}
                  </div>
                  <div style={{ padding: 12, borderRadius: 8, background: 'var(--color-bg-secondary)' }}>
                    <div style={{ fontSize: 11, color: 'var(--color-text-muted)' }}>Annual CoC vs 91D T-Bill</div>
                    <div className="mono" style={{ fontSize: 16, fontWeight: 700, color: (fm.cost_of_carry_vs_tbill_pct || 0) >= 0 ? 'var(--color-bullish)' : 'var(--color-bearish)' }}>
                      {Number(fm.cost_of_carry_annual_pct || 0).toFixed(2)}% ({(fm.cost_of_carry_vs_tbill_pct || 0) >= 0 ? '+' : ''}{Number(fm.cost_of_carry_vs_tbill_pct || 0).toFixed(2)}%)
                    </div>
                    <div style={{ fontSize: 11, color: 'var(--color-text-secondary)' }}>
                      {fm.basis_regime || 'FAIR_CARRY'} · Cal Yield {Number(fm.annualized_calendar_yield_pct || 0).toFixed(1)}%
                    </div>
                  </div>
                  <div style={{ padding: 12, borderRadius: 8, background: 'var(--color-bg-secondary)' }}>
                    <div style={{ fontSize: 11, color: 'var(--color-text-muted)' }}>OI Quadrant &amp; VWAP-OI</div>
                    <div className="mono" style={{ fontSize: 14.5, fontWeight: 700 }}>{fm.oi_quadrant || 'NEUTRAL'}</div>
                    <div className="mono" style={{ fontSize: 11, color: 'var(--color-text-secondary)' }}>
                      3D: {fm.oi_3d_pct ?? 0}% · 5D: {fm.oi_5d_pct ?? 0}% · {fm.vwap_oi_signal || 'NEUTRAL'}
                    </div>
                  </div>
                  <div style={{ padding: 12, borderRadius: 8, background: 'var(--color-bg-secondary)' }}>
                    <div style={{ fontSize: 11, color: 'var(--color-text-muted)' }}>Rollover &amp; 1.5% Risk Lots</div>
                    <div className="mono" style={{ fontSize: 14.5, fontWeight: 700 }}>{fm.rollover_signal || 'NORMAL'}</div>
                    <div className="mono" style={{ fontSize: 11, color: 'var(--color-text-secondary)' }}>
                      Lot: {futuresData?.lot_size ?? ra.lot_size ?? data.lot_size ?? '—'} · Max Lots: {ra.recommended_max_lots_1_5pct_risk ?? 1} · MWPL: {Number(fm.mwpl_used_pct || 0).toFixed(1)}%
                    </div>
                  </div>
                </div>
              ) : (
                <div style={{ padding: 16, color: 'var(--color-text-muted)', fontSize: 13 }}>Select a futures-eligible stock or index to view carry metrics.</div>
              )}
            </div>
            )
          })()}

          {data.ai_strategy && (
            <div className="card" style={{ padding: 16, borderLeft: '4px solid var(--color-primary)' }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', flexWrap: 'wrap', gap: 8, marginBottom: 14 }}>
                <div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                    <h3 style={{ margin: 0, fontSize: 16, color: 'var(--color-primary)' }}>Suggested Strategy: {data.ai_strategy.name}</h3>
                    {data.options_intelligence?.verdict && (
                      <span className={`badge ${data.options_intelligence.verdict === 'CALL_CE' ? 'badge-buy' : data.options_intelligence.verdict === 'PUT_PE' ? 'badge-sell' : 'badge-hold'}`}>
                        {data.options_intelligence.verdict}
                      </span>
                    )}
                  </div>
                  <p style={{ margin: '4px 0 0 0', fontSize: 13, color: 'var(--color-text-muted)' }}>{data.ai_strategy.reasoning}</p>
                </div>
              </div>
              {data.options_intelligence && (
                <div className="mono" style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 145px), 1fr))', gap: 10, padding: 10, marginBottom: 14, borderRadius: 6, background: 'var(--color-bg-secondary)', fontSize: 12 }}>
                  <div><div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>PoP / Touch 50%</div><strong>{data.options_intelligence.pop_net_theta_pct}% · {data.options_intelligence.pop_touch_50pct ?? '—'}%</strong></div>
                  <div><div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>EV / CVaR 5%</div><strong>{formatINR(data.options_intelligence.expected_value_inr || 0)} · {formatINR(data.options_intelligence.cvar_5pct_inr || 0)}</strong></div>
                  <div><div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>Net GEX / Gamma Flip</div><strong>{gexData?.gex?.gex_regime || data.options_intelligence.gex_summary?.gex_regime || 'NEUTRAL'} · {gexData?.gex?.gamma_flip_level || data.options_intelligence.gex_summary?.gamma_flip_level || '—'}</strong></div>
                  <div><div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>Vol-Edge / Straddle Move</div><strong>{data.options_intelligence.vol_edge?.signal || 'FAIR'} · {Number(gexData?.volatility_surface?.implied_move_pct ?? data.options_intelligence.volatility_surface?.implied_move_pct ?? 0).toFixed(2)}%</strong></div>
                  <div><div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>Call / Put OI Walls</div><strong>{data.options_intelligence.chain_intelligence?.call_resistance_wall} / {data.options_intelligence.chain_intelligence?.put_support_wall}</strong></div>
                  <div><div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>25D Skew / Term</div><strong>{Number(gexData?.volatility_surface?.skew_25d ?? 0).toFixed(2)}% · {gexData?.volatility_surface?.term_regime || 'FLAT'}</strong></div>
                </div>
              )}
              {data.options_intelligence?.hero_zero_trap_warning && (
                <div style={{ marginBottom: 12, padding: '8px 12px', borderRadius: 6, background: 'rgba(239, 68, 68, 0.12)', border: '1px solid rgba(239, 68, 68, 0.35)', fontSize: 12, color: 'var(--color-bearish)' }}>
                  {data.options_intelligence.hero_zero_trap_warning}
                </div>
              )}
              <div style={{ display: 'flex', gap: 20, flexWrap: 'wrap', marginBottom: 14 }}>
                <div>
                  <div style={{ fontSize: 11.5, color: 'var(--color-text-muted)' }}>Max Profit · 1 Lot</div>
                  <div style={{ fontSize: 16, fontWeight: 700, color: 'var(--color-bullish)' }} className="mono">+₹{data.ai_strategy.max_profit_per_lot}</div>
                </div>
                <div>
                  <div style={{ fontSize: 11.5, color: 'var(--color-text-muted)' }}>Max Risk · 1 Lot</div>
                  <div style={{ fontSize: 16, fontWeight: 700, color: 'var(--color-bearish)' }} className="mono">-₹{data.ai_strategy.max_loss_per_lot}</div>
                </div>
                <div>
                  <div style={{ fontSize: 11.5, color: 'var(--color-text-muted)' }}>Breakeven Point</div>
                  <div style={{ fontSize: 16, fontWeight: 700 }} className="mono">{data.ai_strategy.breakeven}</div>
                </div>
              </div>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                {data.ai_strategy.legs.map((leg: any, idx: number) => (
                  <div key={idx} style={{ display: 'flex', justifyContent: 'space-between', background: 'var(--color-bg-secondary)', padding: '8px 12px', borderRadius: 4 }}>
                    <span>
                      <strong style={{ color: leg.action === 'BUY' ? 'var(--color-bullish)' : 'var(--color-bearish)' }}>{leg.action}</strong> {leg.strike} {leg.type}
                    </span>
                    <span className="mono">₹{leg.price.toFixed(2)}</span>
                  </div>
                ))}
              </div>
              <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap', marginTop: 12 }}>
                <button
                  type="button"
                  className="btn btn-secondary"
                  style={{ fontSize: 12 }}
                  onClick={() => {
                    const nextLegs = data.ai_strategy.legs.map((l: any) => ({
                      action: l.action === 'SELL' ? 'SELL' : 'BUY',
                      type: l.type === 'PE' ? 'PE' : 'CE',
                      strike: Number(l.strike || data.spot_price || 0),
                      price: Number(l.price || 1),
                      ratio: Number(l.ratio || 1),
                    }))
                    setBasketLegs(nextLegs)
                    runPayoffPreview(nextLegs)
                  }}
                >
                  Load into Payoff Builder
                </button>
                <button
                  type="button"
                  className="btn btn-primary"
                  style={{ fontSize: 12, gap: 6 }}
                  disabled={basketSubmitting || Boolean(data.fno_ban_active)}
                  onClick={() => handlePlaceBasket(data.ai_strategy.name || 'AI_STRATEGY')}
                >
                  <Briefcase size={13} />
                  {basketSubmitting ? 'Executing Basket…' : 'Paper Trade Strategy Basket'}
                </button>
              </div>
            </div>
          )}

          {activeView === 'OPTIONS' && basketLegs.length > 0 && (
            <div className="card" style={{ padding: 16 }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 10, marginBottom: 12 }}>
                <div>
                  <h3 style={{ margin: 0, fontSize: 15 }}>Multi-Leg Strategy Payoff &amp; Basket Builder</h3>
                  <div style={{ fontSize: 12, color: 'var(--color-text-muted)' }}>Simulate Expiry, T+0 &amp; IV-Crush payoff curves before paper execution</div>
                </div>
                <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
                  <label style={{ fontSize: 12, color: 'var(--color-text-muted)' }}>Lots:</label>
                  <input
                    type="number"
                    min={1}
                    max={50}
                    className="input"
                    value={basketLots}
                    onChange={(e) => setBasketLots(Math.max(1, Number(e.target.value) || 1))}
                    style={{ width: 68, padding: '5px 8px', fontSize: 12 }}
                  />
                  <button
                    type="button"
                    className="btn btn-secondary"
                    style={{ fontSize: 12 }}
                    onClick={() => setBasketLegs([...basketLegs, { action: 'BUY', type: 'CE', strike: Number(data.spot_price || 0), price: 50, ratio: 1 }])}
                  >
                    <Plus size={13} /> Add Leg
                  </button>
                  <button
                    type="button"
                    className="btn btn-primary"
                    style={{ fontSize: 12 }}
                    disabled={payoffLoading}
                    onClick={() => runPayoffPreview()}
                  >
                    {payoffLoading ? 'Computing…' : 'Simulate Payoff'}
                  </button>
                  <button
                    type="button"
                    className="btn btn-secondary"
                    style={{ fontSize: 12 }}
                    onClick={() => navigate('/paper-trading')}
                  >
                    Orders
                  </button>
                </div>
              </div>

              <div style={{ display: 'flex', flexDirection: 'column', gap: 8, marginBottom: 12 }}>
                {basketLegs.map((leg, idx) => (
                  <div key={idx} style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 95px), 1fr))', gap: 8, alignItems: 'center', background: 'var(--color-bg-secondary)', padding: 8, borderRadius: 6 }}>
                    <select className="input" value={leg.action} onChange={(e) => {
                      const next = [...basketLegs]; next[idx] = { ...leg, action: e.target.value as 'BUY' | 'SELL' }; setBasketLegs(next)
                    }} style={{ fontSize: 12, padding: '5px 8px' }}>
                      <option value="BUY">BUY</option>
                      <option value="SELL">SELL</option>
                    </select>
                    <select className="input" value={leg.type} onChange={(e) => {
                      const next = [...basketLegs]; next[idx] = { ...leg, type: e.target.value as 'CE' | 'PE' }; setBasketLegs(next)
                    }} style={{ fontSize: 12, padding: '5px 8px' }}>
                      <option value="CE">CE</option>
                      <option value="PE">PE</option>
                    </select>
                    <input type="number" className="input" value={leg.strike} onChange={(e) => {
                      const next = [...basketLegs]; next[idx] = { ...leg, strike: Number(e.target.value) || 0 }; setBasketLegs(next)
                    }} style={{ fontSize: 12, padding: '5px 8px' }} aria-label={`Leg ${idx + 1} Strike`} />
                    <input type="number" step="0.05" className="input" value={leg.price} onChange={(e) => {
                      const next = [...basketLegs]; next[idx] = { ...leg, price: Number(e.target.value) || 0 }; setBasketLegs(next)
                    }} style={{ fontSize: 12, padding: '5px 8px' }} aria-label={`Leg ${idx + 1} Price`} />
                    <button type="button" className="btn btn-ghost" onClick={() => setBasketLegs(basketLegs.filter((_, i) => i !== idx))} style={{ color: 'var(--color-bearish)', padding: 6 }}>
                      <Trash2 size={14} />
                    </button>
                  </div>
                ))}
              </div>

              {basketFeedback && (
                <div style={{ marginBottom: 10, fontSize: 12.5, color: 'var(--color-accent-blue)', fontWeight: 600 }}>
                  {basketFeedback}
                </div>
              )}

              {payoffData?.points?.length > 0 && (() => {
                const pts = payoffData.points as Array<{ spot: number; expiry_pnl: number; t0_pnl: number; iv_crush_pnl: number }>
                const allVals = pts.flatMap((p) => [p.expiry_pnl, p.t0_pnl, p.iv_crush_pnl])
                const minV = Math.min(...allVals, -1)
                const maxV = Math.max(...allVals, 1)
                const spanV = Math.max(1, maxV - minV)
                const w = 600
                const h = 160
                const toPath = (key: 'expiry_pnl' | 't0_pnl' | 'iv_crush_pnl') =>
                  pts.map((p, i) => {
                    const x = (i / Math.max(1, pts.length - 1)) * w
                    const y = h - ((p[key] - minV) / spanV) * (h - 20) - 10
                    return `${i === 0 ? 'M' : 'L'}${x.toFixed(1)},${y.toFixed(1)}`
                  }).join(' ')
                const zeroY = h - ((0 - minV) / spanV) * (h - 20) - 10
                return (
                  <div style={{ background: 'var(--color-bg-secondary)', padding: 12, borderRadius: 8 }}>
                    <div className="mono" style={{ display: 'flex', gap: 16, flexWrap: 'wrap', fontSize: 12, marginBottom: 8 }}>
                      <span style={{ color: 'var(--color-bullish)' }}>Max Profit: {payoffData.max_profit_inr != null ? formatINR(payoffData.max_profit_inr) : 'Unlimited'}</span>
                      <span style={{ color: 'var(--color-bearish)' }}>Max Loss: {payoffData.max_loss_inr != null ? formatINR(payoffData.max_loss_inr) : 'Unlimited'}</span>
                      <span>Breakevens: {(payoffData.breakevens || []).join(', ') || '—'}</span>
                      <span>Est. Charges: {formatINR(payoffData.charges?.total_charges || 0)}</span>
                    </div>
                    <svg viewBox={`0 0 ${w} ${h}`} style={{ width: '100%', height: 160, display: 'block' }}>
                      <line x1="0" y1={zeroY} x2={w} y2={zeroY} stroke="var(--color-border)" strokeDasharray="4 4" />
                      <path d={toPath('expiry_pnl')} fill="none" stroke="var(--color-bullish)" strokeWidth="2.2" />
                      <path d={toPath('t0_pnl')} fill="none" stroke="var(--color-accent-blue)" strokeWidth="1.8" strokeDasharray="5 3" />
                      <path d={toPath('iv_crush_pnl')} fill="none" stroke="var(--color-neutral)" strokeWidth="1.5" strokeDasharray="2 3" />
                    </svg>
                    <div style={{ display: 'flex', gap: 16, fontSize: 11, color: 'var(--color-text-muted)', marginTop: 4 }}>
                      <span style={{ color: 'var(--color-bullish)' }}>Expiry PnL</span>
                      <span style={{ color: 'var(--color-accent-blue)' }}>T+0 PnL</span>
                      <span style={{ color: 'var(--color-neutral)' }}>IV Crush (-20% IV)</span>
                    </div>
                  </div>
                )
              })()}
            </div>
          )}

          {activeView === 'OPTIONS' && (
          <div className="card" style={{ overflow: 'hidden' }}>
            <div className="card-header" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 8 }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                <span className="card-title">Option Chain</span>
                <span
                  style={{
                    fontSize: 10.5,
                    fontWeight: 700,
                    padding: '2px 8px',
                    borderRadius: 999,
                    background: data.is_simulated_chain ? 'var(--color-neutral-dim)' : 'var(--color-bullish-dim)',
                    color: data.is_simulated_chain ? 'var(--color-neutral)' : 'var(--color-bullish)',
                  }}
                >
                  {data.is_simulated_chain ? `Modeled (${data.chain_source || 'BS'})` : `Live (${data.chain_source || 'EXCHANGE'})`}
                </span>
              </div>
              <button 
                className="btn btn-secondary" 
                onClick={() => setViewGreeks(!viewGreeks)}
                style={{ padding: '4px 12px', fontSize: 12 }}
              >
                {viewGreeks ? 'Standard View' : 'Options Greeks'}
              </button>
            </div>
            
            <div className="desktop-only-table" style={{ overflowX: 'auto' }}>
              <table className="data-table" style={{ width: '100%', borderCollapse: 'collapse', textAlign: 'right' }}>
                <thead>
                  <tr style={{ background: 'var(--color-bg-tertiary)' }}>
                    <th colSpan={viewGreeks ? 5 : 3} style={{ textAlign: 'center', borderRight: '1px solid var(--color-border)', padding: 8 }}>CALLS</th>
                    <th style={{ textAlign: 'center', padding: 8, background: 'var(--color-bg-primary)' }}>STRIKE</th>
                    <th colSpan={viewGreeks ? 5 : 3} style={{ textAlign: 'center', borderLeft: '1px solid var(--color-border)', padding: 8 }}>PUTS</th>
                  </tr>
                  <tr style={{ fontSize: 12, color: 'var(--color-text-muted)', borderBottom: '1px solid var(--color-border)' }}>
                    {/* Calls Header */}
                    {viewGreeks ? (
                      <><th>Vega</th><th>Theta</th><th>Gamma</th><th>Delta</th><th>IV</th></>
                    ) : (
                      <><th>OI</th><th>IV</th><th>LTP</th></>
                    )}
                    
                    <th style={{ textAlign: 'center', background: 'var(--color-bg-primary)' }}>PRICE</th>
                    
                    {/* Puts Header */}
                    {viewGreeks ? (
                      <><th>IV</th><th>Delta</th><th>Gamma</th><th>Theta</th><th>Vega</th></>
                    ) : (
                      <><th>LTP</th><th>IV</th><th>OI</th></>
                    )}
                  </tr>
                </thead>
                <tbody>
                  {(data.chain || []).map((row: any) => {
                    const isCallITM = row.strike <= data.spot_price;
                    const isPutITM = row.strike >= data.spot_price;
                    
                    const callBg = isCallITM ? 'rgba(234, 179, 8, 0.1)' : 'transparent';
                    const putBg = isPutITM ? 'rgba(234, 179, 8, 0.1)' : 'transparent';
                    const isATM = Math.abs(row.strike - data.spot_price) < ((data.chain[1]?.strike - data.chain[0]?.strike) || 50) / 2;

                    return (
                      <tr key={row.strike} style={{ borderBottom: '1px solid rgba(255,255,255,0.05)', fontSize: 13, fontFamily: 'var(--font-mono)' }}>
                        {/* Calls */}
                        {viewGreeks ? (
                          <>
                            <td style={{ background: callBg, padding: 8 }}>{row.CE.vega.toFixed(2)}</td>
                            <td style={{ background: callBg, padding: 8 }}>{row.CE.theta.toFixed(2)}</td>
                            <td style={{ background: callBg, padding: 8 }}>{row.CE.gamma.toFixed(4)}</td>
                            <td style={{ background: callBg, padding: 8 }}>{row.CE.delta.toFixed(2)}</td>
                            <td style={{ background: callBg, padding: 8 }}>{row.CE.impliedVolatility}%</td>
                          </>
                        ) : (
                          <>
                            <td style={{ background: callBg, padding: 8 }}>{(row.CE.openInterest / 100000).toFixed(1)}L</td>
                            <td style={{ background: callBg, padding: 8 }}>{row.CE.impliedVolatility}%</td>
                            <td style={{ background: callBg, padding: 8, color: 'var(--color-bullish)', fontWeight: 'bold' }}>{row.CE.lastPrice.toFixed(2)}</td>
                          </>
                        )}
                        
                        {/* Strike */}
                        <td style={{ textAlign: 'center', padding: 8, background: isATM ? 'rgba(59, 130, 246, 0.2)' : 'var(--color-bg-secondary)', fontWeight: 'bold', borderLeft: '1px solid var(--color-border)', borderRight: '1px solid var(--color-border)' }}>
                          {row.strike}
                        </td>
                        
                        {/* Puts */}
                        {viewGreeks ? (
                          <>
                            <td style={{ background: putBg, padding: 8 }}>{row.PE.impliedVolatility}%</td>
                            <td style={{ background: putBg, padding: 8 }}>{row.PE.delta.toFixed(2)}</td>
                            <td style={{ background: putBg, padding: 8 }}>{row.PE.gamma.toFixed(4)}</td>
                            <td style={{ background: putBg, padding: 8 }}>{row.PE.theta.toFixed(2)}</td>
                            <td style={{ background: putBg, padding: 8 }}>{row.PE.vega.toFixed(2)}</td>
                          </>
                        ) : (
                          <>
                            <td style={{ background: putBg, padding: 8, color: 'var(--color-bearish)', fontWeight: 'bold' }}>{row.PE.lastPrice.toFixed(2)}</td>
                            <td style={{ background: putBg, padding: 8 }}>{row.PE.impliedVolatility}%</td>
                            <td style={{ background: putBg, padding: 8 }}>{(row.PE.openInterest / 100000).toFixed(1)}L</td>
                          </>
                        )}
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>

            {/* Mobile Strike Cards (0px overflow at 390px) */}
            <div className="mobile-only-cards" style={{ padding: 10 }}>
              {(data.chain || []).map((row: any) => {
                const isATM = Math.abs(row.strike - data.spot_price) < ((data.chain[1]?.strike - data.chain[0]?.strike) || 50) / 2
                return (
                  <div
                    key={`m-${row.strike}`}
                    style={{
                      border: `1px solid ${isATM ? 'var(--color-accent-blue)' : 'var(--color-border)'}`,
                      borderRadius: 8,
                      padding: 10,
                      background: isATM ? 'rgba(59, 130, 246, 0.08)' : 'var(--color-bg-secondary)',
                    }}
                  >
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 6 }}>
                      <span style={{ fontSize: 11, fontWeight: 700, color: 'var(--color-bullish)' }}>CALL</span>
                      <span className="mono" style={{ fontSize: 13, fontWeight: 800 }}>
                        {row.strike} {isATM ? '· ATM' : ''}
                      </span>
                      <span style={{ fontSize: 11, fontWeight: 700, color: 'var(--color-bearish)' }}>PUT</span>
                    </div>
                    <div className="mono" style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 10, fontSize: 11.5 }}>
                      <div style={{ borderRight: '1px solid var(--color-border)', paddingRight: 8 }}>
                        <div style={{ fontWeight: 700, color: 'var(--color-bullish)' }}>LTP {row.CE.lastPrice.toFixed(2)}</div>
                        <div style={{ color: 'var(--color-text-muted)' }}>OI {(row.CE.openInterest / 100000).toFixed(1)}L · IV {row.CE.impliedVolatility}%</div>
                        {viewGreeks && (
                          <div style={{ color: 'var(--color-text-secondary)' }}>Δ {row.CE.delta.toFixed(2)} · Θ {row.CE.theta.toFixed(2)}</div>
                        )}
                      </div>
                      <div style={{ textAlign: 'right' }}>
                        <div style={{ fontWeight: 700, color: 'var(--color-bearish)' }}>LTP {row.PE.lastPrice.toFixed(2)}</div>
                        <div style={{ color: 'var(--color-text-muted)' }}>OI {(row.PE.openInterest / 100000).toFixed(1)}L · IV {row.PE.impliedVolatility}%</div>
                        {viewGreeks && (
                          <div style={{ color: 'var(--color-text-secondary)' }}>Δ {row.PE.delta.toFixed(2)} · Θ {row.PE.theta.toFixed(2)}</div>
                        )}
                      </div>
                    </div>
                  </div>
                )
              })}
            </div>
          </div>
          )}
        </div>
      ) : null}
    </div>
  )
}

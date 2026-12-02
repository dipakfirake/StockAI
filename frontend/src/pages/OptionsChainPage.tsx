import { useEffect, useState } from 'react'
import { useLocation, useParams } from 'react-router-dom'
import { marketApi } from '../services/api'
import { Activity, Target, ShieldAlert, Zap } from 'lucide-react'
import StockSearchBox from '../components/StockSearchBox'
import { deobfuscateTicker, sanitizeBrowserUrl } from '../utils/urlSecurity'

export default function OptionsChainPage() {
  const location = useLocation()
  const { symbol: routeSymbol } = useParams()
  // Symbol is passed via route param or navigate state
  const initialSymbol = routeSymbol || (location.state as any)?.symbol || 'NIFTY.NS'
  const [data, setData] = useState<any>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [viewGreeks, setViewGreeks] = useState(false)

  // Use a simple local input to change symbol
  const [inputSymbol, setInputSymbol] = useState(initialSymbol)
  const [activeSymbol, setActiveSymbol] = useState(initialSymbol)

  useEffect(() => {
    fetchOptions(activeSymbol)
  }, [activeSymbol])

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
      sanitizeBrowserUrl('/options')
    }
  }, [])

  async function fetchOptions(sym: string) {
    setLoading(true)
    setError('')
    try {
      const res = await marketApi.getOptions(sym)
      setData(res.data)
    } catch (err: any) {
      setError(err?.response?.data?.detail || `Failed to fetch live options chain for ${sym}.`)
      setData(null)
    } finally {
      setLoading(false)
    }
  }

  function handleSearch(e: React.FormEvent) {
    e.preventDefault()
    if (inputSymbol.trim()) {
      // Update activeSymbol which triggers the useEffect — NO symbol written to URL
      setActiveSymbol(inputSymbol.trim().toUpperCase())
    }
  }

  return (
    <div>
      <div className="page-header" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 12 }}>
        <div style={{ minWidth: 0 }}>
          <h1 className="page-title">Options Chain</h1>
          <p className="page-subtitle">Live option chain & Black-Scholes Greeks</p>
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
              </div>
            </div>
          </div>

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
                <div className="mono" style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 140px), 1fr))', gap: 10, padding: 10, marginBottom: 14, borderRadius: 6, background: 'var(--color-bg-secondary)', fontSize: 12 }}>
                  <div><div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>PoP Net Theta</div><strong>{data.options_intelligence.pop_net_theta_pct}%</strong></div>
                  <div><div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>Call OI Wall</div><strong>{data.options_intelligence.chain_intelligence?.call_resistance_wall}</strong></div>
                  <div><div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>Put OI Wall</div><strong>{data.options_intelligence.chain_intelligence?.put_support_wall}</strong></div>
                  <div><div style={{ fontSize: 10, color: 'var(--color-text-muted)' }}>IV Rank / Daily Theta</div><strong>{data.options_intelligence.chain_intelligence?.iv_rank}% · ₹{data.options_intelligence.greeks_atm?.theta_per_lot_inr}</strong></div>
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
            </div>
          )}

          <div className="card" style={{ overflow: 'hidden' }}>
            <div className="card-header" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 8 }}>
              <span className="card-title">Option Chain</span>
              <button 
                className="btn btn-secondary" 
                onClick={() => setViewGreeks(!viewGreeks)}
                style={{ padding: '4px 12px', fontSize: 12 }}
              >
                {viewGreeks ? 'Standard View' : 'Options Greeks'}
              </button>
            </div>
            
            <div style={{ overflowX: 'auto' }}>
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
          </div>
        </div>
      ) : null}
    </div>
  )
}

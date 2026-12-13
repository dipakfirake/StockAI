import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { marketApi } from '../services/api'
import { Activity } from 'lucide-react'

export default function HeatmapPage() {
  const navigate = useNavigate()
  const [heatmap, setHeatmap] = useState<any[]>([])
  const [sectors, setSectors] = useState<any[]>([])
  const [groupBySector, setGroupBySector] = useState(false)
  const [colorMode, setColorMode] = useState<'change_pct' | 'rs_vs_nifty_pct' | 'oi_change_pct'>('change_pct')
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    async function load() {
      try {
        const res = await marketApi.getHeatmap()
        setHeatmap(res.data.heatmap || [])
        setSectors(res.data.sectors || [])
      } catch (err) {
        console.error("Failed to load heatmap", err)
      } finally {
        setLoading(false)
      }
    }
    load()
  }, [])

  // Sort by market cap to determine block sizes (roughly)
  const sorted = [...heatmap].sort((a, b) => (b.market_cap || 0) - (a.market_cap || 0))
  const sectorGroups = groupBySector
    ? Array.from(new Set(sorted.map((s) => s.sector || 'Other')))
    : ['ALL']

  return (
    <div>
      <div className="page-header" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 12 }}>
        <div>
          <h1 className="page-title">Market Heatmap</h1>
          <p className="page-subtitle">Nifty 50 constituents sized by market cap and colored by change, RS vs Nifty, or F&amp;O OI</p>
        </div>
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
          <button type="button" onClick={() => setColorMode('change_pct')} className={`btn ${colorMode === 'change_pct' ? 'btn-primary' : 'btn-secondary'}`} style={{ fontSize: 12, padding: '6px 10px' }}>% Change</button>
          <button type="button" onClick={() => setColorMode('rs_vs_nifty_pct')} className={`btn ${colorMode === 'rs_vs_nifty_pct' ? 'btn-primary' : 'btn-secondary'}`} style={{ fontSize: 12, padding: '6px 10px' }}>RS vs Nifty</button>
          <button type="button" onClick={() => setColorMode('oi_change_pct')} className={`btn ${colorMode === 'oi_change_pct' ? 'btn-primary' : 'btn-secondary'}`} style={{ fontSize: 12, padding: '6px 10px' }}>F&amp;O OI %</button>
          <button type="button" onClick={() => setGroupBySector(!groupBySector)} className={`btn ${groupBySector ? 'btn-primary' : 'btn-secondary'}`} style={{ fontSize: 12, padding: '6px 10px' }}>
            {groupBySector ? 'Grouped by Sector' : 'Group by Sector'}
          </button>
        </div>
      </div>

      {sectors.length > 0 && (
        <div className="mobile-scroll-tabs" style={{ display: 'flex', gap: 8, marginBottom: 12, flexWrap: 'wrap' }}>
          {sectors.map((sec: any) => (
            <span key={sec.sector} className="mono" style={{ fontSize: 11.5, padding: '4px 10px', borderRadius: 6, background: 'var(--color-bg-secondary)', border: '1px solid var(--color-border)' }}>
              {sec.sector}: <strong style={{ color: Number(sec.avg_change_pct || 0) >= 0 ? 'var(--color-bullish)' : 'var(--color-bearish)' }}>{Number(sec.avg_change_pct || 0) >= 0 ? '+' : ''}{Number(sec.avg_change_pct || 0).toFixed(2)}%</strong>
            </span>
          ))}
        </div>
      )}

      {loading ? (
        <div style={{ textAlign: 'center', padding: '40px 0', color: 'var(--color-text-muted)' }}>
          <Activity size={28} className="spinner" style={{ marginBottom: 12, opacity: 0.5 }} />
          <p>Loading market data...</p>
        </div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
          {sectorGroups.map((secName) => {
            const list = secName === 'ALL' ? sorted : sorted.filter((s) => (s.sector || 'Other') === secName)
            return (
              <div key={secName} className="card" style={{ padding: 12 }}>
                {secName !== 'ALL' && (
                  <div style={{ fontSize: 12.5, fontWeight: 700, marginBottom: 8, color: 'var(--color-text-secondary)' }}>{secName} ({list.length})</div>
                )}
                <div style={{
                  display: 'flex',
                  flexWrap: 'wrap',
                  gap: 4,
                  width: '100%',
                  minHeight: secName === 'ALL' ? 360 : 90,
                  alignContent: 'flex-start'
                }}>
                  {list.map(stock => {
                    const flexGrow = Math.max(1, (stock.market_cap || 1e12) / 1e11)
                    const flexBasis = Math.max(14, Math.min(32, flexGrow * 2)) + '%'
                    const metricVal = Number(stock[colorMode] ?? stock.change_pct ?? 0)
                    const isPositive = metricVal >= 0
                    const absChange = Math.abs(metricVal)

                    const intensity = Math.min(1, absChange / 3)
                    let bg = isPositive
                      ? `rgba(16, 185, 129, ${0.35 + (intensity * 0.5)})`
                      : `rgba(239, 68, 68, ${0.35 + (intensity * 0.5)})`

                    if (absChange < 0.2) {
                      bg = 'var(--color-bg-tertiary)'
                    }

                    return (
                      <div
                        key={stock.symbol}
                        onClick={() => navigate('/chart', { state: { symbol: stock.symbol } })}
                        role="button"
                        tabIndex={0}
                        style={{
                          flexGrow,
                          flexBasis,
                          background: bg,
                          borderRadius: 4,
                          padding: '8px 6px',
                          display: 'flex',
                          flexDirection: 'column',
                          justifyContent: 'center',
                          alignItems: 'center',
                          cursor: 'pointer',
                          color: absChange < 0.2 ? 'var(--color-text-primary)' : '#fff',
                          transition: 'opacity 0.15s',
                          minWidth: 74,
                          minHeight: 58,
                          overflow: 'hidden',
                          textAlign: 'center',
                        }}
                        onMouseEnter={e => e.currentTarget.style.opacity = '0.82'}
                        onMouseLeave={e => e.currentTarget.style.opacity = '1'}
                      >
                        <div style={{ fontWeight: 700, fontSize: 'clamp(11px, 1.1vw, 15px)', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis', maxWidth: '100%' }}>
                          {stock.symbol.replace('.NS', '')}
                        </div>
                        <div className="mono" style={{ fontSize: 'clamp(10px, 0.95vw, 12px)', opacity: 0.92 }}>
                          {metricVal > 0 ? '+' : ''}{metricVal.toFixed(2)}%
                        </div>
                      </div>
                    )
                  })}
                </div>
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
}

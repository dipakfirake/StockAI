import React, { useEffect, useState, useRef } from 'react'
import { marketApi } from '../services/api'
import { isWebSocketSupportedOnHost, fetchWsTicketUrl } from '../services/websocket'
import { useAuth } from '../AuthContext'
import { NavLink } from 'react-router-dom'
import { formatNumber2Dec } from '../utils/formatters'
import { isBrowserOnline, isNetworkErrorLike, nextBackoffMs } from '../utils/network'

interface IndexData {
  name: string
  symbol: string
  price: number
  change: number
  change_percent?: number
  change_pct?: number
}

export const cleanSymbol = (sym: string | null | undefined): string => {
  if (!sym) return ''
  return String(sym)
    .replace(/^NSE:|^BSE:/, '')
    .replace(/-INDEX$|-EQ$/, '')
    .replace(/\.NS$|\.BO$/, '')
    .replace(/^\^/, '')
    .replace(/[\s\-_]+/g, '')
    .toUpperCase()
}

export const isNifty50 = (symOrName: string | null | undefined): boolean => {
  const s = cleanSymbol(symOrName)
  return s === 'NSEI' || s === 'NIFTY50' || s === 'NIFTY' || s === 'CNXNIFTY'
}

export const isBankNifty = (symOrName: string | null | undefined): boolean => {
  const s = cleanSymbol(symOrName)
  return s === 'NSEBANK' || s === 'BANKNIFTY' || s === 'NIFTYBANK'
}

export const isIndexMatch = (
  idxSymbol: string | null | undefined,
  idxName: string | null | undefined,
  targetSymbol: string | null | undefined
): boolean => {
  const targetClean = cleanSymbol(targetSymbol)
  if (!targetClean) return false

  if (isNifty50(targetClean) && (isNifty50(idxSymbol) || isNifty50(idxName))) {
    return true
  }
  if (isBankNifty(targetClean) && (isBankNifty(idxSymbol) || isBankNifty(idxName))) {
    return true
  }

  const sSym = cleanSymbol(idxSymbol)
  const sName = cleanSymbol(idxName)
  return sSym === targetClean || sName === targetClean
}

export interface FormattedIndexDelta {
  change: number
  changePercent: number
  isPositive: boolean
  arrow: '▲' | '▼'
  pointsText: string
  pctText: string
  combinedText: string
}

/**
 * Formats index point change + percentage change cleanly without currency symbols,
 * mathematically deriving point change from % if a feed supplies only one metric.
 */
export function formatIndexTickerDelta(data: Pick<IndexData, 'price' | 'change' | 'change_pct' | 'change_percent'>): FormattedIndexDelta {
  const price = Number(data.price ?? 0)
  const rawChange = Number(data.change)
  const rawPct = Number(data.change_percent ?? data.change_pct)

  let change = Number.isFinite(rawChange) ? rawChange : 0
  let changePercent = Number.isFinite(rawPct) ? rawPct : 0

  if (Math.abs(change) < 0.005 && Math.abs(changePercent) >= 0.005 && Number.isFinite(price) && price > 0) {
    const prevClose = price / (1 + changePercent / 100)
    if (Number.isFinite(prevClose) && prevClose > 0) {
      change = price - prevClose
    }
  } else if (Math.abs(changePercent) < 0.005 && Math.abs(change) >= 0.005 && Number.isFinite(price) && price > change) {
    const prevClose = price - change
    if (prevClose > 0) {
      changePercent = (change / prevClose) * 100
    }
  }

  const roundedChange = Math.abs(change) < 0.005 ? 0 : change
  const roundedPct = Math.abs(changePercent) < 0.005 ? 0 : changePercent
  const isPositive = roundedChange !== 0 ? roundedChange > 0 : roundedPct >= 0
  const arrow: '▲' | '▼' = isPositive ? '▲' : '▼'
  const sign = roundedChange > 0 ? '+' : roundedChange < 0 ? '-' : ''
  const pointsText = `${sign}${formatNumber2Dec(Math.abs(roundedChange))}`
  const pctSign = roundedPct > 0 ? '+' : ''
  const pctText = `${pctSign}${roundedPct.toFixed(2)}%`

  return {
    change: roundedChange,
    changePercent: roundedPct,
    isPositive,
    arrow,
    pointsText,
    pctText,
    combinedText: `${arrow} ${pointsText} (${pctText})`,
  }
}

export default function LiveTicker() {
  const { user } = useAuth()
  const [nifty, setNifty] = useState<IndexData | null>(null)
  const [bankNifty, setBankNifty] = useState<IndexData | null>(null)
  const pollTimerRef = useRef<number | null>(null)
  const reconnectTimerRef = useRef<number | null>(null)
  const pendingNiftyRef = useRef<IndexData | null>(null)
  const pendingBankNiftyRef = useRef<IndexData | null>(null)
  const rafTickerIdRef = useRef<number | null>(null)

  useEffect(() => {
    let isMounted = true
    let ws: WebSocket | null = null
    let reconnectAttempts = 0

    // Fetch initial baseline index data via single consolidated request
    async function fetchIndices() {
      if (!isMounted || !isBrowserOnline()) return
      try {
        const res = await marketApi.getIndices()
        if (!isMounted || !res || !res.data) return
        const data = res.data.indices || res.data
        const indices = Array.isArray(data) ? data : Object.values(data)

        const n50 = indices.find((idx: any) => isNifty50(idx?.symbol) || isNifty50(idx?.name))
        const n50Price = Number(n50?.price)
        if (n50 && Number.isFinite(n50Price) && n50Price > 0) {
          setNifty(prev => {
            const rawChange = Number(n50.change)
            const newChange = Number.isFinite(rawChange) ? rawChange : (prev?.change ?? 0)
            const rawPct = Number(n50.change_pct ?? n50.change_percent)
            const newPct = Number.isFinite(rawPct) ? rawPct : (prev?.change_pct ?? prev?.change_percent ?? 0)
            if (prev && prev.price === n50Price && prev.change === newChange && (prev.change_pct === newPct || prev.change_percent === newPct)) {
              return prev // Price unchanged: preserve reference and prevent re-render
            }
            return {
              name: n50.name || 'Nifty 50',
              symbol: '^NSEI',
              price: n50Price,
              change: newChange,
              change_pct: newPct,
              change_percent: newPct,
            }
          })
        }

        const bnf = indices.find((idx: any) => isBankNifty(idx?.symbol) || isBankNifty(idx?.name))
        const bnfPrice = Number(bnf?.price)
        if (bnf && Number.isFinite(bnfPrice) && bnfPrice > 0) {
          setBankNifty(prev => {
            const rawChange = Number(bnf.change)
            const newChange = Number.isFinite(rawChange) ? rawChange : (prev?.change ?? 0)
            const rawPct = Number(bnf.change_pct ?? bnf.change_percent)
            const newPct = Number.isFinite(rawPct) ? rawPct : (prev?.change_pct ?? prev?.change_percent ?? 0)
            if (prev && prev.price === bnfPrice && prev.change === newChange && (prev.change_pct === newPct || prev.change_percent === newPct)) {
              return prev // Price unchanged: preserve reference and prevent re-render
            }
            return {
              name: bnf.name || 'Nifty Bank',
              symbol: '^NSEBANK',
              price: bnfPrice,
              change: newChange,
              change_pct: newPct,
              change_percent: newPct,
            }
          })
        }
      } catch (e: any) {
        if (e.name !== 'CanceledError' && e.message !== 'Request aborted' && e.code !== 'ERR_CANCELED') {
          if (isNetworkErrorLike(e)) {
            console.debug('Indices fetch skipped while offline/disconnected')
          } else {
            console.error('Error fetching indices:', e)
          }
        }
      }
    }

    // 1. Initial single consolidated request to seed ticker values
    fetchIndices()

    const supportsWs = isWebSocketSupportedOnHost()

    const startFallbackPolling = () => {
      if (!isMounted) return
      if (pollTimerRef.current === null) {
        // Fallback polling only when WebSocket is unavailable (30s interval, not per-second)
        pollTimerRef.current = window.setInterval(fetchIndices, 30000)
      }
    }

    const stopFallbackPolling = () => {
      if (pollTimerRef.current !== null) {
        window.clearInterval(pollTimerRef.current)
        pollTimerRef.current = null
      }
    }

    const scheduleReconnect = () => {
      if (!isMounted || !user || !supportsWs || !isBrowserOnline()) return
      if (reconnectTimerRef.current !== null) return
      reconnectAttempts += 1
      const delay = nextBackoffMs(reconnectAttempts, 5000, 60000) + Math.round(Math.random() * 500)
      reconnectTimerRef.current = window.setTimeout(() => {
        reconnectTimerRef.current = null
        if (isMounted) {
          connectWebSocket()
        }
      }, delay)
    }

    const connectWebSocket = async () => {
      if (!isMounted || !user || !supportsWs) {
        startFallbackPolling()
        return
      }
      if (!isBrowserOnline()) {
        return
      }

      // Ensure any existing socket is completely dismantled before opening a new one
      if (ws) {
        ws.onmessage = null
        ws.onerror = null
        ws.onclose = null
        try {
          if (ws.readyState === WebSocket.CONNECTING) {
            ws.onopen = () => { try { ws?.close() } catch (_) {} }
          } else if (ws.readyState === WebSocket.OPEN) {
            ws.close()
          }
        } catch (_) {}
        ws = null
      }

      const wsUrl = await fetchWsTicketUrl()
      if (!isMounted) return
      if (!wsUrl) {
        startFallbackPolling()
        scheduleReconnect()
        return
      }

      try {
        ws = new WebSocket(wsUrl)

        ws.onopen = () => {
          if (!isMounted) return
          reconnectAttempts = 0
          // Push-driven price updates active; stop fallback polling
          stopFallbackPolling()
          if (reconnectTimerRef.current !== null) {
            window.clearTimeout(reconnectTimerRef.current)
            reconnectTimerRef.current = null
          }
          if (ws && ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ type: 'subscribe', channel: 'market_data', symbol: '^NSEI' }))
            ws.send(JSON.stringify({ type: 'subscribe', channel: 'market_data', symbol: '^NSEBANK' }))
          }
        }

        ws.onerror = () => {
          if (!isMounted) return
          startFallbackPolling()
          // Do not schedule reconnect here; W3C WebSocket standard mandates onclose fires next.
        }

        ws.onclose = (event: CloseEvent) => {
          if (!isMounted) return
          startFallbackPolling()
          // Clear any pending reconnect timer and halt reconnect loop on auth failure
          if (event.code === 1008 || event.code === 4401 || event.code === 4003) {
            if (reconnectTimerRef.current !== null) {
              window.clearTimeout(reconnectTimerRef.current)
              reconnectTimerRef.current = null
            }
            console.warn('WebSocket authentication rejected (code ' + event.code + '). Halting reconnect loop.')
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
            const newPrice = Number(data.price)
            if (data.type === 'market_update' && Number.isFinite(newPrice) && newPrice > 0) {
              const symRaw = data.symbol || ''
              const rawChange = Number(data.change)
              const rawPct = Number(data.change_pct !== undefined ? data.change_pct : data.change_percent)

              if (isNifty50(symRaw)) {
                pendingNiftyRef.current = {
                  name: 'Nifty 50',
                  symbol: '^NSEI',
                  price: newPrice,
                  change: Number.isFinite(rawChange) ? rawChange : 0,
                  change_pct: Number.isFinite(rawPct) ? rawPct : 0,
                  change_percent: Number.isFinite(rawPct) ? rawPct : 0,
                }
              } else if (isBankNifty(symRaw)) {
                pendingBankNiftyRef.current = {
                  name: 'Nifty Bank',
                  symbol: '^NSEBANK',
                  price: newPrice,
                  change: Number.isFinite(rawChange) ? rawChange : 0,
                  change_pct: Number.isFinite(rawPct) ? rawPct : 0,
                  change_percent: Number.isFinite(rawPct) ? rawPct : 0,
                }
              }

              if (rafTickerIdRef.current === null) {
                rafTickerIdRef.current = requestAnimationFrame(() => {
                  rafTickerIdRef.current = null
                  if (pendingNiftyRef.current) {
                    const next = pendingNiftyRef.current
                    pendingNiftyRef.current = null
                    setNifty((prev) => {
                      if (prev && prev.price === next.price && prev.change === next.change && (prev.change_pct === next.change_pct || prev.change_percent === next.change_percent)) {
                        return prev
                      }
                      return next
                    })
                  }
                  if (pendingBankNiftyRef.current) {
                    const next = pendingBankNiftyRef.current
                    pendingBankNiftyRef.current = null
                    setBankNifty((prev) => {
                      if (prev && prev.price === next.price && prev.change === next.change && (prev.change_pct === next.change_pct || prev.change_percent === next.change_percent)) {
                        return prev
                      }
                      return next
                    })
                  }
                })
              }
            }
          } catch (err) {
            console.error('WebSocket LiveTicker error:', err)
          }
        }
      } catch (e) {
        console.warn('WebSocket LiveTicker init skipped:', e)
        startFallbackPolling()
        scheduleReconnect()
      }
    }

    const handleOnline = () => {
      if (!isMounted) return
      reconnectAttempts = 0
      if (reconnectTimerRef.current !== null) {
        window.clearTimeout(reconnectTimerRef.current)
        reconnectTimerRef.current = null
      }
      fetchIndices()
      connectWebSocket()
    }
    window.addEventListener('online', handleOnline)

    connectWebSocket()

    return () => {
      isMounted = false
      window.removeEventListener('online', handleOnline)
      stopFallbackPolling()
      if (reconnectTimerRef.current !== null) {
        window.clearTimeout(reconnectTimerRef.current)
        reconnectTimerRef.current = null
      }
      if (rafTickerIdRef.current !== null) {
        cancelAnimationFrame(rafTickerIdRef.current)
        rafTickerIdRef.current = null
      }
      if (ws) {
        ws.onmessage = null
        ws.onerror = null
        ws.onclose = null
        try {
          if (ws.readyState === WebSocket.CONNECTING) {
            ws.onopen = () => { try { ws?.close() } catch (_) {} }
          } else if (ws.readyState === WebSocket.OPEN) {
            ws.close()
          }
        } catch (_) {}
      }
    }
  }, [user?.id])

  // Symbol is passed via navigation STATE, not in the URL path
  const renderTicker = (data: IndexData | null, fallbackName: string, symbol: string) => {
    const linkProps = { to: '/chart', state: { symbol } }
    if (!data || data.price == null) {
      return (
        <NavLink {...linkProps} style={{ textDecoration: 'none', padding: '2px 8px', fontSize: '0.8rem', fontWeight: 600, color: 'var(--color-text-primary)', display: 'flex', alignItems: 'center' }}>
          {fallbackName}
        </NavLink>
      )
    }
    const delta = formatIndexTickerDelta(data)
    const color = delta.isPositive ? 'var(--color-buy)' : 'var(--color-sell)'

    return (
      <NavLink
        {...linkProps}
        title={`${data.name}: ${formatNumber2Dec(data.price)} (${delta.combinedText})`}
        style={{
          textDecoration: 'none',
          display: 'flex',
          flexDirection: 'column',
          alignItems: 'flex-start',
          gap: '1px',
          lineHeight: 1.2,
          whiteSpace: 'nowrap',
          flexShrink: 0,
        }}
      >
        <span style={{ fontSize: '0.65rem', color: 'var(--color-text-muted)', fontWeight: 700, letterSpacing: '0.4px' }}>{data.name.toUpperCase()}</span>
        <span className="mono" style={{ fontSize: '0.82rem', fontWeight: 600, display: 'inline-flex', alignItems: 'center', gap: 6, fontVariantNumeric: 'tabular-nums' }}>
          <span style={{ color: 'var(--color-text-primary)' }}>{formatNumber2Dec(data.price)}</span>
          <span style={{ color: color, fontSize: '0.72rem' }}>
            {delta.arrow} {delta.pointsText} ({delta.pctText})
          </span>
        </span>
      </NavLink>
    )
  }

  return (
    <div style={{ display: 'flex', gap: 14, marginRight: 10, alignItems: 'center', flexShrink: 0 }} className="hide-on-mobile">
      {renderTicker(nifty, 'NIFTY 50', '^NSEI')}
      {renderTicker(bankNifty, 'NIFTY BANK', '^NSEBANK')}
    </div>
  )
}

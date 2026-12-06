import { useState, useEffect, useRef, useCallback } from 'react'
import { presenceApi } from '../services/api'
import { isBrowserOnline, readCookieValue } from '../utils/network'

export interface LiveUserSession {
  session_id: string
  user_id?: string | null
  user_name: string
  user_email?: string | null
  role: 'ADMIN' | 'PRO' | 'FREE' | 'GUEST'
  path: string
  device: string
  last_seen_seconds_ago: number
  ip?: string
  location?: string
}

/**
 * Ultra-efficient hook to track real-time live users online.
 * Synchronizes with backend Redis in-memory storage (0 database queries).
 * Heartbeat every 4 seconds when active; instant leave on mobile recents / tab switch.
 */
export function usePresence(user: any) {
  const [liveCount, setLiveCount] = useState<number>(1)
  const [liveUsers, setLiveUsers] = useState<LiveUserSession[]>([])
  const [loadingUsers, setLoadingUsers] = useState<boolean>(false)
  const sessionIdRef = useRef<string>('')
  const heartbeatInFlightRef = useRef<boolean>(false)
  const backoffUntilRef = useRef<number>(0)

  // Persistent unique session ID per tab
  if (!sessionIdRef.current) {
    try {
      let stored = sessionStorage.getItem('stockai_presence_session_id')
      if (!stored) {
        stored = `sess_${Math.random().toString(36).substring(2, 9)}_${Date.now().toString(36)}`
        sessionStorage.setItem('stockai_presence_session_id', stored)
      }
      sessionIdRef.current = stored
    } catch {
      sessionIdRef.current = `sess_${Math.random().toString(36).substring(2, 9)}_${Date.now().toString(36)}`
    }
  }

  const sendHeartbeat = useCallback(async () => {
    const sessionId = sessionIdRef.current
    if (!sessionId || document.visibilityState === 'hidden' || !isBrowserOnline()) return
    if (heartbeatInFlightRef.current || Date.now() < backoffUntilRef.current) return

    const isAdmin = Boolean(user?.is_admin)
    const role: 'ADMIN' | 'PRO' | 'FREE' | 'GUEST' = isAdmin
      ? 'ADMIN'
      : user?.subscription_tier === 'PRO'
      ? 'PRO'
      : user
      ? 'FREE'
      : 'GUEST'

    const isMobile = /Mobi|Android|iPhone|iPad|iPod/i.test(navigator.userAgent)
    const payload = {
      session_id: sessionId,
      user_id: user?.id || null,
      user_name: user?.name || `Guest #${sessionId.slice(-4)}`,
      user_email: user?.email || null,
      role,
      path: window.location.pathname || '/',
      device: isMobile ? 'Mobile' : 'Desktop',
    }

    heartbeatInFlightRef.current = true
    const controller = typeof AbortController !== 'undefined' ? new AbortController() : null
    const abortTimer = controller ? setTimeout(() => controller.abort(), 5000) : null
    try {
      const csrfToken = readCookieValue('stockai_csrf_token')
      const headers: Record<string, string> = { 'Content-Type': 'application/json' }
      if (csrfToken) {
        headers['X-CSRF-Token'] = csrfToken
      }
      const res = await fetch('/api/presence/heartbeat', {
        method: 'POST',
        credentials: 'same-origin',
        headers,
        body: JSON.stringify(payload),
        signal: controller?.signal,
      })
      if (res.ok) {
        backoffUntilRef.current = 0
        const data = await res.json()
        if (typeof data.count === 'number' && data.count > 0) {
          setLiveCount(data.count)
        }
      } else if (res.status === 401 || res.status === 403 || res.status === 429 || res.status >= 500) {
        // Back off 60s on auth/CSRF/rate-limit/gateway responses to prevent console error storms
        backoffUntilRef.current = Date.now() + 60000
      }
    } catch {
      backoffUntilRef.current = Date.now() + 30000
    } finally {
      if (abortTimer) clearTimeout(abortTimer)
      heartbeatInFlightRef.current = false
    }
  }, [user])

  const sendLeaveBeacon = useCallback(() => {
    const sessionId = sessionIdRef.current
    if (!sessionId || !isBrowserOnline()) return

    const url = '/api/presence/leave'
    const payload = JSON.stringify({ session_id: sessionId })

    try {
      if (navigator.sendBeacon) {
        const blob = new Blob([payload], { type: 'application/json' })
        navigator.sendBeacon(url, blob)
      } else {
        fetch(url, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: payload,
          keepalive: true,
        }).catch(() => {})
      }
    } catch {
      // Browser unload silent safety
    }
  }, [])

  // Admin function to fetch list of live active users from Redis (0 DB queries)
  const fetchLiveUsers = useCallback(async () => {
    setLoadingUsers(true)
    try {
      const res = await presenceApi.getUsers()
      if (res.data) {
        if (Array.isArray(res.data.users)) {
          setLiveUsers(res.data.users)
        }
        if (typeof res.data.count === 'number') {
          setLiveCount(res.data.count)
        }
      }
    } catch (err) {
      console.debug('Failed to fetch live users list:', err)
    } finally {
      setLoadingUsers(false)
    }
  }, [])

  useEffect(() => {
    // 1. Initial heartbeat
    if (document.visibilityState === 'visible') {
      sendHeartbeat()
    }

    // 2. Mobile App Switcher & Tab Switch detection via Page Visibility API
    const handleVisibilityChange = () => {
      if (document.visibilityState === 'hidden') {
        sendLeaveBeacon()
      } else if (document.visibilityState === 'visible') {
        sendHeartbeat()
      }
    }

    // 3. Tab close & reload listeners
    const handlePageHide = () => {
      sendLeaveBeacon()
    }
    const handleOnline = () => {
      backoffUntilRef.current = 0
      if (document.visibilityState === 'visible') {
        sendHeartbeat()
      }
    }

    document.addEventListener('visibilitychange', handleVisibilityChange)
    window.addEventListener('pagehide', handlePageHide)
    window.addEventListener('beforeunload', handlePageHide)
    window.addEventListener('online', handleOnline)

    // 4. Ultra-lightweight 25-second heartbeat cadence while visible (prevents app slowdown)
    const interval = setInterval(() => {
      if (document.visibilityState === 'visible') {
        sendHeartbeat()
      }
    }, 25000)

    return () => {
      document.removeEventListener('visibilitychange', handleVisibilityChange)
      window.removeEventListener('pagehide', handlePageHide)
      window.removeEventListener('beforeunload', handlePageHide)
      window.removeEventListener('online', handleOnline)
      clearInterval(interval)
      sendLeaveBeacon()
    }
  }, [sendHeartbeat, sendLeaveBeacon])

  return { liveCount, liveUsers, fetchLiveUsers, loadingUsers }
}

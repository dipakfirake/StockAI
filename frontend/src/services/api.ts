import axios from 'axios'
import { swrFetch, invalidateSwrCache } from '../utils/swrCache'
import { isBrowserOnline, readCookieValue } from '../utils/network'

const BASE_URL = '/api'

// Short-lived in-memory Admin Step-Up Re-Auth token (never stored in localStorage)
let _inMemoryAdminStepUpToken: string | null = null
let _stepUpExpiresAt = 0

export function setAdminStepUpToken(token: string | null, expiresInSeconds: number = 600) {
  _inMemoryAdminStepUpToken = token
  _stepUpExpiresAt = token ? Date.now() + expiresInSeconds * 1000 : 0
}

export function getAdminStepUpToken(): string | null {
  if (!_inMemoryAdminStepUpToken || Date.now() >= _stepUpExpiresAt) {
    _inMemoryAdminStepUpToken = null
    _stepUpExpiresAt = 0
    return null
  }
  return _inMemoryAdminStepUpToken
}

const api = axios.create({
  baseURL: BASE_URL,
  timeout: 60000,
  withCredentials: true,
  headers: { 'Content-Type': 'application/json' },
})

// Attach double-submit CSRF header + optional in-memory Admin Step-Up token on every request
api.interceptors.request.use((config) => {
  const method = String(config.method || 'get').toLowerCase()
  if (['post', 'put', 'patch', 'delete'].includes(method)) {
    const csrf = readCookieValue('stockai_csrf_token')
    if (csrf) {
      config.headers['X-CSRF-Token'] = csrf
    }
  }
  const stepUpTok = getAdminStepUpToken()
  if (stepUpTok) {
    config.headers['X-Admin-StepUp-Token'] = stepUpTok
  }
  return config
})

// Interface for retry tracking
interface RetryConfig {
  __retryCount?: number;
  skipRetry?: boolean;
  method?: string;
  url?: string;
  params?: any;
  headers?: any;
}

// Handle responses, silent exponential backoff retry on server restart (502/503/network), and auth errors safely
api.interceptors.response.use(
  (res) => {
    if (typeof window !== 'undefined') {
      window.dispatchEvent(new CustomEvent('api_connection_state', { detail: { state: 'connected' } }))
    }
    return res
  },
  async (err) => {
    const config = err.config as (RetryConfig & typeof err.config) | undefined
    const isNetworkError = !err.response || err.code === 'ERR_NETWORK' || err.code === 'ECONNABORTED' || err.message?.includes('Network Error')
    const isServerRestart = err.response && (err.response.status === 502 || err.response.status === 503 || err.response.status === 504)

    // If client browser is completely offline, do not execute retries that flood the console
    if (!isBrowserOnline()) {
      return Promise.reject(err)
    }

    // Never auto-retry heavy market scan or force-refresh endpoints — multiplying 60s scans causes cascading 504 storms
    const urlStr = String(config?.url || '')
    const isHeavyOrForced =
      Boolean(config?.skipRetry) ||
      Boolean(config?.params?.force_refresh) ||
      urlStr.includes('/market/screener') ||
      urlStr.includes('/market/bulk-screener') ||
      urlStr.includes('/alerts/screener-proximity-radar') ||
      urlStr.includes('/swing-audit/recalculate')

    // Silently retry lightweight GET requests up to 3 times during brief server restarts
    const isRetryableMethod = !config?.method || ['get', 'head', 'options'].includes(config.method.toLowerCase())
    const canRetry = !isHeavyOrForced && config && isRetryableMethod && (isNetworkError || isServerRestart) && (config.__retryCount || 0) < 3

    if (canRetry) {
      config.__retryCount = (config.__retryCount || 0) + 1
      const delayMs = Math.min(2500, 500 * Math.pow(2, config.__retryCount - 1)) + Math.random() * 150

      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('api_connection_state', { detail: { state: 'reconnecting', attempt: config.__retryCount } }))
      }

      await new Promise((resolve) => setTimeout(resolve, delayMs))
      return api(config)
    }

    // Only redirect on authentic HTTP 401 from protected routes when a user session was active
    if (err.response?.status === 401) {
      const isAuthRoute =
        urlStr.includes('/auth/login') ||
        urlStr.includes('/auth/register') ||
        urlStr.includes('/auth/mfa/verify-login') ||
        urlStr.includes('/auth/me')
      if (!isAuthRoute && localStorage.getItem('auth_user_cache')) {
        localStorage.removeItem('auth_token')
        localStorage.removeItem('auth_user_cache')
        setAdminStepUpToken(null)
        if (typeof window !== 'undefined') {
          window.dispatchEvent(new CustomEvent('auth_session_expired'))
        }
      }
    }

    return Promise.reject(err)
  }
)

// Helper for safely encoding stock symbols with special characters (e.g. M&M.NS -> M%26M.NS)
export const encodeSymbol = (symbol: string) => encodeURIComponent((symbol || '').trim())

// ===== Stock endpoints =====
export const stocksApi = {
  search: (q: string) => api.get('/stocks/search', { params: { q } }),
  getQuote: (symbol: string) => api.get(`/stocks/${encodeSymbol(symbol)}/quote`),
  getCandles: (symbol: string, timeframe = '1d', limit = 750) =>
    api.get(`/stocks/${encodeSymbol(symbol)}/candles`, { params: { timeframe, limit } }),
  getIndicators: (symbol: string, timeframe = '1d') =>
    api.get(`/stocks/${encodeSymbol(symbol)}/indicators`, { params: { timeframe } }),
  getSignals: (symbol: string, timeframe = '1d') =>
    api.get(`/stocks/${encodeSymbol(symbol)}/signals`, { params: { timeframe } }),
  getAIScore: (symbol: string, timeframe = '1d', mode = 'SWING', segment = 'AUTO') =>
    api.get(`/stocks/${encodeSymbol(symbol)}/ai-score`, { params: { timeframe, mode, segment } }),
  getInfo: (symbol: string) => api.get(`/stocks/${encodeSymbol(symbol)}/info`),
  getPatterns: (symbol: string, timeframe = '1d', limit = 250) =>
    swrFetch(
      `stocks:patterns:${encodeSymbol(symbol)}:${timeframe}:${limit}`,
      () => api.get(`/stocks/${encodeSymbol(symbol)}/patterns`, { params: { timeframe, limit } }),
      { ttlMs: 15000 },
    ),
  getInsight: (symbol: string, timeframe = '1d', anchorDate?: string | null, forceRefresh = false) =>
    swrFetch(
      `stocks:insight:${encodeSymbol(symbol)}:${timeframe}:${anchorDate || 'none'}`,
      () => api.get(`/stocks/${encodeSymbol(symbol)}/insight`, { params: { timeframe, ...(anchorDate && { anchor_date: anchorDate }) } }),
      { ttlMs: 12000, forceRefresh },
    ),
  getVolumeProfile: (symbol: string, timeframe = '1d') =>
    swrFetch(
      `stocks:vp:${encodeSymbol(symbol)}:${timeframe}`,
      () => api.get(`/stocks/${encodeSymbol(symbol)}/volume-profile`, { params: { timeframe } }),
      { ttlMs: 15000 },
    ),
  getDepth: (symbol: string, simulate = false) => api.get(`/stocks/${encodeSymbol(symbol)}/depth`, { params: { simulate } }),
  scanMarket: (rule: string) => api.get(`/scanner/nifty50`, { params: { rule } }),
  customScan: (data: { universe: string; timeframe?: string; conditions: Array<{ indicator: string; operator: string; value: number | string }> }) => api.post(`/scanner/custom`, data),
}

// ===== Watchlist endpoints =====
export const watchlistApi = {
  get: () => swrFetch('watchlist:list', () => api.get('/watchlist'), { ttlMs: 15000 }),
  add: (symbol: string) =>
    api.post('/watchlist', { symbol }).then((res) => {
      invalidateSwrCache('watchlist:')
      return res
    }),
  remove: (symbol: string) =>
    api.delete(`/watchlist/${encodeSymbol(symbol)}`).then((res) => {
      invalidateSwrCache('watchlist:')
      return res
    }),
}

// ===== Alert endpoints =====
export const alertsApi = {
  list: (assetCategory?: string) =>
    swrFetch(
      `alerts:list:${assetCategory || 'ALL'}`,
      () => api.get('/alerts', { ...(assetCategory && assetCategory !== 'ALL' ? { params: { asset_category: assetCategory } } : {}) }),
      { ttlMs: 10000 },
    ),
  create: (data: { symbol: string; condition_type: string; condition_value: number; asset_category?: 'EQUITY' | 'INTRADAY' | 'FUTURES' | 'OPTIONS'; message?: string; priority?: 'HIGH' | 'MEDIUM' | 'LOW'; delivery_method?: 'IN_APP' | 'EMAIL' | 'BOTH' }) =>
    api.post('/alerts', data).then((res) => {
      invalidateSwrCache('alerts:')
      return res
    }),
  screenerSetup: (data: {
    symbol: string;
    current_price: number;
    asset_category?: 'EQUITY' | 'INTRADAY' | 'FUTURES' | 'OPTIONS';
    best_buy_price?: number;
    target_price?: number;
    stop_loss?: number;
    proximity_pct?: number;
  }) =>
    api.post('/alerts/screener-setup', data).then((res) => {
      invalidateSwrCache('alerts:')
      return res
    }),
  getHoldingsMonitor: () => api.get('/alerts/holdings-monitor'),
  getExitRadar: () => api.get('/alerts/exit-radar'),
  syncHoldings: () =>
    api.post('/alerts/holdings-sync').then((res) => {
      invalidateSwrCache('alerts:')
      return res
    }),
  getScreenerRadar: (sector?: string, proximityPct?: number, minScore?: number, stage?: string, forceRefresh?: boolean) =>
    api.get('/alerts/screener-proximity-radar', {
      params: {
        ...(sector && { sector }),
        ...(proximityPct !== undefined && { proximity_pct: proximityPct }),
        ...(minScore !== undefined && { min_score: minScore }),
        ...(stage && { stage }),
        ...(forceRefresh !== undefined && { force_refresh: forceRefresh }),
      },
    }),
  bulkScreenerSetup: (items: Array<{
    symbol: string;
    current_price: number;
    asset_category?: 'EQUITY' | 'INTRADAY' | 'FUTURES' | 'OPTIONS';
    best_buy_price?: number;
    target_price?: number;
    stop_loss?: number;
    proximity_pct?: number;
  }>) =>
    api.post('/alerts/screener-bulk-setup', { items }).then((res) => {
      invalidateSwrCache('alerts:')
      return res
    }),
  delete: (alertId: string) =>
    api.delete(`/alerts/${alertId}`).then((res) => {
      invalidateSwrCache('alerts:')
      return res
    }),
  deactivate: (alertId: string) =>
    api.put(`/alerts/${alertId}/deactivate`).then((res) => {
      invalidateSwrCache('alerts:')
      return res
    }),
}

// ===== Persistent Notifications Inbox endpoints =====
export const notificationsApi = {
  list: (params?: { category?: string; unread_only?: boolean; limit?: number }, forceRefresh = false) => {
    const limit = params?.limit ?? 20
    const cat = params?.category || 'ALL'
    const unread = Boolean(params?.unread_only)
    return swrFetch(
      `notifications:list:${cat}:${unread}:${limit}`,
      () => api.get('/notifications', { params }),
      { ttlMs: 8000, forceRefresh },
    )
  },
  markSeen: () =>
    api.post('/notifications/mark-seen').then((res) => {
      invalidateSwrCache('notifications:')
      return res
    }),
  markAllRead: () =>
    api.post('/notifications/mark-all-read').then((res) => {
      invalidateSwrCache('notifications:')
      return res
    }),
  markRead: (notificationId: number) =>
    api.post(`/notifications/${notificationId}/read`).then((res) => {
      invalidateSwrCache('notifications:')
      return res
    }),
}

// ===== Paper trading endpoints =====
export const paperTradingApi = {
  list: () => swrFetch('paper-trades:list', () => api.get('/paper-trades'), { ttlMs: 8000 }),
  place: (data: { 
    symbol: string; 
    direction: string; 
    quantity: number;
    order_type?: string;
    product_type?: string;
    limit_price?: number;
    stop_price?: number;
    target_price?: number;
    stop_loss?: number;
    target_1?: number;
    target_2?: number;
    target_3?: number;
    trailing_enabled?: boolean;
    idempotency_key?: string;
  }) =>
    api.post('/paper-trades', data).then((res) => {
      invalidateSwrCache('paper-trades:')
      invalidateSwrCache('portfolio:')
      return res
    }),
  close: (tradeId: string) =>
    api.put(`/paper-trades/${tradeId}/close`).then((res) => {
      invalidateSwrCache('paper-trades:')
      invalidateSwrCache('portfolio:')
      return res
    }),
  placeBasketOrder: (data: {
    underlying: string;
    strategy_name: string;
    legs: Array<{ action: 'BUY' | 'SELL'; type: 'CE' | 'PE' | 'FUT'; strike: number; price?: number; ratio?: number }>;
    lots: number;
    product_type?: string;
    expiry_date?: string;
    idempotency_key?: string;
  }) =>
    api.post('/paper-trades/basket', data).then((res) => {
      invalidateSwrCache('paper-trades:')
      invalidateSwrCache('portfolio:')
      return res
    }),
}

// ===== Portfolio endpoints =====
export const portfolioApi = {
  get: () => swrFetch('portfolio:summary', () => api.get('/portfolio'), { ttlMs: 10000 }),
}

// ===== Backtest endpoints =====
export const backtestApi = {
  run: (data: object) => api.post('/backtest/run', data),
  getResults: (backtestId: string) => api.get(`/backtest/${backtestId}/results`),
  listStrategies: () => api.get('/backtest/strategies'),
}

// ===== Market endpoints =====
const INDICES_CLIENT_CACHE_TTL_MS = 2500

export const _resetIndicesCache = () => {
  invalidateSwrCache('market:indices')
}

export const marketApi = {
  getDashboardBundle: (forceRefresh = false) =>
    swrFetch(
      'market:dashboard-bundle',
      () =>
        api.get('/market/dashboard-bundle', {
          ...(forceRefresh ? { params: { force_refresh: true } } : {}),
        }),
      { ttlMs: 8000, forceRefresh },
    ),
  getRegime: () => swrFetch('market:regime', () => api.get('/market/regime'), { ttlMs: 15000 }),
  getIndices: (forceRefresh = false) =>
    swrFetch('market:indices', () => api.get('/market/indices'), {
      ttlMs: INDICES_CLIENT_CACHE_TTL_MS,
      forceRefresh,
    }),
  getVix: () => swrFetch('market:vix', () => api.get('/market/vix'), { ttlMs: 8000 }),
  getEvents: () => swrFetch('market:events', () => api.get('/market/events'), { ttlMs: 30000 }),
  getSectors: () => swrFetch('market:sectors', () => api.get('/market/sectors'), { ttlMs: 15000 }),
  getSectorRRG: () => swrFetch('market:sectors:rrg', () => api.get('/market/sectors/rrg'), { ttlMs: 30000 }),
  getBreadth: () => swrFetch('market:breadth', () => api.get('/market/breadth'), { ttlMs: 30000 }),
  getFiiDii: () => swrFetch('market:fii-dii', () => api.get('/market/fii-dii'), { ttlMs: 30000 }),
  getHeatmap: () => swrFetch('market:heatmap', () => api.get('/market/heatmap'), { ttlMs: 20000 }),
  getOptions: (symbol: string, expiry?: string) =>
    swrFetch(
      `market:options:${encodeSymbol(symbol)}:${expiry || 'NEAREST'}`,
      () => api.get(`/market/options/${encodeSymbol(symbol)}`, { ...(expiry ? { params: { expiry } } : {}) }),
      { ttlMs: 15000 },
    ),
  getOptionsGex: (symbol: string, expiry?: string) =>
    swrFetch(
      `market:options-gex:${encodeSymbol(symbol)}:${expiry || 'NEAREST'}`,
      () => api.get(`/market/options/${encodeSymbol(symbol)}/gex`, { ...(expiry ? { params: { expiry } } : {}) }),
      { ttlMs: 15000 },
    ),
  computeOptionsPayoff: (data: {
    symbol: string;
    spot_price: number;
    legs: Array<{ action: 'BUY' | 'SELL'; type: 'CE' | 'PE'; strike: number; price: number; ratio?: number }>;
    days_to_expiry: number;
    iv_pct: number;
    lot_size?: number;
    lots?: number;
    dividend_yield?: number;
  }) => api.post('/market/options/payoff', data),
  getFnoBanList: () =>
    swrFetch('market:fno-ban', () => api.get('/market/options/ban-list'), { ttlMs: 60000 }),
  getFutures: (symbol: string, daysToExpiry = 15) =>
    api.get(`/market/futures/${encodeSymbol(symbol)}`, { params: { days_to_expiry: daysToExpiry } }),
  getScreener: (sector?: string, forceRefresh = false) =>
    swrFetch(
      `market:screener:${sector || 'DEFAULT'}`,
      () =>
        api.get('/market/screener', {
          params: { ...(sector && { sector }), force_refresh: forceRefresh },
          timeout: 90000,
          skipRetry: true,
        } as any),
      { ttlMs: 20000, forceRefresh },
    ),
  startScreenerScan: (sector?: string, forceRefresh = true) =>
    api.post('/market/screener/scan', null, {
      params: { ...(sector && { sector }), force_refresh: forceRefresh },
      timeout: 30000,
    }),
  getScreenerScanStatus: (jobId: string) =>
    api.get(`/market/screener/scan/${encodeURIComponent(jobId)}`, {
      timeout: 20000,
      skipRetry: true,
    } as any),
  getBulkScreener: () => api.get('/market/bulk-screener'),
}

// ===== AI endpoints =====
export const aiApi = {
  score: (symbol: string, timeframe = '1d') =>
    api.get(`/ai/score/${encodeSymbol(symbol)}`, { params: { timeframe } }),
  scan: (symbols: string[], timeframe = '1d') =>
    api.get('/ai/scan', { params: { symbols: symbols.join(','), timeframe } }),
  sentiment: (symbol: string) => api.get(`/ml/sentiment/${encodeSymbol(symbol)}`),
  chat: (message: string, symbol?: string) => api.post('/ai/chat', { message, symbol }),
}

// ===== Auth endpoints =====
export const authApi = {
  getConfig: () => api.get('/auth/config'),
  login: (email: string, password: string) =>
    api.post('/auth/login', new URLSearchParams({ username: email, password }), {
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    }),
  register: (email: string, password: string, name: string, date_of_birth?: string) =>
    api.post('/auth/register', { email, password, name, ...(date_of_birth ? { date_of_birth } : {}) }),
  sendRegistrationOtp: (data: { email: string; password: string; name: string; date_of_birth?: string }) =>
    api.post('/auth/send-registration-otp', data),
  verifyRegistrationOtp: (data: { email: string; otp: string }) =>
    api.post('/auth/verify-registration-otp', data),
  googleAuth: (credential: string, date_of_birth?: string) =>
    api.post('/auth/google', { credential, ...(date_of_birth ? { date_of_birth } : {}) }),
  verifyMfaLogin: (data: { challenge_token: string; code: string }) =>
    api.post('/auth/mfa/verify-login', data),
  logout: () => api.post('/auth/logout'),
  getWsTicket: () => api.post<{ ws_ticket: string; expires_in: number }>('/auth/ws-ticket'),
  me: () => api.get('/auth/me'),
  upgrade: () => api.post('/auth/upgrade'),
  exportData: () => api.get('/auth/export-data'),
  deleteAccount: (data: {
    confirm_email: string
    confirmation: string
    password?: string
    totp_code?: string
  }) => api.post('/auth/delete-account', data),
}

// ===== User Preferences endpoints =====
export const preferencesApi = {
  /** Load all saved preferences for the logged-in user */
  get: () => api.get<Record<string, any>>('/preferences/'),
  /** Bulk-upsert preferences. Only allow-listed keys are stored. */
  set: (preferences: Record<string, any>) => api.put('/preferences/', { preferences }),
}

// ===== Subscription endpoints =====
export const subscriptionApi = {
  getStatus: () => api.get('/subscription/status'),
  requestPro: (note?: string) => api.post('/subscription/request-pro', { note }),
  checkout: (data: { payment_method: string; payment_reference: string; amount?: number; currency?: string }) =>
    api.post('/subscription/checkout', data),
}

// ===== Admin endpoints =====
export const adminApi = {
  listUsers: () => api.get('/admin/users'),
  approvePro: (userId: string) => api.post(`/admin/users/${userId}/approve-pro`),
  rejectPro: (userId: string) => api.post(`/admin/users/${userId}/reject-pro`),
  revokePro: (userId: string) => api.post(`/admin/users/${userId}/revoke-pro`),
  setAdmin: (userId: string, is_admin: boolean) => api.post(`/admin/users/${userId}/set-admin`, { is_admin }),
  revokeSessions: (userId: string) => api.post(`/admin/users/${userId}/revoke-sessions`),
  getMfaStatus: () => api.get('/admin/mfa/status'),
  startMfaEnroll: () => api.post('/admin/mfa/enroll/start'),
  confirmMfaEnroll: (data: { setup_token: string; code: string }) => api.post('/admin/mfa/enroll/confirm', data),
  stepUpMfa: (code: string) => api.post('/admin/mfa/step-up', { code }),
  disableMfa: (data: { password: string; code: string }) => api.post('/admin/mfa/disable', data),
  getAlertsHub: (params?: {
    category?: string
    severity?: string
    unseen_only?: boolean
    status_filter?: string
    search?: string
    limit?: number
  }) => api.get('/admin/alerts-hub', { params }),
  markAlertsHubSeen: () => api.post('/admin/alerts-hub/mark-seen'),
  acknowledgeAlertsHub: (data: {
    alert_id?: string
    action?: 'ACKNOWLEDGE' | 'RESOLVE'
    mark_all?: boolean
  }) => api.post('/admin/alerts-hub/acknowledge', data),
  broadcastNotice: (data: { title: string; message: string; priority?: string }) =>
    api.post('/admin/broadcast-notice', data),
  getDrStatus: () => api.get('/admin/dr/status'),
  createDrBackup: () => api.post('/admin/dr/backup'),
  verifyDrBackup: () => api.post('/admin/dr/verify'),
  getModelVaultStatus: () => api.get('/admin/models/status'),
  getModelsScorecard: () => api.get('/admin/models/scorecard'),
  toggleAutoLearning: (enabled: boolean) => api.post('/admin/models/auto-learning/toggle', { enabled }),
  runAutoLearningNow: () => api.post('/admin/models/auto-learning/run-now'),
  verifyModelVault: (tag: string) => api.post(`/admin/models/verify/${encodeURIComponent(tag)}`),
  backupModelVault: (tag: string, notes = '') => api.post('/admin/models/backup', { tag, notes }),
  rollbackModelVault: (tag: string) => api.post('/admin/models/rollback', { tag }),
}

// ===== Sentinel Watchdog endpoints =====
export const sentinelApi = {
  getStatus: () => api.get('/sentinel/status'),
  getIncidents: () => api.get('/sentinel/incidents'),
  auditNow: () => api.post('/sentinel/audit-now'),
  resolveIncident: (incidentId: string) => api.post(`/sentinel/resolve/${incidentId}`),
}

// ===== System Validator & Cybersecurity Scanner endpoints =====
export const validatorApi = {
  getStatus: () => api.get('/validator/status'),
  getHistory: () => api.get('/validator/history'),
  runAll: () => api.post('/validator/run'),
  runSingle: (testId: string) => api.post(`/validator/run/${testId}`),
  getParadigms: () => api.get('/validator/paradigms'),
  probeCustom: (data: { method: string; endpoint: string; payload?: any; headers?: any }) =>
    api.post('/validator/probe-custom', data),
}

// ===== System Settings & Fyers Mobile Token endpoints =====
export const settingsApi = {
  getAll: () => api.get('/settings/'),
  update: (values: Record<string, any>) => api.put('/settings/', { values }),
  getFyersStatus: () => api.get('/settings/fyers/status'),
  getFyersAuthUrl: () => api.get('/settings/fyers/auth-url'),
  updateFyersToken: (authInput: string) => api.post('/settings/fyers/update-token', { auth_input: authInput }),
}

// ===== Real-Time Presence & Live Users Online endpoints =====
export const presenceApi = {
  heartbeat: (data: any) => api.post('/presence/heartbeat', data),
  leave: (data: any) => api.post('/presence/leave', data),
  getCount: () => api.get('/presence/count'),
  getUsers: () => api.get('/presence/users'),
}

// ===== Health & SRE Telemetry endpoints =====
export const healthApi = {
  getLive: () => api.get('/health/live'),
  getReady: () => api.get('/health/ready'),
}

// ===== 11-Day Swing Trade Audit & Excel Tracker endpoints =====
export const swingAuditApi = {
  getCurrentCycle: () => api.get('/swing-audit/current-cycle'),
  track: (data: {
    symbol: string;
    buy_price: number;
    target_price: number;
    stop_loss: number;
    target_1?: number;
    target_2?: number;
    target_3?: number;
    reward_to_risk?: number;
    total_score?: number;
    company_name?: string;
    recommendation_date?: string;
    allocated_capital?: number;
    user_bought?: boolean;
    user_buy_price?: number;
    notes?: string;
  }) => api.post('/swing-audit/track', data),
  sync: (runScan: boolean = false) => api.post(`/swing-audit/sync${runScan ? '?run_scan=true' : ''}`),
  listFiles: () => api.get<{ files: any[]; count: number }>(`/swing-audit/files?t=${Date.now()}`),
  downloadLatestUrl: () => `/api/swing-audit/download-latest?t=${Date.now()}`,
  downloadLatestDirectFileUrl: () => `/api/swing-audit/download-latest-file?t=${Date.now()}`,
  downloadFileUrl: (filename: string) => `/api/swing-audit/download/${encodeURIComponent(filename)}?t=${Date.now()}`,
  downloadLatestExcel: () =>
    downloadBlobFile(
      () => api.get(`/swing-audit/download-latest?t=${Date.now()}`, { 
        responseType: 'blob',
        headers: { 'Cache-Control': 'no-cache, no-store', 'Pragma': 'no-cache' }
      }),
      'Swing_Trade_Audit_Latest.xlsx'
    ),
  downloadArchiveExcel: (filename: string) =>
    downloadBlobFile(
      () => api.get(`/swing-audit/download/${encodeURIComponent(filename)}?t=${Date.now()}`, { 
        responseType: 'blob',
        headers: { 'Cache-Control': 'no-cache, no-store', 'Pragma': 'no-cache' }
      }),
      filename.endsWith('.xlsx') ? filename : `${filename}.xlsx`
    ),
  rolloverCycle: (squareOffRemaining: boolean = true) =>
    api.post('/swing-audit/cycle/rollover', null, { params: { square_off_remaining: squareOffRemaining } }),
}

export const scannerApi = {
  getIntraday: (limit = 12) => api.get('/scanner/intraday', { params: { limit } }),
  getFutures: (limit = 12) => api.get('/scanner/futures', { params: { limit } }),
  getOptions: (limit = 10) => api.get('/scanner/options', { params: { limit } }),
  getInstitutional: (timeframe = '1d', limit = 20) =>
    api.get('/scanner/institutional', { params: { timeframe, limit } }),
}

/**
 * Triggers a file download using either an Axios request returning a Blob or a Blob directly.
 * Handles filename extraction from Content-Disposition header, object URL creation/revocation,
 * and decodes error payloads if the server returned a JSON error (e.g. 404/500).
 */
export async function downloadBlobFile(
  target: (() => Promise<any>) | Blob,
  fallbackFilename: string = 'download.xlsx',
  contentDisposition?: string
): Promise<string> {
  try {
    let blob: Blob
    let disposition = contentDisposition

    if (typeof target === 'function') {
      const response = await target()
      blob = response.data instanceof Blob ? response.data : new Blob([response.data])
      disposition = disposition || response.headers?.['content-disposition'] || response.headers?.['Content-Disposition']
    } else if (target instanceof Blob) {
      blob = target
    } else {
      blob = new Blob([target])
    }

    // Check if the response is actually an error JSON masquerading as a blob
    if (blob.type === 'application/json') {
      const text = await blob.text()
      try {
        const errorJson = JSON.parse(text)
        throw new Error(errorJson.detail || 'Failed to download file from server.')
      } catch (parseErr: any) {
        if (parseErr.message && !parseErr.message.includes('JSON')) throw parseErr
        throw new Error(text || 'Failed to download file from server.')
      }
    }

    // Extract filename from Content-Disposition header if present
    let filename = fallbackFilename
    if (disposition) {
      const match = disposition.match(/filename[^;=\n]*=((['"]).*?\2|[^;\n]*)/)
      if (match && match[1]) {
        filename = match[1].replace(/['"]/g, '').trim()
      }
    }

    // Trigger browser download via temporary anchor element
    const url = window.URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.setAttribute('download', filename)
    document.body.appendChild(link)
    link.click()
    document.body.removeChild(link)
    window.URL.revokeObjectURL(url)

    return filename
  } catch (err: any) {
    if (err.response && err.response.data && err.response.data instanceof Blob) {
      try {
        const text = await err.response.data.text()
        const errorJson = JSON.parse(text)
        throw new Error(errorJson.detail || `Server error (${err.response.status}): ${text}`)
      } catch (e: any) {
        if (e.message && !e.message.includes('JSON')) throw e
      }
    }
    const message = err.response?.data?.detail || err.message || 'Failed to download file.'
    throw new Error(message)
  }
}

export default api

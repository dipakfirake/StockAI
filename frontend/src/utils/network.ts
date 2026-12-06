/**
 * Shared client network, offline-resilience, backoff, and cookie helpers.
 */

export function isBrowserOnline(): boolean {
  if (typeof navigator === 'undefined') return true
  return navigator.onLine !== false
}

export function isNetworkErrorLike(err: any): boolean {
  if (!isBrowserOnline()) return true
  if (!err) return false
  if (!err.response) {
    const code = String(err.code || '')
    const msg = String(err.message || '')
    if (
      code === 'ERR_NETWORK' ||
      code === 'ECONNABORTED' ||
      code === 'ERR_INTERNET_DISCONNECTED' ||
      code === 'ERR_NAME_NOT_RESOLVED' ||
      msg.includes('Network Error') ||
      msg.includes('Failed to fetch') ||
      msg.includes('Load failed') ||
      err.name === 'TypeError'
    ) {
      return true
    }
  }
  return false
}

export function nextBackoffMs(attempt: number, baseMs = 5000, maxMs = 60000): number {
  const step = Math.max(0, attempt - 1)
  return Math.min(maxMs, Math.round(baseMs * Math.pow(2, step)))
}

export function readCookieValue(name: string): string | null {
  if (typeof document === 'undefined' || !document.cookie) return null
  const prefix = `${name}=`
  const parts = document.cookie.split(';')
  for (const part of parts) {
    const trimmed = part.trim()
    if (trimmed.startsWith(prefix)) {
      try {
        return decodeURIComponent(trimmed.slice(prefix.length))
      } catch {
        return trimmed.slice(prefix.length)
      }
    }
  }
  return null
}

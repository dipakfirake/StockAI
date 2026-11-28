/**
 * Lightweight Stale-While-Revalidate (SWR) & Single-Flight Request Cache.
 *
 * Eliminates duplicate concurrent network requests, isolates object references via
 * circular-safe response cloning, and enables instant tab/route switches while
 * preserving strict invalidation after user mutations.
 */

interface CacheEntry<T> {
  value: T
  storedAt: number
}

const _responseCache = new Map<string, CacheEntry<any>>()
const _inFlightPromises = new Map<string, Promise<any>>()
const MAX_CACHE_ENTRIES = 120

const nowMs = (): number => {
  if (typeof performance !== 'undefined' && typeof performance.now === 'function') {
    return performance.now()
  }
  return Date.now()
}

export function cloneResponseSafe<T>(res: T): T {
  if (!res || typeof res !== 'object') return res
  const obj: any = res
  try {
    return {
      ...obj,
      data: obj.data !== undefined ? JSON.parse(JSON.stringify(obj.data)) : obj.data,
    }
  } catch {
    let clonedData = obj.data
    if (Array.isArray(obj.data)) {
      clonedData = [...obj.data]
    } else if (obj.data && typeof obj.data === 'object') {
      clonedData = { ...obj.data }
    }
    return {
      ...obj,
      data: clonedData,
    }
  }
}

export async function swrFetch<T>(
  key: string,
  fetcher: () => Promise<T>,
  options?: { ttlMs?: number; forceRefresh?: boolean },
): Promise<T> {
  const ttlMs = options?.ttlMs ?? 10000
  const forceRefresh = Boolean(options?.forceRefresh)
  const current = nowMs()

  if (!forceRefresh && ttlMs > 0) {
    const cached = _responseCache.get(key)
    if (cached && current - cached.storedAt < ttlMs) {
      return cloneResponseSafe(cached.value)
    }
  }

  if (!forceRefresh) {
    const existing = _inFlightPromises.get(key)
    if (existing) {
      const res = await existing
      return cloneResponseSafe(res)
    }
  }

  const reqPromise = fetcher()
    .then((res) => {
      if (_responseCache.size >= MAX_CACHE_ENTRIES) {
        const oldestKey = _responseCache.keys().next().value
        if (oldestKey !== undefined) {
          _responseCache.delete(oldestKey)
        }
      }
      _responseCache.set(key, { value: res, storedAt: nowMs() })
      _inFlightPromises.delete(key)
      return res
    })
    .catch((err) => {
      _inFlightPromises.delete(key)
      throw err
    })

  _inFlightPromises.set(key, reqPromise)
  const result = await reqPromise
  return cloneResponseSafe(result)
}

export function invalidateSwrCache(prefix?: string): void {
  if (!prefix) {
    _responseCache.clear()
    _inFlightPromises.clear()
    return
  }
  for (const key of Array.from(_responseCache.keys())) {
    if (key.startsWith(prefix)) {
      _responseCache.delete(key)
    }
  }
  for (const key of Array.from(_inFlightPromises.keys())) {
    if (key.startsWith(prefix)) {
      _inFlightPromises.delete(key)
    }
  }
}

export function getSwrCacheSize(): number {
  return _responseCache.size
}

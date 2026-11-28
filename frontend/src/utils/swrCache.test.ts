import { describe, it, expect, vi, beforeEach } from 'vitest'
import { swrFetch, invalidateSwrCache, getSwrCacheSize, cloneResponseSafe } from './swrCache'

describe('swrCache utility', () => {
  beforeEach(() => {
    invalidateSwrCache()
  })

  it('coalesces concurrent in-flight requests into one network call', async () => {
    let resolveFn!: (val: any) => void
    const fetcher = vi.fn<[], Promise<any>>(
      () =>
        new Promise<any>((resolve) => {
          resolveFn = resolve
        }),
    )

    const p1 = swrFetch<any>('market:dashboard-bundle', fetcher, { ttlMs: 8000 })
    const p2 = swrFetch<any>('market:dashboard-bundle', fetcher, { ttlMs: 8000 })

    resolveFn({ data: { indices: [{ symbol: '^NSEI', price: 24500 }] } })

    const [r1, r2] = await Promise.all([p1, p2])
    expect(fetcher).toHaveBeenCalledTimes(1)
    expect(r1.data.indices[0].price).toBe(24500)
    expect(r2.data.indices[0].price).toBe(24500)

    r1.data.indices[0].price = 1
    expect(r2.data.indices[0].price).toBe(24500)
  })

  it('serves cached values within TTL and invalidates matching prefixes only', async () => {
    const alertsFetcher = vi.fn().mockResolvedValue({ data: { alerts: [{ id: 1 }] } })
    const watchlistFetcher = vi.fn().mockResolvedValue({ data: { items: ['RELIANCE.NS'] } })

    await swrFetch('alerts:list', alertsFetcher, { ttlMs: 10000 })
    await swrFetch('alerts:list', alertsFetcher, { ttlMs: 10000 })
    await swrFetch('watchlist:list', watchlistFetcher, { ttlMs: 10000 })

    expect(alertsFetcher).toHaveBeenCalledTimes(1)
    expect(watchlistFetcher).toHaveBeenCalledTimes(1)
    expect(getSwrCacheSize()).toBe(2)

    invalidateSwrCache('alerts:')
    expect(getSwrCacheSize()).toBe(1)

    await swrFetch('watchlist:list', watchlistFetcher, { ttlMs: 10000 })
    expect(watchlistFetcher).toHaveBeenCalledTimes(1)

    await swrFetch('alerts:list', alertsFetcher, { ttlMs: 10000 })
    expect(alertsFetcher).toHaveBeenCalledTimes(2)
  })

  it('bypasses cache when forceRefresh is true and recovers from rejections', async () => {
    const fetcher = vi
      .fn()
      .mockRejectedValueOnce(new Error('Upstream down'))
      .mockResolvedValueOnce({ data: { ok: 1 } })
      .mockResolvedValueOnce({ data: { ok: 2 } })

    await expect(swrFetch<any>('stocks:insight:RELIANCE', fetcher, { ttlMs: 10000 })).rejects.toThrow('Upstream down')

    const firstOk = await swrFetch<any>('stocks:insight:RELIANCE', fetcher, { ttlMs: 10000 })
    expect(firstOk.data.ok).toBe(1)

    const forcedOk = await swrFetch<any>('stocks:insight:RELIANCE', fetcher, { ttlMs: 10000, forceRefresh: true })
    expect(forcedOk.data.ok).toBe(2)
    expect(fetcher).toHaveBeenCalledTimes(3)
  })

  it('clones objects with circular metadata safely without throwing', () => {
    const payload: any = { status: 200, data: { items: [1, 2, 3] } }
    payload.self = payload
    const cloned = cloneResponseSafe(payload)
    expect(cloned.status).toBe(200)
    expect(cloned.data.items).toEqual([1, 2, 3])
    cloned.data.items.push(4)
    expect(payload.data.items).toEqual([1, 2, 3])
  })
})

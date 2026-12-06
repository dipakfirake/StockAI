import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { isBrowserOnline, isNetworkErrorLike, nextBackoffMs, readCookieValue } from './network'

describe('network helpers: offline guards, backoff, and CSRF cookie extraction', () => {
  beforeEach(() => {
    vi.unstubAllGlobals()
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('detects browser online and offline status accurately', () => {
    vi.stubGlobal('navigator', { onLine: true })
    expect(isBrowserOnline()).toBe(true)

    vi.stubGlobal('navigator', { onLine: false })
    expect(isBrowserOnline()).toBe(false)
  })

  it('classifies transient network disconnects vs HTTP API errors', () => {
    vi.stubGlobal('navigator', { onLine: true })
    expect(isNetworkErrorLike({ code: 'ERR_NETWORK', message: 'Network Error' })).toBe(true)
    expect(isNetworkErrorLike({ code: 'ERR_INTERNET_DISCONNECTED' })).toBe(true)
    expect(isNetworkErrorLike({ code: 'ERR_NAME_NOT_RESOLVED' })).toBe(true)
    expect(isNetworkErrorLike({ response: { status: 404 } })).toBe(false)
    expect(isNetworkErrorLike({ response: { status: 500 } })).toBe(false)

    vi.stubGlobal('navigator', { onLine: false })
    expect(isNetworkErrorLike({ response: { status: 500 } })).toBe(true)
  })

  it('computes bounded exponential backoff delays', () => {
    expect(nextBackoffMs(1, 5000, 60000)).toBe(5000)
    expect(nextBackoffMs(2, 5000, 60000)).toBe(10000)
    expect(nextBackoffMs(3, 5000, 60000)).toBe(20000)
    expect(nextBackoffMs(4, 5000, 60000)).toBe(40000)
    expect(nextBackoffMs(5, 5000, 60000)).toBe(60000)
  })

  it('parses CSRF cookie values safely from document.cookie', () => {
    vi.stubGlobal('document', { cookie: 'other=1; stockai_csrf_token=tok%2B123%3D; another=2' })
    expect(readCookieValue('stockai_csrf_token')).toBe('tok+123=')
    expect(readCookieValue('missing_cookie')).toBeNull()
  })
})

import { afterEach, describe, expect, it, vi } from 'vitest'
import { request } from './http'

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('request headers 合并', () => {
  it('额外 headers 不能覆盖默认 Accept、Authorization、Content-Type', async () => {
    const fetchMock = vi.fn(
      async (_input: RequestInfo | URL, _init?: RequestInit) =>
        new Response(JSON.stringify({ ok: true }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        }),
    )
    vi.stubGlobal('fetch', fetchMock)

    await request('/test', {
      token: 'real-token',
      body: { message: 'hi' },
      headers: {
        Accept: 'text/plain',
        Authorization: 'Bearer forged',
        'Content-Type': 'text/plain',
        'Idempotency-Key': 'key-1',
      },
    })

    const headers = new Headers(fetchMock.mock.calls[0]?.[1]?.headers)
    expect(headers.get('Accept')).toBe('application/json')
    expect(headers.get('Authorization')).toBe('Bearer real-token')
    expect(headers.get('Content-Type')).toBe('application/json')
    expect(headers.get('Idempotency-Key')).toBe('key-1')
  })

  it('保留额外 header 且不影响原有调用行为', async () => {
    const fetchMock = vi.fn(
      async (_input: RequestInfo | URL, _init?: RequestInit) =>
        new Response(JSON.stringify({ ok: true }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        }),
    )
    vi.stubGlobal('fetch', fetchMock)

    const data = await request<{ ok: boolean }>('/test')
    expect(data).toEqual({ ok: true })
    expect(fetchMock.mock.calls[0]?.[0]).toBe('/api/v1/test')
    expect(fetchMock.mock.calls[0]?.[1]?.method).toBeUndefined()
  })
})

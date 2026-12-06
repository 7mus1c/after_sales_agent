import { describe, expect, it, vi } from 'vitest'
import type { AuthenticatedRequest } from '../../shared/http'
import { createExchange, getExchange } from './api'

const SIGNAL = new AbortController().signal

describe('exchanges api', () => {
  it('createExchange 使用 POST 并携带幂等键', async () => {
    const api = vi.fn(async () => ({ id: 'ex-1' }))
    await createExchange(
      api as unknown as AuthenticatedRequest,
      {
        order_id: 'o-1',
        sku: 'SKU-RED',
        target_product_id: 'p-2',
        target_sku: 'SKU-BLUE',
        quantity: 2,
        reason: '颜色不喜欢',
      },
      'key-1',
      SIGNAL,
    )
    expect(api).toHaveBeenCalledWith('/exchanges', {
      method: 'POST',
      body: {
        order_id: 'o-1',
        sku: 'SKU-RED',
        target_product_id: 'p-2',
        target_sku: 'SKU-BLUE',
        quantity: 2,
        reason: '颜色不喜欢',
      },
      headers: { 'Idempotency-Key': 'key-1' },
      signal: SIGNAL,
    })
  })

  it('getExchange 对 exchange_id 做 URL 编码', async () => {
    const api = vi.fn(async () => ({ id: 'ex-1' }))
    await getExchange(api as unknown as AuthenticatedRequest, 'ex/1', SIGNAL)
    expect(api).toHaveBeenCalledWith('/exchanges/ex%2F1', { signal: SIGNAL })
  })
})

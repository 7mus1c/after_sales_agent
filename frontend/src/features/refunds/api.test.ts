import { describe, expect, it, vi } from 'vitest'
import type { AuthenticatedRequest } from '../../shared/http'
import { createRefund, getRefund, listRefunds } from './api'

const SIGNAL = new AbortController().signal

describe('refunds api', () => {
  it('createRefund 使用 POST、Decimal 字符串金额与稳定幂等键', async () => {
    const api = vi.fn(async () => ({ id: 'r-1' }))
    await createRefund(
      api as unknown as AuthenticatedRequest,
      { order_id: 'o-1', amount: '99.00', reason: '商品破损' },
      'key-1',
      SIGNAL,
    )
    expect(api).toHaveBeenCalledWith('/refunds', {
      method: 'POST',
      body: { order_id: 'o-1', amount: '99.00', reason: '商品破损' },
      headers: { 'Idempotency-Key': 'key-1' },
      signal: SIGNAL,
    })
  })

  it('listRefunds 拼装分页参数', async () => {
    const api = vi.fn(async () => [])
    await listRefunds(api as unknown as AuthenticatedRequest, { page: 3, pageSize: 20 }, SIGNAL)
    expect(api).toHaveBeenCalledWith('/refunds?page=3&page_size=20', { signal: SIGNAL })
  })

  it('getRefund 对 refund_id 做 URL 编码', async () => {
    const api = vi.fn(async () => ({ id: 'r-1' }))
    await getRefund(api as unknown as AuthenticatedRequest, 'r/1', SIGNAL)
    expect(api).toHaveBeenCalledWith('/refunds/r%2F1', { signal: SIGNAL })
  })
})

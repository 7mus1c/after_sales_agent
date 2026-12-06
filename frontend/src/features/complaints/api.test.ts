import { describe, expect, it, vi } from 'vitest'
import type { AuthenticatedRequest } from '../../shared/http'
import {
  createComplaint,
  escalateComplaint,
  getComplaint,
  listComplaintActions,
  listComplaints,
} from './api'

const SIGNAL = new AbortController().signal

describe('complaints api', () => {
  it('createComplaint 使用 POST 与真实请求体', async () => {
    const api = vi.fn(async () => ({ id: 'c-1' }))
    await createComplaint(
      api as unknown as AuthenticatedRequest,
      {
        title: '客服态度差',
        description: '沟通中多次被挂断',
        level: 'high',
        order_id: 'o-1',
      },
      SIGNAL,
    )
    expect(api).toHaveBeenCalledWith('/complaints', {
      method: 'POST',
      body: {
        title: '客服态度差',
        description: '沟通中多次被挂断',
        level: 'high',
        order_id: 'o-1',
      },
      signal: SIGNAL,
    })
  })

  it('listComplaints 拼装分页参数', async () => {
    const api = vi.fn(async () => [])
    await listComplaints(api as unknown as AuthenticatedRequest, { page: 2, pageSize: 20 }, SIGNAL)
    expect(api).toHaveBeenCalledWith('/complaints?page=2&page_size=20', { signal: SIGNAL })
  })

  it('getComplaint 与 actions 使用真实路径', async () => {
    const api = vi.fn(async () => ({}))
    await getComplaint(api as unknown as AuthenticatedRequest, 'c/1', SIGNAL)
    await listComplaintActions(api as unknown as AuthenticatedRequest, 'c/1', SIGNAL)
    expect(api).toHaveBeenNthCalledWith(1, '/complaints/c%2F1', { signal: SIGNAL })
    expect(api).toHaveBeenNthCalledWith(2, '/complaints/c%2F1/actions', { signal: SIGNAL })
  })

  it('escalateComplaint 传递原因与新等级', async () => {
    const api = vi.fn(async () => ({}))
    await escalateComplaint(
      api as unknown as AuthenticatedRequest,
      'c-1',
      { reason: '影响扩大', new_level: 'critical' },
      SIGNAL,
    )
    expect(api).toHaveBeenCalledWith('/complaints/c-1/escalate', {
      method: 'POST',
      body: { reason: '影响扩大', new_level: 'critical' },
      signal: SIGNAL,
    })
  })
})

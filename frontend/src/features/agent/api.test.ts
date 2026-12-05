import { describe, expect, it, vi } from 'vitest'
import type { AuthenticatedRequest } from '../../shared/http'
import { createAgentRun, getAgentRun } from './api'

describe('agent api', () => {
  it('createAgentRun 使用真实后端路径与请求结构', async () => {
    const api = vi.fn(async () => ({ run_id: 'run-1', status: 'queued' }))
    const signal = new AbortController().signal

    const result = await createAgentRun(
      api as unknown as AuthenticatedRequest,
      '查询我的工单',
      'key-1',
      signal,
    )

    expect(result).toEqual({ run_id: 'run-1', status: 'queued' })
    expect(api).toHaveBeenCalledWith('/agent/runs', {
      method: 'POST',
      body: { message: '查询我的工单' },
      headers: { 'Idempotency-Key': 'key-1' },
      signal,
    })
  })

  it('getAgentRun 使用 GET 并传递 signal', async () => {
    const api = vi.fn(async () => ({ run_id: 'run-1', result: '回答' }))
    const signal = new AbortController().signal

    await getAgentRun(api as unknown as AuthenticatedRequest, 'run/1', signal)

    expect(api).toHaveBeenCalledWith('/agent/runs/run%2F1', { signal })
  })
})

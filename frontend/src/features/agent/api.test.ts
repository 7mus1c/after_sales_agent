import { describe, expect, it, vi } from 'vitest'
import type { AuthenticatedRequest } from '../../shared/http'
import {
  approveApproval,
  cancelApproval,
  createAgentRun,
  getAgentRun,
  getApproval,
  listApprovals,
  rejectApproval,
} from './api'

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

describe('approval api', () => {
  const SIGNAL = new AbortController().signal

  it('listApprovals 拼装分页、状态与 Run 过滤参数', async () => {
    const api = vi.fn(async () => [])
    await listApprovals(
      api as unknown as AuthenticatedRequest,
      { page: 2, pageSize: 20, status: 'pending', runId: 'run/1' },
      SIGNAL,
    )
    expect(api).toHaveBeenCalledWith(
      '/agent/approvals?page=2&page_size=20&status=pending&run_id=run%2F1',
      { signal: SIGNAL },
    )
  })

  it('listApprovals 不传状态时不拼 status 与 run_id', async () => {
    const api = vi.fn(async () => [])
    await listApprovals(
      api as unknown as AuthenticatedRequest,
      { page: 1, pageSize: 20, status: null, runId: null },
      SIGNAL,
    )
    expect(api).toHaveBeenCalledWith('/agent/approvals?page=1&page_size=20', { signal: SIGNAL })
  })

  it('getApproval 对 approval_id 做 URL 编码', async () => {
    const api = vi.fn(async () => ({ approval_id: 'a-1' }))
    await getApproval(api as unknown as AuthenticatedRequest, 'a/1', SIGNAL)
    expect(api).toHaveBeenCalledWith('/agent/approvals/a%2F1', { signal: SIGNAL })
  })

  it('approveApproval 使用 POST 且不构造请求体', async () => {
    const api = vi.fn(async () => ({ approval_id: 'a-1' }))
    await approveApproval(api as unknown as AuthenticatedRequest, 'a-1', SIGNAL)
    expect(api).toHaveBeenCalledWith('/agent/approvals/a-1/approve', {
      method: 'POST',
      signal: SIGNAL,
    })
  })

  it('rejectApproval 传递可选 reason', async () => {
    const api = vi.fn(async () => ({ approval_id: 'a-1' }))
    await rejectApproval(api as unknown as AuthenticatedRequest, 'a-1', '金额超标', SIGNAL)
    expect(api).toHaveBeenCalledWith('/agent/approvals/a-1/reject', {
      method: 'POST',
      body: { reason: '金额超标' },
      signal: SIGNAL,
    })
  })

  it('rejectApproval 没有 reason 时不发送无意义请求体', async () => {
    const api = vi.fn(async () => ({ approval_id: 'a-1' }))
    await rejectApproval(api as unknown as AuthenticatedRequest, 'a-1', undefined, SIGNAL)
    expect(api).toHaveBeenCalledWith('/agent/approvals/a-1/reject', {
      method: 'POST',
      body: undefined,
      signal: SIGNAL,
    })
  })

  it('cancelApproval 使用 POST 且不构造请求体', async () => {
    const api = vi.fn(async () => ({ approval_id: 'a-1' }))
    await cancelApproval(api as unknown as AuthenticatedRequest, 'a-1', SIGNAL)
    expect(api).toHaveBeenCalledWith('/agent/approvals/a-1/cancel', {
      method: 'POST',
      signal: SIGNAL,
    })
  })
})

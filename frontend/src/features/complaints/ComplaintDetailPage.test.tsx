// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '../../shared/http'
import type { Complaint, ComplaintAction } from './types'
import { ComplaintDetailPage } from './ComplaintDetailPage'

const mocks = vi.hoisted(() => ({
  getComplaint: vi.fn(),
  listComplaintActions: vi.fn(),
  escalateComplaint: vi.fn(),
}))

const session = vi.hoisted(() => ({
  api: {},
  token: 'test-token',
  onUnauthorized: vi.fn(),
}))

vi.mock('./api', () => ({
  getComplaint: mocks.getComplaint,
  listComplaintActions: mocks.listComplaintActions,
  escalateComplaint: mocks.escalateComplaint,
}))
vi.mock('../auth/session', () => ({ useSession: () => session }))

const API = session.api

const COMPLAINT: Complaint = {
  id: 'c-1',
  order_id: 'o-1',
  ticket_id: null,
  created_by: 'user-1',
  assignee_id: null,
  title: '客服态度差',
  description: '沟通中多次被挂断',
  level: 'medium',
  status: 'open',
  escalation_reason: null,
  created_at: '2026-12-06T03:00:00Z',
  updated_at: '2026-12-06T03:00:00Z',
}

const CREATED_ACTION: ComplaintAction = {
  id: 'act-1',
  action_type: 'created',
  actor_id: 'user-1',
  reason: null,
  from_level: null,
  to_level: null,
  detail: null,
  created_at: '2026-12-06T03:00:00Z',
}

const ESCALATED_ACTION: ComplaintAction = {
  id: 'act-2',
  action_type: 'escalated',
  actor_id: 'user-2',
  reason: '影响扩大',
  from_level: 'medium',
  to_level: 'high',
  detail: null,
  created_at: '2026-12-06T04:00:00Z',
}

function renderPage(url = '/complaints/c-1') {
  return render(
    <MemoryRouter initialEntries={[url]}>
      <Routes>
        <Route path="/complaints/:complaintId" element={<ComplaintDetailPage />} />
      </Routes>
    </MemoryRouter>,
  )
}

async function escalateTo(level: string, reason: string) {
  fireEvent.change(screen.getByTestId('complaint-escalate-level'), { target: { value: level } })
  fireEvent.change(screen.getByTestId('complaint-escalate-reason'), { target: { value: reason } })
  await act(async () => {
    fireEvent.submit(screen.getByTestId('complaint-escalate-form'))
  })
}

beforeEach(() => {
  mocks.getComplaint.mockReset().mockResolvedValue(COMPLAINT)
  mocks.listComplaintActions.mockReset().mockResolvedValue([CREATED_ACTION])
  mocks.escalateComplaint.mockReset().mockResolvedValue({
    ...COMPLAINT,
    level: 'high',
    escalation_reason: '影响扩大',
  })
})

afterEach(() => cleanup())

describe('ComplaintDetailPage', () => {
  it('展示投诉等级、状态与操作审计记录', async () => {
    mocks.getComplaint.mockResolvedValue({
      ...COMPLAINT,
      escalation_reason: '客户要求升级',
    })
    mocks.listComplaintActions.mockResolvedValue([CREATED_ACTION, ESCALATED_ACTION])
    renderPage()
    const detail = await screen.findByTestId('complaint-detail')
    expect(mocks.getComplaint).toHaveBeenCalledWith(API, 'c-1', expect.any(AbortSignal))
    expect(mocks.listComplaintActions).toHaveBeenCalledWith(API, 'c-1', expect.any(AbortSignal))
    expect(screen.getByTestId('complaint-level').textContent).toBe('普通')
    expect(screen.getByTestId('complaint-status').textContent).toBe('待处理')
    expect(screen.getByRole('heading', { name: '客服态度差' })).toBeDefined()
    expect(detail.textContent).toContain('沟通中多次被挂断')
    expect(detail.textContent).toContain('客户要求升级')
    const actions = screen.getByTestId('complaint-actions')
    expect(actions.querySelectorAll('li')).toHaveLength(2)
    expect(actions.textContent).toContain('创建投诉')
    expect(actions.textContent).toContain('升级投诉')
    expect(actions.textContent).toContain('影响扩大')
    expect(actions.textContent).toContain('普通 → 高')
  })

  it('升级后重新拉取服务端详情与审计，不使用本地等级', async () => {
    mocks.getComplaint
      .mockResolvedValueOnce(COMPLAINT)
      .mockResolvedValueOnce({ ...COMPLAINT, level: 'high', escalation_reason: '影响扩大' })
    mocks.listComplaintActions
      .mockResolvedValueOnce([CREATED_ACTION])
      .mockResolvedValueOnce([CREATED_ACTION, ESCALATED_ACTION])
    renderPage()
    await screen.findByTestId('complaint-detail')
    await escalateTo('high', '影响扩大')

    await waitFor(() => expect(mocks.escalateComplaint).toHaveBeenCalledTimes(1))
    const [api, id, body] = mocks.escalateComplaint.mock.calls[0]
    expect(api).toBe(API)
    expect(id).toBe('c-1')
    expect(body).toEqual({ reason: '影响扩大', new_level: 'high' })

    await waitFor(() => expect(mocks.getComplaint).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(mocks.listComplaintActions).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(screen.getByTestId('complaint-level').textContent).toBe('高'))
    expect(screen.getByTestId('complaint-actions').querySelectorAll('li')).toHaveLength(2)
    expect(screen.getByTestId('complaint-escalation-reason').textContent).toContain('影响扩大')
  })

  it('409 冲突时提示并刷新服务端数据', async () => {
    mocks.escalateComplaint.mockRejectedValue(new ApiError('等级冲突', 409))
    renderPage()
    await screen.findByTestId('complaint-detail')
    await escalateTo('high', '影响扩大')
    const error = await screen.findByTestId('complaint-escalate-error')
    expect(error.textContent).toContain('已刷新为服务端最新数据')
    await waitFor(() => expect(mocks.getComplaint).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(mocks.listComplaintActions).toHaveBeenCalledTimes(2))
  })

  it('已是最高等级时不再展示升级表单', async () => {
    mocks.getComplaint.mockResolvedValue({ ...COMPLAINT, level: 'critical' })
    renderPage()
    expect(await screen.findByTestId('complaint-escalate-none')).toBeDefined()
    expect(screen.queryByTestId('complaint-escalate-form')).toBeNull()
  })

  it('详情加载失败展示错误与重试', async () => {
    mocks.getComplaint.mockRejectedValue(new Error('投诉不存在'))
    renderPage()
    expect(await screen.findByText('投诉不存在')).toBeDefined()
    expect(screen.getByText('重试')).toBeDefined()
  })
})

// @vitest-environment jsdom
import { cleanup, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Complaint } from './types'
import { ComplaintListPage } from './ComplaintListPage'

const mocks = vi.hoisted(() => ({ listComplaints: vi.fn() }))

const session = vi.hoisted(() => ({
  api: {},
  token: 'test-token',
  onUnauthorized: vi.fn(),
}))

vi.mock('./api', () => ({ listComplaints: mocks.listComplaints }))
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
  level: 'critical',
  status: 'processing',
  escalation_reason: null,
  created_at: '2026-12-06T03:00:00Z',
  updated_at: '2026-12-06T03:00:00Z',
}

function renderPage() {
  return render(
    <MemoryRouter initialEntries={['/complaints']}>
      <ComplaintListPage />
    </MemoryRouter>,
  )
}

beforeEach(() => {
  mocks.listComplaints.mockReset().mockResolvedValue([COMPLAINT])
})

afterEach(() => cleanup())

describe('ComplaintListPage', () => {
  it('展示投诉标题、等级、状态与关联订单', async () => {
    renderPage()
    const row = await screen.findByTestId('complaint-row-c-1')
    expect(mocks.listComplaints).toHaveBeenCalledWith(
      API,
      { page: 1, pageSize: 20 },
      expect.any(AbortSignal),
    )
    expect(row.textContent).toContain('客服态度差')
    expect(row.textContent).toContain('严重')
    expect(row.textContent).toContain('处理中')
    const orderLink = [...row.querySelectorAll('a')].find(
      (link) => link.getAttribute('href') === '/orders/o-1',
    )
    expect(orderLink).toBeDefined()
  })

  it('空列表显示空状态', async () => {
    mocks.listComplaints.mockResolvedValue([])
    renderPage()
    expect(await screen.findByTestId('complaint-empty')).toBeDefined()
  })

  it('接口失败显示错误与重试', async () => {
    mocks.listComplaints.mockRejectedValue(new Error('无法连接服务，请稍后重试。'))
    renderPage()
    expect(await screen.findByText('无法连接服务，请稍后重试。')).toBeDefined()
    expect(screen.getByText('重试')).toBeDefined()
  })
})

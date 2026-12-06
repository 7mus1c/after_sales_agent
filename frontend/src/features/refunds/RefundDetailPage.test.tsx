// @vitest-environment jsdom
import { cleanup, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Refund } from './types'
import { RefundDetailPage } from './RefundDetailPage'

const mocks = vi.hoisted(() => ({ getRefund: vi.fn() }))

const session = vi.hoisted(() => ({
  api: {},
  token: 'test-token',
  onUnauthorized: vi.fn(),
}))

vi.mock('./api', () => ({ getRefund: mocks.getRefund }))
vi.mock('../auth/session', () => ({ useSession: () => session }))

const API = session.api

const REFUND: Refund = {
  id: 'refund-1',
  order_id: 'order-1',
  amount: '99.00',
  currency: 'CNY',
  reason: '商品破损',
  status: 'awaiting_approval',
  version: 1,
  approval_id: 'approval-1',
  external_operation_id: null,
  failure_code: null,
  last_error: null,
  refunded_at: null,
  created_at: '2026-12-06T03:00:00Z',
  updated_at: '2026-12-06T03:00:00Z',
}

function renderPage(url = '/refunds/refund-1') {
  return render(
    <MemoryRouter initialEntries={[url]}>
      <Routes>
        <Route path="/refunds/:refundId" element={<RefundDetailPage />} />
      </Routes>
    </MemoryRouter>,
  )
}

beforeEach(() => {
  mocks.getRefund.mockReset().mockResolvedValue(REFUND)
})

afterEach(() => cleanup())

describe('RefundDetailPage', () => {
  it('等待审批状态明确说明尚未实际退款', async () => {
    renderPage()
    const detail = await screen.findByTestId('refund-detail')
    expect(mocks.getRefund).toHaveBeenCalledWith(API, 'refund-1', expect.any(AbortSignal))
    expect(screen.getByTestId('refund-status').textContent).toBe('等待审批')
    expect(screen.getByTestId('refund-status-note').textContent).toContain('尚未实际退款')
    expect(detail.textContent).toContain('99.00 CNY')
    expect(detail.textContent).toContain('商品破损')
  })

  it('展示审批关联与订单入口', async () => {
    renderPage()
    await screen.findByTestId('refund-detail')
    const links = [...screen.getByTestId('refund-detail').querySelectorAll('a')]
    const hrefs = links.map((link) => link.getAttribute('href'))
    expect(hrefs).toContain('/orders/order-1')
    expect(hrefs).toContain('/approvals?approval_id=approval-1')
  })

  it('失败状态展示失败代码与失败信息', async () => {
    mocks.getRefund.mockResolvedValue({
      ...REFUND,
      status: 'failed',
      failure_code: 'PAYMENT_REJECTED',
      last_error: '支付通道拒绝退款',
    })
    renderPage()
    const failure = await screen.findByTestId('refund-failure')
    expect(failure.textContent).toContain('PAYMENT_REJECTED')
    expect(failure.textContent).toContain('支付通道拒绝退款')
    expect(screen.getByTestId('refund-status').textContent).toBe('失败')
  })

  it('详情加载失败展示错误与重试入口', async () => {
    mocks.getRefund.mockRejectedValue(new Error('退款单不存在'))
    renderPage()
    expect(await screen.findByText('退款单不存在')).toBeDefined()
    expect(screen.getByText('重试')).toBeDefined()
  })
})

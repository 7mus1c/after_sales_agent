// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '../../shared/http'
import type { Order, OrderPage } from '../orders/types'
import type { Refund } from './types'
import { NewRefundPage } from './NewRefundPage'

const mocks = vi.hoisted(() => ({
  listOrders: vi.fn(),
  createRefund: vi.fn(),
}))

const session = vi.hoisted(() => ({
  api: {},
  token: 'test-token',
  onUnauthorized: vi.fn(),
}))

vi.mock('../orders/api', () => ({ listOrders: mocks.listOrders }))
vi.mock('./api', () => ({ createRefund: mocks.createRefund }))
vi.mock('../auth/session', () => ({ useSession: () => session }))

const API = session.api

const ORDER: Order = {
  id: 'o-1',
  order_no: 'SO20261206001',
  status: 'paid',
  currency: 'CNY',
  total_amount: '199.00',
  refunded_amount: '0.00',
  paid_at: '2026-12-06T02:00:00Z',
  created_at: '2026-12-06T01:00:00Z',
  items: [],
}

const ORDER_PAGE: OrderPage = { items: [ORDER], total: 1, page: 1, page_size: 100 }

const REFUND: Refund = {
  id: 'refund-1',
  order_id: 'o-1',
  amount: '99.00',
  currency: 'CNY',
  reason: '商品破损',
  status: 'awaiting_approval',
  version: 1,
  approval_id: 'a-1',
  external_operation_id: null,
  failure_code: null,
  last_error: null,
  refunded_at: null,
  created_at: '2026-12-06T03:00:00Z',
  updated_at: '2026-12-06T03:00:00Z',
}

function renderPage(url = '/refunds/new?order_id=o-1') {
  return render(
    <MemoryRouter initialEntries={[url]}>
      <NewRefundPage />
    </MemoryRouter>,
  )
}

async function fillForm(values: { amount?: string; reason?: string } = {}) {
  await screen.findByTestId('refund-form')
  if (values.amount !== undefined) {
    fireEvent.change(screen.getByTestId('refund-amount'), { target: { value: values.amount } })
  }
  if (values.reason !== undefined) {
    fireEvent.change(screen.getByTestId('refund-reason'), { target: { value: values.reason } })
  }
}

async function submit() {
  await act(async () => {
    fireEvent.submit(screen.getByTestId('refund-form'))
  })
}

beforeEach(() => {
  mocks.listOrders.mockReset().mockResolvedValue(ORDER_PAGE)
  mocks.createRefund.mockReset().mockResolvedValue(REFUND)
})

afterEach(() => cleanup())

describe('NewRefundPage', () => {
  it('预选订单后提交退款申请，金额按字符串传递并携带幂等键', async () => {
    renderPage()
    await fillForm({ amount: '99.00', reason: '  商品破损  ' })
    await submit()
    await waitFor(() => expect(mocks.createRefund).toHaveBeenCalledTimes(1))
    const [api, body, key, signal] = mocks.createRefund.mock.calls[0]
    expect(api).toBe(API)
    expect(body).toEqual({ order_id: 'o-1', amount: '99.00', reason: '商品破损' })
    expect(typeof key).toBe('string')
    expect(key.length).toBeGreaterThan(0)
    expect(signal).toBeInstanceOf(AbortSignal)
  })

  it('金额不合法时阻止提交并提示', async () => {
    renderPage()
    await fillForm({ amount: '0', reason: '商品破损' })
    await submit()
    expect((await screen.findByTestId('refund-error')).textContent).toContain('大于 0')
    expect(mocks.createRefund).not.toHaveBeenCalled()
  })

  it('金额超过两位小数时阻止提交', async () => {
    renderPage()
    await fillForm({ amount: '1.234', reason: '商品破损' })
    await submit()
    expect((await screen.findByTestId('refund-error')).textContent).toContain('最多两位小数')
    expect(mocks.createRefund).not.toHaveBeenCalled()
  })

  it('请求进行中重复提交只发送一次', async () => {
    mocks.createRefund.mockImplementation(() => new Promise(() => undefined))
    renderPage()
    await fillForm({ amount: '99.00', reason: '商品破损' })
    await submit()
    await act(async () => {
      fireEvent.submit(screen.getByTestId('refund-form'))
      fireEvent.submit(screen.getByTestId('refund-form'))
    })
    expect(mocks.createRefund).toHaveBeenCalledTimes(1)
  })

  it('409 冲突时提示未重复创建且不跳转', async () => {
    mocks.createRefund.mockRejectedValue(new ApiError('幂等键冲突', 409))
    renderPage()
    await fillForm({ amount: '99.00', reason: '商品破损' })
    await submit()
    const error = await screen.findByTestId('refund-error')
    expect(error.textContent).toContain('冲突')
    expect(error.textContent).toContain('未重复创建')
  })
})

// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Logistics, Order } from './types'
import { OrderDetailPage } from './OrderDetailPage'

const mocks = vi.hoisted(() => ({
  getOrder: vi.fn(),
  getOrderLogistics: vi.fn(),
}))

const session = vi.hoisted(() => ({
  api: {},
  token: 'test-token',
  onUnauthorized: vi.fn(),
}))

vi.mock('./api', () => ({
  getOrder: mocks.getOrder,
  getOrderLogistics: mocks.getOrderLogistics,
}))
vi.mock('../auth/session', () => ({ useSession: () => session }))

const API = session.api

const ORDER: Order = {
  id: 'o-1',
  order_no: 'SO20261206001',
  status: 'shipped',
  currency: 'CNY',
  total_amount: '199.00',
  refunded_amount: '20.00',
  paid_at: '2026-12-06T02:00:00Z',
  created_at: '2026-12-06T01:00:00Z',
  items: [
    {
      id: 'item-1',
      product_id: 'p-1',
      sku: 'SKU-RED',
      name: '红色鼠标',
      quantity: 2,
      unit_price: '99.50',
    },
  ],
}

const LOGISTICS: Logistics = {
  order_id: 'o-1',
  order_no: 'SO20261206001',
  carrier: 'SF',
  tracking_no: 'SF123456789',
  status: 'in_transit',
  raw_status: 'shipping',
  status_recognized: true,
  events: [
    { at: '2026-12-06T03:00:00Z', status: 'picked_up' },
    { at: '2026-12-06T05:00:00Z', status: 'in_transit' },
  ],
}

function renderPage() {
  return render(
    <MemoryRouter initialEntries={['/orders/o-1']}>
      <Routes>
        <Route path="/orders/:orderId" element={<OrderDetailPage />} />
      </Routes>
    </MemoryRouter>,
  )
}

beforeEach(() => {
  mocks.getOrder.mockReset().mockResolvedValue(ORDER)
  mocks.getOrderLogistics.mockReset().mockResolvedValue(LOGISTICS)
})

afterEach(() => cleanup())

describe('OrderDetailPage', () => {
  it('展示订单金额、退款金额、支付时间与商品明细', async () => {
    renderPage()
    const detail = await screen.findByTestId('order-detail')
    expect(mocks.getOrder).toHaveBeenCalledWith(API, 'o-1', expect.any(AbortSignal))
    expect(detail.textContent).toContain('199.00 CNY')
    expect(detail.textContent).toContain('20.00 CNY')
    expect(detail.textContent).toContain('红色鼠标')
    expect(detail.textContent).toContain('SKU-RED')
    expect(detail.textContent).toContain('99.50 CNY')
    expect(screen.getByTestId('order-status').textContent).toBe('已发货')
  })

  it('展示物流承运商、运单号、识别状态与轨迹', async () => {
    renderPage()
    const logistics = await screen.findByTestId('logistics-detail')
    expect(mocks.getOrderLogistics).toHaveBeenCalledWith(API, 'o-1', expect.any(AbortSignal))
    expect(logistics.textContent).toContain('SF')
    expect(logistics.textContent).toContain('SF123456789')
    expect(logistics.textContent).toContain('shipping')
    expect(screen.getByTestId('logistics-status').textContent).toBe('运输中')
    expect(screen.getByTestId('logistics-recognized').textContent).toBe('已识别')
    const events = screen.getByTestId('logistics-events')
    expect(events.textContent).toContain('已揽收')
    expect(events.textContent).toContain('运输中')
  })

  it('原始状态未识别时明确标注未识别', async () => {
    mocks.getOrderLogistics.mockResolvedValue({
      ...LOGISTICS,
      status: 'unknown',
      raw_status: 'some_new_status_v9',
      status_recognized: false,
      events: [],
    })
    renderPage()
    await screen.findByTestId('logistics-detail')
    expect(screen.getByTestId('logistics-recognized').textContent).toBe('未识别')
    expect(screen.getByTestId('logistics-status').textContent).toBe('未知')
    expect(screen.getByTestId('logistics-empty')).toBeDefined()
  })

  it('物流接口失败不影响订单详情，并且可以重试', async () => {
    mocks.getOrderLogistics.mockRejectedValueOnce(new Error('请求失败，请稍后重试。'))
    renderPage()
    expect(await screen.findByTestId('logistics-error')).toBeDefined()
    expect(screen.getByTestId('order-detail')).toBeDefined()
    mocks.getOrderLogistics.mockResolvedValueOnce(LOGISTICS)
    await act(async () => {
      fireEvent.click(screen.getByText('重试'))
    })
    expect(await screen.findByTestId('logistics-detail')).toBeDefined()
    expect(screen.queryByTestId('logistics-error')).toBeNull()
  })
})

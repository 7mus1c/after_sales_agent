// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Order, OrderPage } from '../orders/types'
import type { Exchange } from './types'
import { NewExchangePage } from './NewExchangePage'

const mocks = vi.hoisted(() => ({
  listOrders: vi.fn(),
  createExchange: vi.fn(),
}))

const session = vi.hoisted(() => ({
  api: {},
  token: 'test-token',
  onUnauthorized: vi.fn(),
}))

vi.mock('../orders/api', () => ({ listOrders: mocks.listOrders }))
vi.mock('./api', () => ({ createExchange: mocks.createExchange }))
vi.mock('../auth/session', () => ({ useSession: () => session }))

const API = session.api

const ORDER: Order = {
  id: 'o-1',
  order_no: 'SO20261206001',
  status: 'delivered',
  currency: 'CNY',
  total_amount: '199.00',
  refunded_amount: '0.00',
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

const ORDER_PAGE: OrderPage = { items: [ORDER], total: 1, page: 1, page_size: 100 }

const EXCHANGE: Exchange = {
  id: 'ex-1',
  order_id: 'o-1',
  original_product_id: 'p-1',
  original_sku: 'SKU-RED',
  target_product_id: 'p-2',
  target_sku: 'SKU-BLUE',
  quantity: 1,
  status: 'awaiting_approval',
  version: 1,
  inventory_reservation_id: null,
  approval_id: 'a-1',
  last_error: null,
  created_at: '2026-12-06T03:00:00Z',
  updated_at: '2026-12-06T03:00:00Z',
}

function renderPage(url = '/exchanges/new?order_id=o-1') {
  return render(
    <MemoryRouter initialEntries={[url]}>
      <NewExchangePage />
    </MemoryRouter>,
  )
}

async function fillForm() {
  await screen.findByTestId('exchange-form')
  fireEvent.change(screen.getByTestId('exchange-sku'), { target: { value: 'SKU-RED' } })
  fireEvent.change(screen.getByTestId('exchange-target-product'), { target: { value: 'p-2' } })
  fireEvent.change(screen.getByTestId('exchange-target-sku'), { target: { value: 'SKU-BLUE' } })
  fireEvent.change(screen.getByTestId('exchange-quantity'), { target: { value: '1' } })
  fireEvent.change(screen.getByTestId('exchange-reason'), { target: { value: '颜色不喜欢' } })
}

async function submit() {
  await act(async () => {
    fireEvent.submit(screen.getByTestId('exchange-form'))
  })
}

beforeEach(() => {
  mocks.listOrders.mockReset().mockResolvedValue(ORDER_PAGE)
  mocks.createExchange.mockReset().mockResolvedValue(EXCHANGE)
})

afterEach(() => cleanup())

describe('NewExchangePage', () => {
  it('填写完整后创建换货并携带幂等键', async () => {
    renderPage()
    await fillForm()
    await submit()
    await waitFor(() => expect(mocks.createExchange).toHaveBeenCalledTimes(1))
    const [api, body, key] = mocks.createExchange.mock.calls[0]
    expect(api).toBe(API)
    expect(body).toEqual({
      order_id: 'o-1',
      sku: 'SKU-RED',
      target_product_id: 'p-2',
      target_sku: 'SKU-BLUE',
      quantity: 1,
      reason: '颜色不喜欢',
    })
    expect(typeof key).toBe('string')
    expect(key.length).toBeGreaterThan(0)
  })

  it('数量非法时阻止提交', async () => {
    renderPage()
    await fillForm()
    fireEvent.change(screen.getByTestId('exchange-quantity'), { target: { value: '0' } })
    await submit()
    expect((await screen.findByTestId('exchange-error')).textContent).toContain('1 到 100')
    expect(mocks.createExchange).not.toHaveBeenCalled()
  })

  it('缺少目标 SKU 时阻止提交', async () => {
    renderPage()
    await fillForm()
    fireEvent.change(screen.getByTestId('exchange-target-sku'), { target: { value: '  ' } })
    await submit()
    expect((await screen.findByTestId('exchange-error')).textContent).toContain('目标商品 SKU')
    expect(mocks.createExchange).not.toHaveBeenCalled()
  })

  it('请求进行中重复提交只发送一次', async () => {
    mocks.createExchange.mockImplementation(() => new Promise(() => undefined))
    renderPage()
    await fillForm()
    await submit()
    await act(async () => {
      fireEvent.submit(screen.getByTestId('exchange-form'))
      fireEvent.submit(screen.getByTestId('exchange-form'))
    })
    expect(mocks.createExchange).toHaveBeenCalledTimes(1)
  })
})

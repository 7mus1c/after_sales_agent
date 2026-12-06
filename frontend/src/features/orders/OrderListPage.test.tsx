// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Order, OrderPage } from './types'
import { OrderListPage } from './OrderListPage'

const mocks = vi.hoisted(() => ({ listOrders: vi.fn() }))

const session = vi.hoisted(() => ({
  api: {},
  token: 'test-token',
  onUnauthorized: vi.fn(),
}))

vi.mock('./api', () => ({ listOrders: mocks.listOrders }))
vi.mock('../auth/session', () => ({ useSession: () => session }))

const API = session.api

function orderOf(overrides: Partial<Order> = {}): Order {
  return {
    id: 'o-1',
    order_no: 'SO20261206001',
    status: 'paid',
    currency: 'CNY',
    total_amount: '199.00',
    refunded_amount: '0.00',
    paid_at: '2026-12-06T02:00:00Z',
    created_at: '2026-12-06T01:00:00Z',
    items: [],
    ...overrides,
  }
}

function pageOf(items: Order[], total = items.length): OrderPage {
  return { items, total, page: 1, page_size: 20 }
}

function renderPage(url = '/orders') {
  return render(
    <MemoryRouter initialEntries={[url]}>
      <OrderListPage />
    </MemoryRouter>,
  )
}

beforeEach(() => {
  mocks.listOrders.mockReset().mockResolvedValue(pageOf([orderOf()]))
})

afterEach(() => cleanup())

describe('OrderListPage', () => {
  it('加载订单列表并展示金额、状态与支付时间', async () => {
    renderPage()
    const row = await screen.findByTestId('order-row-o-1')
    expect(mocks.listOrders).toHaveBeenCalledWith(
      API,
      { page: 1, pageSize: 20 },
      expect.any(AbortSignal),
    )
    expect(row.textContent).toContain('SO20261206001')
    expect(row.textContent).toContain('已支付')
    expect(row.textContent).toContain('199.00 CNY')
    expect(row.textContent).toContain('0.00 CNY')
    expect(row.textContent).not.toContain('—')
  })

  it('加载中显示加载提示', () => {
    mocks.listOrders.mockImplementation(() => new Promise(() => undefined))
    renderPage()
    expect(screen.getByText('正在加载订单…')).toBeDefined()
  })

  it('空列表显示空状态', async () => {
    mocks.listOrders.mockResolvedValue(pageOf([], 0))
    renderPage()
    expect(await screen.findByTestId('order-empty')).toBeDefined()
  })

  it('按 total 计算分页并可翻到下一页', async () => {
    mocks.listOrders.mockResolvedValue(pageOf([orderOf()], 40))
    renderPage()
    await screen.findByTestId('order-row-o-1')
    await act(async () => {
      fireEvent.click(screen.getByTestId('order-next'))
    })
    await waitFor(() =>
      expect(mocks.listOrders).toHaveBeenLastCalledWith(
        API,
        { page: 2, pageSize: 20 },
        expect.any(AbortSignal),
      ),
    )
  })

  it('接口失败可重新加载', async () => {
    mocks.listOrders.mockRejectedValueOnce(new Error('无法连接服务，请稍后重试。'))
    renderPage()
    expect(await screen.findByText('无法连接服务，请稍后重试。')).toBeDefined()
    mocks.listOrders.mockResolvedValueOnce(pageOf([orderOf()]))
    await act(async () => {
      fireEvent.click(screen.getByText('重试'))
    })
    expect(await screen.findByTestId('order-row-o-1')).toBeDefined()
  })
})

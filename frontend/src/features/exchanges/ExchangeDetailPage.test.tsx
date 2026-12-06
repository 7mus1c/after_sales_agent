// @vitest-environment jsdom
import { cleanup, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Exchange } from './types'
import { ExchangeDetailPage } from './ExchangeDetailPage'

const mocks = vi.hoisted(() => ({ getExchange: vi.fn() }))

const session = vi.hoisted(() => ({
  api: {},
  token: 'test-token',
  onUnauthorized: vi.fn(),
}))

vi.mock('./api', () => ({ getExchange: mocks.getExchange }))
vi.mock('../auth/session', () => ({ useSession: () => session }))

const API = session.api

const EXCHANGE: Exchange = {
  id: 'ex-1',
  order_id: 'o-1',
  original_product_id: 'p-1',
  original_sku: 'SKU-RED',
  target_product_id: 'p-2',
  target_sku: 'SKU-BLUE',
  quantity: 2,
  status: 'awaiting_approval',
  version: 1,
  inventory_reservation_id: null,
  approval_id: 'a-1',
  last_error: null,
  created_at: '2026-12-06T03:00:00Z',
  updated_at: '2026-12-06T03:00:00Z',
}

function renderPage(url = '/exchanges/ex-1') {
  return render(
    <MemoryRouter initialEntries={[url]}>
      <Routes>
        <Route path="/exchanges/:exchangeId" element={<ExchangeDetailPage />} />
      </Routes>
    </MemoryRouter>,
  )
}

beforeEach(() => {
  mocks.getExchange.mockReset().mockResolvedValue(EXCHANGE)
})

afterEach(() => cleanup())

describe('ExchangeDetailPage', () => {
  it('等待审批且未预留库存时明确展示两种状态', async () => {
    renderPage()
    const detail = await screen.findByTestId('exchange-detail')
    expect(mocks.getExchange).toHaveBeenCalledWith(API, 'ex-1', expect.any(AbortSignal))
    expect(screen.getByTestId('exchange-status').textContent).toBe('等待审批')
    expect(screen.getByTestId('exchange-inventory').textContent).toBe('未预留')
    expect(screen.getByTestId('exchange-status-note').textContent).toContain('尚未预留库存')
    expect(detail.textContent).toContain('SKU-RED')
    expect(detail.textContent).toContain('SKU-BLUE')
    expect(detail.textContent).toContain('2')
  })

  it('已预留库存时展示预留 ID 与已预留状态', async () => {
    mocks.getExchange.mockResolvedValue({
      ...EXCHANGE,
      status: 'reserved',
      inventory_reservation_id: 'inv-9',
    })
    renderPage()
    await screen.findByTestId('exchange-detail')
    expect(screen.getByTestId('exchange-inventory').textContent).toBe('已预留')
    expect(screen.getByTestId('exchange-detail').textContent).toContain('inv-9')
    expect(screen.getByTestId('exchange-status').textContent).toBe('已预留库存')
  })

  it('失败时展示错误信息', async () => {
    mocks.getExchange.mockResolvedValue({
      ...EXCHANGE,
      status: 'failed',
      last_error: '目标商品库存不足',
    })
    renderPage()
    const error = await screen.findByTestId('exchange-error-info')
    expect(error.textContent).toContain('目标商品库存不足')
  })

  it('详情加载失败展示错误与重试', async () => {
    mocks.getExchange.mockRejectedValue(new Error('换货单不存在'))
    renderPage()
    expect(await screen.findByText('换货单不存在')).toBeDefined()
    expect(screen.getByText('重试')).toBeDefined()
  })
})

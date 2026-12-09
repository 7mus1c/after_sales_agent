// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '../../shared/http'
import { AuditLogPage } from './AuditLogPage'
import type { AuditLog, AuditLogPage as AuditPageData } from './types'

const mocks = vi.hoisted(() => ({ listAuditLogs: vi.fn() }))

const session = vi.hoisted(() => ({
  api: {},
  token: 'test-token',
  onUnauthorized: vi.fn(),
}))

vi.mock('./api', () => ({ listAuditLogs: mocks.listAuditLogs }))
vi.mock('../auth/session', () => ({ useSession: () => session }))

const API = session.api

const ENTRY: AuditLog = {
  id: 'audit-1',
  tenant_id: 'tenant-1',
  actor_id: '11111111-2222-3333-4444-555555555555',
  action: 'refund.created',
  resource_type: 'refund',
  resource_id: 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',
  run_id: '99999999-8888-7777-6666-555555555555',
  result: 'success',
  before_snapshot: null,
  after_snapshot: { status: 'awaiting_approval' },
  metadata: null,
  created_at: '2026-12-09T03:00:00Z',
}

function pageOf(items: AuditLog[], total = items.length, page = 1): AuditPageData {
  return { items, total, page, page_size: 20 }
}

function renderPage() {
  return render(
    <MemoryRouter initialEntries={['/audit']}>
      <AuditLogPage />
    </MemoryRouter>,
  )
}

beforeEach(() => {
  mocks.listAuditLogs.mockReset().mockResolvedValue(pageOf([ENTRY]))
})

afterEach(() => cleanup())

describe('AuditLogPage', () => {
  it('展示操作者、操作、业务对象、结果与关联 Run', async () => {
    renderPage()
    const row = await screen.findByTestId('audit-row-audit-1')
    // 操作者只展示短 ID，不泄露完整标识。
    expect(row.textContent).toContain('11111111')
    expect(row.textContent).toContain('创建退款申请')
    expect(row.textContent).toContain('退款')
    expect(row.textContent).toContain('成功')

    const runLink = [...row.querySelectorAll('a')].find(
      (link) => link.getAttribute('href') === '/agent/runs/99999999-8888-7777-6666-555555555555',
    )
    expect(runLink).toBeDefined()
    expect(mocks.listAuditLogs).toHaveBeenCalledWith(
      API,
      expect.objectContaining({ page: 1, pageSize: 20 }),
      expect.any(AbortSignal),
    )
  })

  it('没有审计权限时展示拒绝提示且不渲染表格', async () => {
    mocks.listAuditLogs.mockRejectedValue(new ApiError('无权限', 403))
    renderPage()
    expect(await screen.findByTestId('audit-forbidden')).toBeDefined()
    expect(screen.queryByTestId('audit-list')).toBeNull()
  })

  it('空结果显示空状态', async () => {
    mocks.listAuditLogs.mockResolvedValue(pageOf([]))
    renderPage()
    expect(await screen.findByTestId('audit-empty')).toBeDefined()
  })

  it('按操作类型与时间范围筛选后重新请求', async () => {
    renderPage()
    await screen.findByTestId('audit-row-audit-1')

    fireEvent.change(screen.getByTestId('audit-filter-action'), {
      target: { value: 'ticket.created' },
    })
    fireEvent.change(screen.getByTestId('audit-filter-start'), {
      target: { value: '2026-12-01T08:00' },
    })
    fireEvent.click(screen.getByTestId('audit-search'))

    await waitFor(() => {
      const lastCall = mocks.listAuditLogs.mock.calls.at(-1)
      expect(lastCall?.[1]).toMatchObject({
        page: 1,
        pageSize: 20,
        action: 'ticket.created',
      })
      expect(lastCall?.[1].startTime).toBe(new Date('2026-12-01T08:00').toISOString())
    })
  })

  it('分页按总数计算并可以翻页', async () => {
    mocks.listAuditLogs.mockResolvedValue(pageOf([ENTRY], 45))
    renderPage()
    await screen.findByTestId('audit-row-audit-1')

    expect(screen.getByTestId('audit-total').textContent).toContain('45')
    expect(screen.getByTestId('audit-next')).not.toHaveProperty('disabled', true)

    fireEvent.click(screen.getByTestId('audit-next'))
    await waitFor(() => {
      const lastCall = mocks.listAuditLogs.mock.calls.at(-1)
      expect(lastCall?.[1]).toMatchObject({ page: 2 })
    })
  })

  it('接口异常时展示错误并支持重试', async () => {
    mocks.listAuditLogs.mockRejectedValueOnce(new Error('无法连接服务，请稍后重试。'))
    renderPage()
    expect(await screen.findByText('无法连接服务，请稍后重试。')).toBeDefined()

    mocks.listAuditLogs.mockResolvedValue(pageOf([ENTRY]))
    fireEvent.click(screen.getByText('重试'))
    expect(await screen.findByTestId('audit-row-audit-1')).toBeDefined()
  })
})

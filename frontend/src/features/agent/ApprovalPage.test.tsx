// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '../../shared/http'
import type { ApprovalResponse } from './api'
import { ApprovalPage } from './ApprovalPage'

const mocks = vi.hoisted(() => ({
  listApprovals: vi.fn(),
  getApproval: vi.fn(),
  approveApproval: vi.fn(),
  rejectApproval: vi.fn(),
  cancelApproval: vi.fn(),
}))

/** 与真实 SessionProvider 一致：api 引用必须稳定，否则页面 effect 会无限重取。 */
const session = vi.hoisted(() => ({
  api: {},
  token: 'test-token',
  onUnauthorized: vi.fn(),
}))

vi.mock('./api', () => ({
  listApprovals: mocks.listApprovals,
  getApproval: mocks.getApproval,
  approveApproval: mocks.approveApproval,
  rejectApproval: mocks.rejectApproval,
  cancelApproval: mocks.cancelApproval,
}))

vi.mock('../auth/session', () => ({
  useSession: () => session,
}))

const API = session.api

function approvalOf(overrides: Partial<ApprovalResponse> = {}): ApprovalResponse {
  return {
    approval_id: 'a-1',
    run_id: 'run-1',
    attempt: 1,
    tool_call_id: 'tc-1',
    tool_name: 'create_ticket_tool',
    business_type: null,
    business_id: null,
    status: 'pending',
    approval_type: 'tool_call',
    title: '创建工单',
    description: '需要人工确认后才能创建工单',
    payload_snapshot: { arguments: { title: '打印机故障' } },
    requested_by: 'user-1',
    decided_by: null,
    decision: null,
    rejection_reason: null,
    expires_at: '2026-12-06T10:00:00Z',
    decided_at: null,
    created_at: '2026-12-06T09:00:00Z',
    updated_at: '2026-12-06T09:00:00Z',
    ...overrides,
  }
}

function renderPage(url = '/approvals') {
  return render(
    <MemoryRouter initialEntries={[url]}>
      <ApprovalPage />
    </MemoryRouter>,
  )
}

async function click(testId: string) {
  await act(async () => {
    fireEvent.click(screen.getByTestId(testId))
  })
}

beforeEach(() => {
  mocks.listApprovals.mockReset().mockResolvedValue([approvalOf()])
  mocks.getApproval.mockReset().mockResolvedValue(approvalOf())
  mocks.approveApproval.mockReset().mockResolvedValue(approvalOf({ status: 'approved' }))
  mocks.rejectApproval.mockReset().mockResolvedValue(
    approvalOf({ status: 'rejected', rejection_reason: '金额超标' }),
  )
  mocks.cancelApproval.mockReset().mockResolvedValue(approvalOf({ status: 'cancelled' }))
})

afterEach(() => cleanup())

describe('ApprovalPage 列表', () => {
  it('默认请求待审批并渲染列表字段', async () => {
    renderPage()
    expect(await screen.findByTestId('approval-row-a-1')).toBeDefined()
    expect(mocks.listApprovals).toHaveBeenCalledWith(
      API,
      { page: 1, pageSize: 20, status: 'pending' },
      expect.any(AbortSignal),
    )
    const row = screen.getByTestId('approval-row-a-1')
    expect(row.textContent).toContain('创建工单')
    expect(row.textContent).toContain('create_ticket_tool')
    expect(row.textContent).toContain('待审批')
    expect(row.textContent).toContain('run-1')
    expect(row.textContent).toContain('第 1 次尝试')
  })

  it('切换状态筛选后按新状态与第一页重新请求', async () => {
    renderPage('/approvals?page=3')
    await screen.findByTestId('approval-row-a-1')
    await act(async () => {
      fireEvent.change(screen.getByTestId('approval-status-filter'), {
        target: { value: 'approved' },
      })
    })
    await waitFor(() =>
      expect(mocks.listApprovals).toHaveBeenLastCalledWith(
        API,
        { page: 1, pageSize: 20, status: 'approved' },
        expect.any(AbortSignal),
      ),
    )
  })

  it('「全部」不传 status 过滤', async () => {
    renderPage()
    await screen.findByTestId('approval-row-a-1')
    await act(async () => {
      fireEvent.change(screen.getByTestId('approval-status-filter'), {
        target: { value: 'all' },
      })
    })
    await waitFor(() =>
      expect(mocks.listApprovals).toHaveBeenLastCalledWith(
        API,
        { page: 1, pageSize: 20, status: null },
        expect.any(AbortSignal),
      ),
    )
  })

  it('满页时允许翻到下一页', async () => {
    mocks.listApprovals.mockResolvedValue(
      Array.from({ length: 20 }, (_, index) =>
        approvalOf({ approval_id: `a-${index + 1}`, title: `审批 ${index + 1}` }),
      ),
    )
    renderPage()
    await screen.findByTestId('approval-row-a-1')
    await click('approval-next')
    await waitFor(() =>
      expect(mocks.listApprovals).toHaveBeenLastCalledWith(
        API,
        { page: 2, pageSize: 20, status: 'pending' },
        expect.any(AbortSignal),
      ),
    )
  })

  it('加载中显示加载提示', () => {
    mocks.listApprovals.mockImplementation(() => new Promise(() => undefined))
    renderPage()
    expect(screen.getByText('正在加载审批单…')).toBeDefined()
  })

  it('空列表显示明确提示', async () => {
    mocks.listApprovals.mockResolvedValue([])
    renderPage()
    expect(await screen.findByTestId('approval-empty')).toBeDefined()
  })

  it('403 显示无权限页面，不渲染列表与筛选', async () => {
    mocks.listApprovals.mockRejectedValue(new ApiError('无权限', 403))
    renderPage()
    expect(await screen.findByTestId('approval-forbidden')).toBeDefined()
    expect(screen.queryByTestId('approval-status-filter')).toBeNull()
    expect(screen.queryByTestId('approval-list')).toBeNull()
  })

  it('网络错误可重新加载', async () => {
    mocks.listApprovals.mockRejectedValueOnce(new Error('无法连接服务，请稍后重试。'))
    renderPage()
    expect(await screen.findByTestId('approval-list-error')).toBeDefined()
    mocks.listApprovals.mockResolvedValueOnce([approvalOf()])
    await act(async () => {
      fireEvent.click(screen.getByText('重新加载'))
    })
    expect(await screen.findByTestId('approval-row-a-1')).toBeDefined()
  })
})

describe('ApprovalPage 详情', () => {
  it('URL 带 approval_id 时自动加载对应详情', async () => {
    mocks.getApproval.mockResolvedValue(approvalOf({ approval_id: 'a-9', title: '定位到的审批' }))
    renderPage('/approvals?approval_id=a-9')
    expect(await screen.findByTestId('approval-detail')).toBeDefined()
    expect(mocks.getApproval).toHaveBeenCalledWith(API, 'a-9', expect.any(AbortSignal))
    expect(screen.getByText('定位到的审批')).toBeDefined()
  })

  it('点击列表项后加载详情并保留 approval_id 到 URL 入口', async () => {
    renderPage()
    await screen.findByTestId('approval-row-a-1')
    await click('approval-row-a-1')
    expect(await screen.findByTestId('approval-detail')).toBeDefined()
    expect(mocks.getApproval).toHaveBeenCalledWith(API, 'a-1', expect.any(AbortSignal))
  })

  it('展示审批字段与参数快照文本', async () => {
    renderPage('/approvals?approval_id=a-1')
    expect(await screen.findByTestId('approval-detail')).toBeDefined()
    const detail = screen.getByTestId('approval-detail')
    expect(detail.textContent).toContain('create_ticket_tool')
    expect(detail.textContent).toContain('run-1')
    expect(detail.textContent).toContain('user-1')
    expect(detail.textContent).toContain('第 1 次')
    expect(screen.getByTestId('approval-payload').textContent).toContain('打印机故障')
  })

  it('详情 404 显示不存在提示', async () => {
    mocks.getApproval.mockRejectedValue(new ApiError('审批单不存在', 404))
    renderPage('/approvals?approval_id=a-404')
    const error = await screen.findByTestId('approval-detail-error')
    expect(error.textContent).toContain('审批不存在或无权访问')
  })

  it('非 PENDING 不显示决策按钮', async () => {
    mocks.getApproval.mockResolvedValue(approvalOf({ status: 'approved' }))
    renderPage('/approvals?approval_id=a-1')
    expect(await screen.findByTestId('approval-readonly')).toBeDefined()
    expect(screen.queryByTestId('approval-approve')).toBeNull()
    expect(screen.queryByTestId('approval-reject')).toBeNull()
    expect(screen.queryByTestId('approval-cancel')).toBeNull()
  })
})

describe('ApprovalPage 决策操作', () => {
  async function openPending() {
    renderPage('/approvals?approval_id=a-1')
    await screen.findByTestId('approval-detail')
  }

  it('批准成功后用响应更新详情并刷新列表', async () => {
    await openPending()
    const listCallsBefore = mocks.listApprovals.mock.calls.length
    await click('approval-approve')
    expect(mocks.approveApproval).toHaveBeenCalledWith(API, 'a-1')
    const notice = await screen.findByTestId('approval-notice')
    expect(notice.textContent).toContain('已批准')
    // 审批决策成功不代表 Run 已完成：只提示后台异步恢复。
    expect(notice.textContent).toContain('异步')
    expect(screen.getByTestId('approval-detail').textContent).toContain('已批准')
    await waitFor(() =>
      expect(mocks.listApprovals.mock.calls.length).toBeGreaterThan(listCallsBefore),
    )
    expect(screen.queryByTestId('approval-approve')).toBeNull()
  })

  it('拒绝成功后传递原因并清除输入', async () => {
    await openPending()
    await act(async () => {
      fireEvent.change(screen.getByTestId('approval-reason'), {
        target: { value: '金额超标' },
      })
    })
    await click('approval-reject')
    expect(mocks.rejectApproval).toHaveBeenCalledWith(API, 'a-1', '金额超标')
    expect(await screen.findByTestId('approval-notice')).toBeDefined()
    // 审批单已非 PENDING：决策区随原因输入一起收起，不会残留上次填写的文本。
    expect(screen.queryByTestId('approval-reason')).toBeNull()
    expect(screen.getByTestId('approval-readonly')).toBeDefined()
  })

  it('没有填写原因时拒绝不发送 reason', async () => {
    await openPending()
    await click('approval-reject')
    expect(mocks.rejectApproval).toHaveBeenCalledWith(API, 'a-1', undefined)
  })

  it('撤销成功后展示结果', async () => {
    await openPending()
    await click('approval-cancel')
    expect(mocks.cancelApproval).toHaveBeenCalledWith(API, 'a-1')
    expect((await screen.findByTestId('approval-notice')).textContent).toContain('已撤销')
  })

  it('操作进行中禁用全部决策按钮并防止重复提交', async () => {
    mocks.approveApproval.mockImplementation(() => new Promise(() => undefined))
    await openPending()
    await click('approval-approve')
    await waitFor(() =>
      expect((screen.getByTestId('approval-approve') as HTMLButtonElement).disabled).toBe(true),
    )
    expect((screen.getByTestId('approval-reject') as HTMLButtonElement).disabled).toBe(true)
    expect((screen.getByTestId('approval-cancel') as HTMLButtonElement).disabled).toBe(true)
    await act(async () => {
      fireEvent.click(screen.getByTestId('approval-approve'))
      fireEvent.click(screen.getByTestId('approval-reject'))
    })
    expect(mocks.approveApproval).toHaveBeenCalledTimes(1)
    expect(mocks.rejectApproval).not.toHaveBeenCalled()
  })
})

describe('ApprovalPage 状态冲突', () => {
  it('409 后重新拉取详情与列表，以服务端状态为准', async () => {
    mocks.getApproval
      .mockResolvedValueOnce(approvalOf({ status: 'pending' }))
      .mockResolvedValueOnce(approvalOf({ status: 'expired', decided_at: '2026-12-06T09:30:00Z' }))
    mocks.approveApproval.mockRejectedValue(new ApiError('审批单已过期，不能批准。', 409))
    renderPage('/approvals?approval_id=a-1')
    await screen.findByTestId('approval-detail')
    const listCallsBefore = mocks.listApprovals.mock.calls.length

    await click('approval-approve')

    const error = await screen.findByTestId('approval-action-error')
    expect(error.textContent).toContain('已刷新为服务端最新状态')
    await waitFor(() => expect(mocks.getApproval).toHaveBeenCalledTimes(2))
    await waitFor(() =>
      expect(mocks.listApprovals.mock.calls.length).toBeGreaterThan(listCallsBefore),
    )
    expect(await screen.findByTestId('approval-readonly')).toBeDefined()
    expect(screen.getByTestId('approval-detail').textContent).toContain('已过期')
  })

  it('403 时提示无审批权限', async () => {
    renderPage('/approvals?approval_id=a-1')
    await screen.findByTestId('approval-detail')
    mocks.approveApproval.mockRejectedValue(new ApiError('缺少权限', 403))
    await click('approval-approve')
    expect((await screen.findByTestId('approval-action-error')).textContent).toContain(
      '没有审批权限',
    )
  })

  it('404 时提示不存在或无权访问', async () => {
    renderPage('/approvals?approval_id=a-1')
    await screen.findByTestId('approval-detail')
    mocks.approveApproval.mockRejectedValue(new ApiError('审批单不存在', 404))
    await click('approval-approve')
    expect((await screen.findByTestId('approval-action-error')).textContent).toContain(
      '审批不存在或无权访问',
    )
  })
})

/** 独立业务审批：run_id / attempt / tool_call_id 全部为 null。 */
function businessApprovalOf(overrides: Partial<ApprovalResponse> = {}): ApprovalResponse {
  return approvalOf({
    approval_id: 'biz-1',
    run_id: null,
    attempt: null,
    tool_call_id: null,
    tool_name: 'business_approval',
    approval_type: 'business',
    title: '退款审批',
    business_type: 'refund',
    business_id: 'refund-1',
    ...overrides,
  })
}

describe('ApprovalPage 独立业务审批', () => {
  it('列表展示业务类型与业务 ID，不展示 Run 或工具信息', async () => {
    mocks.listApprovals.mockResolvedValue([businessApprovalOf()])
    renderPage()
    const row = await screen.findByTestId('approval-row-biz-1')
    expect(row.textContent).toContain('业务审批 · 退款')
    expect(row.textContent).toContain('refund-1')
    expect(row.textContent).not.toContain('Run ')
    expect(row.textContent).not.toContain('null')
    expect(row.textContent).not.toContain('第 null 次')
  })

  it('详情展示业务字段并给出业务详情入口，不伪造 Run 信息', async () => {
    mocks.getApproval.mockResolvedValue(businessApprovalOf())
    renderPage('/approvals?approval_id=biz-1')
    expect(await screen.findByTestId('approval-detail')).toBeDefined()
    expect(screen.getByTestId('approval-business-type').textContent).toBe('退款')
    expect(screen.getByTestId('approval-business-id').textContent).toBe('refund-1')
    expect(screen.getByTestId('approval-business-note').textContent).toContain('不涉及 Agent Run')
    const link = screen.getByTestId('approval-business-link').closest('a')
    expect(link?.getAttribute('href')).toBe('/refunds/refund-1')
    const detail = screen.getByTestId('approval-detail')
    expect(detail.textContent).not.toContain('Run ID')
    expect(detail.textContent).not.toContain('Tool Call ID')
    expect(detail.textContent).not.toContain('null')
  })

  it('换货业务审批跳转换货详情', async () => {
    mocks.getApproval.mockResolvedValue(
      businessApprovalOf({ business_type: 'exchange', business_id: 'ex-9' }),
    )
    renderPage('/approvals?approval_id=biz-1')
    await screen.findByTestId('approval-detail')
    const link = screen.getByTestId('approval-business-link').closest('a')
    expect(link?.getAttribute('href')).toBe('/exchanges/ex-9')
  })

  it('业务 ID 缺失时展示占位，不渲染详情入口', async () => {
    mocks.getApproval.mockResolvedValue(businessApprovalOf({ business_id: null }))
    renderPage('/approvals?approval_id=biz-1')
    expect(await screen.findByTestId('approval-business-id')).toBeDefined()
    expect(screen.getByTestId('approval-business-id').textContent).toBe('—')
    expect(screen.queryByTestId('approval-business-link')).toBeNull()
  })

  it('Agent Run 审批仍然展示 Run、尝试与 Tool 信息', async () => {
    mocks.getApproval.mockResolvedValue(approvalOf())
    renderPage('/approvals?approval_id=a-1')
    const detail = await screen.findByTestId('approval-detail')
    expect(detail.textContent).toContain('create_ticket_tool')
    expect(detail.textContent).toContain('run-1')
    expect(detail.textContent).toContain('第 1 次')
    expect(screen.queryByTestId('approval-business-note')).toBeNull()
  })
})

describe('ApprovalPage 决策提示按审批种类区分', () => {
  it.each([
    ['approval-approve', 'Run 恢复由后台异步执行'],
    ['approval-reject', 'Run 将走拒绝分支'],
    ['approval-cancel', '等待中的 Run 由后端取消流程同步更新'],
  ] as const)('Agent Run 审批保留 Run 语义：%s', async (testId, expected) => {
    renderPage('/approvals?approval_id=a-1')
    await screen.findByTestId('approval-detail')
    await click(testId)
    const notice = await screen.findByTestId('approval-notice')
    expect(notice.textContent).toContain(expected)
  })

  it.each([
    ['refund', 'approval-approve', '业务审批已批准', 'Run 恢复'],
    ['refund', 'approval-reject', '业务审批已拒绝', '拒绝分支'],
    ['refund', 'approval-cancel', '业务审批已撤销', 'Run'],
    ['exchange', 'approval-approve', '业务审批已批准', 'Run 恢复'],
    ['exchange', 'approval-reject', '业务审批已拒绝', '拒绝分支'],
    ['exchange', 'approval-cancel', '业务审批已撤销', 'Run'],
  ] as const)(
    '%s 业务审批决策提示使用业务语义：%s',
    async (businessType, testId, expected, forbidden) => {
      mocks.getApproval.mockResolvedValue(businessApprovalOf({ business_type: businessType }))
      mocks.approveApproval.mockResolvedValue(
        businessApprovalOf({ business_type: businessType, status: 'approved' }),
      )
      mocks.rejectApproval.mockResolvedValue(
        businessApprovalOf({ business_type: businessType, status: 'rejected' }),
      )
      mocks.cancelApproval.mockResolvedValue(
        businessApprovalOf({ business_type: businessType, status: 'cancelled' }),
      )
      renderPage('/approvals?approval_id=biz-1')
      await screen.findByTestId('approval-detail')
      await click(testId)
      const notice = await screen.findByTestId('approval-notice')
      expect(notice.textContent).toContain(expected)
      expect(notice.textContent).not.toContain(forbidden)
      expect(notice.textContent).not.toContain('Run')
    },
  )
})

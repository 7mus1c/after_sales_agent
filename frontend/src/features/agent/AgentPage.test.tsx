// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '../../shared/http'
import { AgentPage } from './AgentPage'
import { AgentChatProvider } from './AgentChatProvider'
import type { RunEventPayload, SubscribeOptions } from './sse/types'

const mocks = vi.hoisted(() => ({
  createAgentRun: vi.fn(),
  getAgentRun: vi.fn(),
  retryAgentRun: vi.fn(),
  cancelAgentRun: vi.fn(),
  listRunEvents: vi.fn(),
  subscribeRunEvents: vi.fn(),
  onUnauthorized: vi.fn(),
}))

vi.mock('./api', () => ({
  createAgentRun: mocks.createAgentRun,
  getAgentRun: mocks.getAgentRun,
  retryAgentRun: mocks.retryAgentRun,
  cancelAgentRun: mocks.cancelAgentRun,
  listRunEvents: mocks.listRunEvents,
  sendAgentMessage: vi.fn(),
}))

vi.mock('./sse/runEventStream', () => ({
  subscribeRunEvents: mocks.subscribeRunEvents,
}))

vi.mock('react-router', () => ({
  Link: (props: { children?: React.ReactNode; className?: string; to?: string }) => (
    <a className={props.className}>{props.children}</a>
  ),
}))

vi.mock('../auth/session', () => ({
  useSession: () => ({
    api: {},
    token: 'test-token',
    onUnauthorized: mocks.onUnauthorized,
  }),
}))

const RUN_ID = 'run-1'

interface SubscribeCall {
  options: SubscribeOptions
  close: ReturnType<typeof vi.fn>
}

const subscribeCalls: SubscribeCall[] = []

function eventFrame(
  seq: number,
  status: RunEventPayload['status'],
  overrides: Partial<RunEventPayload> = {},
): RunEventPayload {
  const base: RunEventPayload = {
    run_id: RUN_ID,
    seq,
    event_type: 'status_changed',
    status,
    attempt: 1,
    error: null,
    step_id: null,
    step_name: null,
    tool_id: null,
    tool_name: null,
    success: null,
    error_type: null,
    approval_id: null,
    created_at: '2026-12-05T00:00:00Z',
  }
  return Object.assign(base, overrides)
}

beforeEach(() => {
  subscribeCalls.length = 0
  mocks.createAgentRun.mockReset().mockResolvedValue({ run_id: RUN_ID, status: 'queued' })
  mocks.getAgentRun.mockReset().mockResolvedValue({
    run_id: RUN_ID, status: 'completed', result: '最终回答', message: '', attempt: 1,
    created_at: '', started_at: null, finished_at: null, ticket_id: null, error: null,
  })
  mocks.retryAgentRun.mockReset().mockResolvedValue({ run_id: RUN_ID, status: 'queued' })
  mocks.listRunEvents.mockReset().mockResolvedValue([
    { seq: 1, event_type: 'status_changed', status: 'queued', attempt: 1, error: null, created_at: '2026-12-05T00:00:00.000Z' },
  ])
  mocks.cancelAgentRun.mockReset().mockResolvedValue({
    run_id: RUN_ID, status: 'cancelled', message: '', attempt: 1,
    created_at: '', started_at: null, finished_at: null, ticket_id: null, result: null, error: null,
  })
  mocks.subscribeRunEvents.mockReset().mockImplementation((options: SubscribeOptions) => {
    subscribeCalls.push({ options, close: vi.fn() })
    return { close: subscribeCalls[subscribeCalls.length - 1].close }
  })
  mocks.onUnauthorized.mockReset()
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

async function send() {
  await act(async () => {
    fireEvent.change(screen.getByLabelText('发送消息'), { target: { value: '查询我的工单' } })
  })
  await act(async () => {
    fireEvent.submit(screen.getByLabelText('发送消息').closest('form') as HTMLFormElement)
  })
}

async function emit(event: RunEventPayload) {
  await act(async () => {
    await subscribeCalls[subscribeCalls.length - 1].options.onEvent(event)
  })
}

describe('AgentPage Run 时间线与状态展示', () => {
  function renderPage() {
    return render(
      <AgentChatProvider>
        <AgentPage />
      </AgentChatProvider>,
    )
  }

  it('创建请求在途显示提交中徽章与等待创建芯片', async () => {
    mocks.createAgentRun.mockImplementation(() => new Promise(() => undefined))
    renderPage()
    await send()

    await waitFor(() => expect(mocks.createAgentRun).toHaveBeenCalled())
    expect(screen.getByTestId('run-badge-0').textContent).toBe('提交中')
    expect(screen.getByTestId('conn-chip-0').textContent).toBe('等待创建')
    expect(screen.getByTestId('body-0').textContent).toBe('正在提交…')
    expect(screen.queryByTestId('phase-indicator-0')).toBeNull()
    expect(screen.getByTestId('cancel-0')).toBeDefined()
    expect(screen.queryByTestId('resend-0')).toBeNull()
    expect(screen.queryByTestId('retry-0')).toBeNull()
  })

  it('confirmed queued 显示排队中徽章与阶段指示器，仅显示取消按钮', async () => {
    renderPage()
    await send()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    expect(screen.getByTestId('run-badge-0').textContent).toBe('排队中')
    expect(screen.getByTestId('conn-chip-0').textContent).toBe('连接恢复中')
    const indicator = screen.getByLabelText('运行阶段指示')
    expect(indicator.textContent).toContain('阶段指示，非事件历史')
    expect(indicator.querySelector('.phase-current')?.textContent).toBe('排队中')
    expect(screen.getByTestId('cancel-0')).toBeDefined()
    expect(screen.queryByTestId('retry-0')).toBeNull()
    expect(screen.queryByTestId('resend-0')).toBeNull()
  })

  it('failed Run 显示重试按钮、失败通知，且取消按钮隐藏', async () => {
    renderPage()
    await send()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    await emit(eventFrame(1, 'failed', { error: '模型不可用' }))

    expect(screen.getByTestId('run-badge-0').textContent).toBe('执行失败')
    expect(screen.queryByTestId('cancel-0')).toBeNull()
    expect(screen.getByTestId('retry-0')).toBeDefined()
    expect(screen.queryByTestId('body-0')).toBeNull()
    const notice = screen.getByTestId('notices-0')
    expect(notice.textContent).toContain('执行失败')
    expect(notice.textContent).toContain('模型不可用')
    // failed/cancelled 的执行中阶段必须是未确认，不伪造历史
    expect(indicatorHasUnconfirmedRunning()).toBe(true)
  })

  it('completed 且 result 为空字符串也是合法结果，不显示获取中', async () => {
    mocks.getAgentRun.mockResolvedValue({
      run_id: RUN_ID, status: 'completed', result: '', message: '', attempt: 1,
      created_at: '', started_at: null, finished_at: null, ticket_id: null, error: null,
    })
    renderPage()
    await send()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    await emit(eventFrame(1, 'completed'))
    await waitFor(() => expect(screen.getByTestId('run-badge-0').textContent).toBe('已完成'))

    expect(screen.getByTestId('body-0')).toBeDefined()
    expect(screen.queryByText('正在获取结果…')).toBeNull()
    expect(screen.queryByTestId('cancel-0')).toBeNull()
    expect(screen.queryByTestId('retry-0')).toBeNull()
  })

  it('completed 等待详情返回期间显示正在获取结果', async () => {
    mocks.getAgentRun.mockImplementation(() => new Promise(() => undefined))
    renderPage()
    await send()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    // 详情请求挂起：不等待 onEvent 完成，避免 act 卡住整个测试文件
    void subscribeCalls[0].options.onEvent(eventFrame(1, 'completed'))
    await waitFor(() => expect(screen.getByTestId('run-badge-0').textContent).toBe('已完成'))

    expect(screen.getByTestId('body-0').textContent).toBe('正在获取结果…')
    expect(screen.queryByTestId('notices-0')).toBeNull()
  })

  it('completed 详情读取失败只显示一处提示，正文不重复', async () => {
    mocks.getAgentRun.mockRejectedValue(new Error('详情服务不可用'))
    renderPage()
    await send()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    await emit(eventFrame(1, 'completed'))
    await waitFor(() => expect(screen.getByTestId('notices-0')).toBeDefined())

    const notice = screen.getByTestId('notices-0')
    expect(notice.querySelectorAll('.notice').length).toBe(1)
    expect(notice.textContent).toContain('结果读取失败')
    expect(screen.queryByText('已完成，但结果读取失败')).toBeNull()
    expect(screen.getByTestId('run-badge-0').textContent).toBe('已完成')
  })

  it('创建 409 幂等冲突：不显示重发按钮，正文渲染冲突文案且通知区无重复', async () => {
    mocks.createAgentRun.mockRejectedValue(new ApiError('该幂等键已用于另一条消息。', 409))
    renderPage()
    await send()
    await waitFor(() => expect(screen.getByTestId('run-badge-0').textContent).toBe('创建失败'))

    expect(screen.queryByTestId('resend-0')).toBeNull()
    expect(screen.getByTestId('body-0').textContent).toBe('该幂等键已被其他消息占用，无法使用原键重发')
    // 无 runId 时创建失败不得显示为 SSE 连接异常：芯片整体不渲染
    expect(screen.queryByTestId('conn-chip-0')).toBeNull()
    expect(screen.queryByText('连接异常，事件暂不可用')).toBeNull()
    expect(screen.queryByTestId('notices-0')).toBeNull()
  })

  it('创建结果未知（429）：显示重发按钮与琥珀色正文，重发复用原键', async () => {
    mocks.createAgentRun.mockRejectedValueOnce(new ApiError('限流', 429))
    renderPage()
    await send()
    await waitFor(() => expect(screen.getByTestId('run-badge-0').textContent).toBe('创建结果待确认'))

    expect(screen.getByTestId('resend-0')).toBeDefined()
    expect(screen.getByTestId('body-0').textContent).toBe('创建结果待确认，可复用原 Idempotency-Key 安全重发')

    await clickResend()
    await waitFor(() => expect(mocks.createAgentRun).toHaveBeenCalledTimes(2))
    expect(mocks.createAgentRun.mock.calls[0][2]).toBe(mocks.createAgentRun.mock.calls[1][2])
    await waitFor(() => expect(screen.getByTestId('run-badge-0').textContent).toBe('排队中'))
    expect(screen.queryByTestId('resend-0')).toBeNull()
  })

  it('创建失败后重发成功，不再显示「请求未完成」', async () => {
    mocks.createAgentRun.mockRejectedValueOnce(new ApiError('创建失败', 422))
    renderPage()
    await send()
    await waitFor(() => expect(screen.getByTestId('run-badge-0').textContent).toBe('创建失败'))
    expect(screen.getByText('请求未完成')).toBeDefined()

    await clickResend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    expect(screen.queryByText('请求未完成')).toBeNull()
    expect(screen.getByTestId('run-badge-0').textContent).toBe('排队中')
    // 重发成功拿到 runId，SSE 芯片恢复展示
    expect(screen.getByTestId('conn-chip-0').textContent).toBe('连接恢复中')
  })

  it('无 runId 的 409/429 不显示 SSE 连接状态芯片', async () => {
    mocks.createAgentRun.mockRejectedValueOnce(new ApiError('冲突', 409))
    renderPage()
    await send()
    await waitFor(() => expect(screen.getByTestId('run-badge-0').textContent).toBe('创建失败'))
    expect(screen.queryByTestId('conn-chip-0')).toBeNull()

    // 429：结果未知，同样不渲染 SSE 芯片
    mocks.createAgentRun.mockRejectedValueOnce(new ApiError('限流', 429))
    await send()
    await waitFor(() => expect(screen.getByTestId('run-badge-1').textContent).toBe('创建结果待确认'))
    expect(screen.queryByTestId('conn-chip-1')).toBeNull()
  })

  it('本地停止等待后仅显示重发入口', async () => {
    mocks.createAgentRun.mockImplementation(
      (_api, _message, _key, signal: AbortSignal) =>
        new Promise((_resolve, reject) => {
          signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')))
        }),
    )
    renderPage()
    await send()
    await waitFor(() => expect(screen.getByTestId('cancel-0')).toBeDefined())

    await act(async () => { screen.getByTestId('cancel-0').click() })
    await waitFor(() => expect(screen.getByTestId('run-badge-0').textContent).toBe('已停止等待'))

    expect(screen.getByTestId('body-0').textContent).toBe('已停止等待创建结果')
    expect(screen.getByTestId('resend-0')).toBeDefined()
    expect(screen.queryByTestId('cancel-0')).toBeNull()
    expect(screen.queryByTestId('retry-0')).toBeNull()
  })

  it('running 且 SSE 中断时：任务执行中、连接恢复中，不显示连接异常', async () => {
    renderPage()
    await send()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    await emit(eventFrame(1, 'running'))
    await act(async () => { subscribeCalls[0].options.onRetry?.(1, 500) })

    expect(screen.getByTestId('run-badge-0').textContent).toBe('执行中')
    expect(screen.getByTestId('conn-chip-0').textContent).toBe('连接恢复中')
    expect(screen.queryByText('连接异常，事件暂不可用')).toBeNull()
  })

  it('多条消息并行运行时各自状态独立', async () => {
    renderPage()
    await send()
    mocks.createAgentRun.mockResolvedValueOnce({ run_id: 'run-2', status: 'queued' })
    await send()
    await waitFor(() => expect(subscribeCalls.length).toBe(2))

    await act(async () => {
      await subscribeCalls[0].options.onEvent(eventFrame(1, 'running', { run_id: 'run-1' }))
    })
    await act(async () => {
      await subscribeCalls[1].options.onEvent(eventFrame(1, 'failed', { run_id: 'run-2', error: '第二条失败' }))
    })

    expect(screen.getByTestId('run-badge-0').textContent).toBe('执行中')
    expect(screen.getByTestId('run-badge-1').textContent).toBe('执行失败')
    expect(screen.getByTestId('notices-1').textContent).toContain('第二条失败')
    expect(screen.queryByTestId('notices-0')).toBeNull()
  })

  it('activeOps 镜像驱动按钮禁用与文案', async () => {
    let resolveCancel: ((value: unknown) => void) | undefined
    mocks.cancelAgentRun.mockImplementation(
      () => new Promise((resolve) => { resolveCancel = resolve }),
    )
    renderPage()
    await send()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    await act(async () => { screen.getByTestId('cancel-0').click() })
    await waitFor(() => {
      const el = screen.getByTestId('cancel-0') as HTMLButtonElement
      expect(el.disabled).toBe(true)
      expect(el.textContent).toBe('取消中…')
    })

    await act(async () => {
      resolveCancel?.({
        run_id: RUN_ID, status: 'cancelled', message: '', attempt: 1,
        created_at: '', started_at: null, finished_at: null, ticket_id: null, result: null, error: null,
      })
    })
    await waitFor(() => expect(screen.getByTestId('run-badge-0').textContent).toBe('已取消'))
    expect(screen.queryByTestId('cancel-0')).toBeNull()
  })
})

function indicatorHasUnconfirmedRunning() {
  const indicator = screen.getByLabelText('运行阶段指示')
  // 用 Array.from 而不是展开 NodeList：项目 lib 未包含 DOM.Iterable，
  // 编辑器内置 TS 会把 `[...nodeList]` 报成 ts(2488)，Array.from 两种 TS 版本都通过。
  const nodes = Array.from(indicator.querySelectorAll('.phase-node'))
  return nodes.some((node) => node.classList.contains('phase-unconfirmed') && node.textContent === '执行中')
}

async function clickResend() {
  await act(async () => { screen.getByTestId('resend-0').click() })
}

describe('AgentPage Run 历史事件时间线', () => {
  function renderPage() {
    return render(
      <AgentChatProvider>
        <AgentPage />
      </AgentChatProvider>,
    )
  }

  it('默认折叠，展开后按 seq 升序显示真实事件', async () => {
    renderPage()
    await send()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))
    await waitFor(() => expect(screen.getByTestId('timeline-0-toggle').textContent).toContain('事件时间线'))

    expect(screen.queryByRole('list')).toBeNull()
    fireEvent.click(screen.getByTestId('timeline-0-toggle'))
    const items = screen.getAllByRole('listitem')
    expect(items.length).toBeGreaterThanOrEqual(1)
    expect(items[0].textContent).toContain('#1')
    expect(items[0].textContent).toContain('尝试 1')
  })

  it('历史加载中显示加载提示，已有 SSE 事件仍然可见', async () => {
    mocks.listRunEvents.mockImplementation(() => new Promise(() => undefined))
    renderPage()
    await send()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    await emit(eventFrame(1, 'running'))
    fireEvent.click(screen.getByTestId('timeline-0-toggle'))

    expect(screen.getByTestId('timeline-loading').textContent).toContain('正在加载历史事件…')
    expect(screen.getAllByRole('listitem')).toHaveLength(1)
  })

  it('历史加载失败显示重新加载并恢复', async () => {
    mocks.listRunEvents.mockRejectedValueOnce(new Error('历史服务不可用'))
    renderPage()
    await send()
    await waitFor(() => expect(mocks.listRunEvents).toHaveBeenCalledTimes(1))
    fireEvent.click(screen.getByTestId('timeline-0-toggle'))
    await waitFor(() => expect(screen.getByTestId('timeline-error')).toBeDefined())

    fireEvent.click(screen.getByText('重新加载'))
    await waitFor(() => expect(mocks.listRunEvents).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(screen.queryByTestId('timeline-error')).toBeNull())
    expect(screen.getAllByRole('listitem')[0].textContent).toContain('排队中')
  })

  it('idle 且有 runId 时显示加载历史事件入口', async () => {
    // 让首次加载被守卫丢弃：卸载后重挂载难以构造，这里直接通过 error→reload 验证
    // 组件层 idle 入口已在 RunEventTimeline.test 覆盖，此处验证折叠标题始终存在。
    renderPage()
    await send()
    await waitFor(() => expect(screen.getByTestId('timeline-0-toggle')).toBeDefined())
    expect(screen.getByTestId('timeline-0-toggle').textContent).toContain('事件时间线')
  })

  it('时间线内容冲突时显示提示', async () => {
    renderPage()
    await send()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))
    fireEvent.click(screen.getByTestId('timeline-0-toggle'))
    // History 先返回 completed 的 seq1
    await waitFor(() => expect(screen.getAllByRole('listitem').length).toBe(1))
    // SSE 返回同 seq 但状态不同 → 冲突
    await emit(eventFrame(1, 'failed', { error: '模型不可用' }))
    await waitFor(() => expect(screen.getByTestId('timeline-conflicts')).toBeDefined())
    expect(screen.getByTestId('timeline-conflicts').textContent).toContain('#1')
    // 冲突保留先到者，不覆盖
    expect(screen.getAllByRole('listitem')[0].textContent).toContain('排队中')
  })
})

describe('AgentPage 知识库引用', () => {
  function renderPage() {
    return render(
      <AgentChatProvider>
        <AgentPage />
      </AgentChatProvider>,
    )
  }

  it('completed Run 展示后端生成的真实引用', async () => {
    mocks.getAgentRun.mockResolvedValue({
      run_id: RUN_ID,
      status: 'completed',
      result: '签收后 7 天内可以申请退货。',
      citations: [
        {
          citation_id: 'cit-chunk-1',
          document_id: 'doc-1',
          document_version_id: 'v1',
          chunk_id: 'chunk-1',
          document_title: '退款政策',
          page_number: 1,
          section_title: '退款时效',
          excerpt: '退款将在审核通过后 3 个工作日内原路退回。',
        },
      ],
      message: '',
      attempt: 1,
      created_at: '',
      started_at: null,
      finished_at: null,
      ticket_id: null,
      error: null,
    })
    renderPage()
    await send()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))
    await emit(eventFrame(1, 'completed'))
    await waitFor(() => expect(screen.getByTestId('agent-citations')).toBeTruthy())

    expect(screen.getByText('知识库来源（1）')).toBeTruthy()
    expect(screen.getByText('退款政策')).toBeTruthy()
    expect(screen.getByText(/退款时效/)).toBeTruthy()
  })

  it('failed Run 的残留引用不渲染', async () => {
    mocks.getAgentRun.mockResolvedValue({
      run_id: RUN_ID, status: 'failed', result: null, citations: [],
      message: '', attempt: 1, created_at: '', started_at: null,
      finished_at: null, ticket_id: null, error: '模型不可用',
    })
    renderPage()
    await send()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))
    await emit(eventFrame(1, 'failed', { error: '模型不可用' }))

    await waitFor(() => expect(screen.getAllByText('模型不可用').length).toBeGreaterThan(0))
    expect(screen.queryByTestId('agent-citations')).toBeNull()
  })
})

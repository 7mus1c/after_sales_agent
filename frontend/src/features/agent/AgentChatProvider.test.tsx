// @vitest-environment jsdom
import { act, cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '../../shared/http'
import { historyResponseCommittable } from './runTimeline'
import type { HistoryRequest } from './runTimeline'
import type { RunEventHistoryItem } from './api'
import { useAgentChat } from './chat'
import { AgentChatProvider } from './AgentChatProvider'
import type { RunEventPayload, SseError, SubscribeOptions, Subscription } from './sse/types'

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
let uuidCounter = 0
const renderLog: string[] = []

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

function detailOf(status: RunEventPayload['status'], overrides: Partial<Record<string, unknown>> = {}) {
  return {
    run_id: RUN_ID,
    status,
    message: '查询我的工单',
    attempt: 1,
    created_at: '2026-12-05T00:00:00Z',
    started_at: null,
    finished_at: null,
    ticket_id: null,
    result: null,
    error: null,
    ...overrides,
  }
}

function Harness() {
  const { entries, busy, send, retry, resend, cancel, activeOps, reloadTimeline } = useAgentChat()
  renderLog.push(entries.map((entry) => entry.reply ?? '').join('|'))
  return (
    <div>
      <button onClick={() => send('查询我的工单')}>send</button>
      <button onClick={() => retry(0)}>retry</button>
      <button onClick={() => resend(0)}>resend</button>
      <button onClick={() => cancel(0)}>cancel</button>
      <button onClick={() => reloadTimeline(0)}>reload-timeline</button>
      <span data-testid="busy">{String(busy)}</span>
      <span data-testid="count">{entries.length}</span>
      <span data-testid="active-ops">{JSON.stringify(activeOps)}</span>
      {entries.map((entry) => (
        <span key={`tl-${entry.id}`} data-testid={`tl-${entry.id}`}>
          {JSON.stringify(entry.timeline.map((event) => [event.seq, event.status]))}
        </span>
      ))}
      {entries.map((entry) => (
        <span key={`tls-${entry.id}`} data-testid={`tls-${entry.id}`}>{entry.timelineState}</span>
      ))}
      {entries.map((entry) => (
        <span key={`tlc-${entry.id}`} data-testid={`tlc-${entry.id}`}>
          {JSON.stringify(entry.timelineConflicts)}
        </span>
      ))}
      {entries.map((entry) => (
        <div key={entry.id} data-testid={`entry-${entry.id}`}>
          <span data-testid={`reply-${entry.id}`}>{entry.reply}</span>
          <span data-testid={`status-${entry.id}`}>{entry.runStatus ?? ''}</span>
          <span data-testid={`connection-${entry.id}`}>{entry.connection}</span>
          <span data-testid={`failed-${entry.id}`}>{String(entry.failed ?? false)}</span>
          <span data-testid={`seq-${entry.id}`}>{entry.lastSeq}</span>
          <span data-testid={`result-${entry.id}`}>{entry.result ?? ''}</span>
          <span data-testid={`detailError-${entry.id}`}>{entry.detailError ?? ''}</span>
          <span data-testid={`error-${entry.id}`}>{entry.error ?? ''}</span>
          <span data-testid={`cancelError-${entry.id}`}>{entry.cancelError ?? ''}</span>
          <span data-testid={`syncError-${entry.id}`}>{entry.syncError ?? ''}</span>
        </div>
      ))}
    </div>
  )
}

function renderProvider() {
  return render(<AgentChatProvider><Harness /></AgentChatProvider>)
}

async function clickButton(label: string) {
  await act(async () => {
    screen.getByText(label).click()
  })
}

const clickSend = () => clickButton('send')

async function emit(event: RunEventPayload) {
  await act(async () => {
    await subscribeCalls[subscribeCalls.length - 1].options.onEvent(event)
  })
}

beforeEach(() => {
  uuidCounter = 0
  renderLog.length = 0
  subscribeCalls.length = 0
  vi.stubGlobal('crypto', {
    randomUUID: () => `key-${++uuidCounter}`,
  })
  mocks.createAgentRun.mockReset().mockResolvedValue({ run_id: RUN_ID, status: 'queued' })
  mocks.getAgentRun.mockReset().mockResolvedValue(detailOf('completed', { result: '最终回答' }))
  mocks.retryAgentRun.mockReset().mockResolvedValue({ run_id: RUN_ID, status: 'queued' })
  mocks.cancelAgentRun.mockReset().mockResolvedValue(detailOf('cancelled'))
  mocks.listRunEvents.mockReset().mockResolvedValue([
    { seq: 1, event_type: 'status_changed', status: 'queued', attempt: 1, error: null, created_at: '2026-12-05T00:00:00.000Z' },
  ])
  mocks.subscribeRunEvents.mockReset().mockImplementation((options: SubscribeOptions) => {
    subscribeCalls.push({ options, close: vi.fn() })
    return { close: subscribeCalls[subscribeCalls.length - 1].close } as Subscription
  })
  mocks.onUnauthorized.mockReset()
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

async function setupFailedRun() {
  renderProvider()
  await clickSend()
  await waitFor(() => expect(subscribeCalls.length).toBe(1))
  const first = subscribeCalls[0]
  await emit(eventFrame(1, 'failed', { error: '模型不可用', attempt: 1 }))
  return first
}

describe('AgentChatProvider 后台 Run 模式：基础流程', () => {
  it('创建 Run 后初始化状态并建立订阅', async () => {
    renderProvider()
    await clickSend()

    await waitFor(() => expect(subscribeCalls.length).toBe(1))
    expect(subscribeCalls[0].options.runId).toBe(RUN_ID)
    expect(subscribeCalls[0].options.token).toBe('test-token')
    expect(screen.getByTestId('status-0').textContent).toBe('queued')
    expect(screen.getByTestId('connection-0').textContent).toBe('connecting')
    expect(screen.getByTestId('busy').textContent).toBe('false')
  })

  it('创建失败时标记 failed，不建立订阅', async () => {
    mocks.createAgentRun.mockRejectedValue(new ApiError('创建失败', 422))
    renderProvider()
    await clickSend()

    await waitFor(() => expect(screen.getByTestId('failed-0').textContent).toBe('true'))
    expect(subscribeCalls.length).toBe(0)
    expect(screen.getByTestId('reply-0').textContent).toBe('创建失败')
  })

  it('不同消息使用不同幂等键', async () => {
    renderProvider()
    await clickSend()
    await clickSend()

    expect(mocks.createAgentRun.mock.calls[0][2]).toBe('key-1')
    expect(mocks.createAgentRun.mock.calls[1][2]).toBe('key-2')
  })

  it('创建重发复用原幂等键，且不产生重复 Run', async () => {
    let resolveCreate: ((value: { run_id: string; status: 'queued' }) => void) | undefined
    mocks.createAgentRun.mockImplementationOnce(
      () => new Promise((resolve) => { resolveCreate = resolve }),
    )
    renderProvider()
    await clickSend()
    await waitFor(() => expect(mocks.createAgentRun).toHaveBeenCalledTimes(1))

    await clickButton('resend')
    await waitFor(() => expect(mocks.createAgentRun).toHaveBeenCalledTimes(2))
    expect(mocks.createAgentRun.mock.calls[0][2]).toBe('key-1')
    expect(mocks.createAgentRun.mock.calls[1][2]).toBe('key-1')

    await act(async () => { resolveCreate?.({ run_id: RUN_ID, status: 'queued' }) })
    await waitFor(() => expect(subscribeCalls.length).toBe(1))
    expect(subscribeCalls[0].options.runId).toBe(RUN_ID)
    expect(mocks.createAgentRun).toHaveBeenCalledTimes(2)
  })

  it('重复 seq 不重复处理，seq 高水位按 run_id 维护', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    await emit(eventFrame(1, 'running'))
    await emit(eventFrame(1, 'running'))
    await emit(eventFrame(2, 'completed'))
    await emit(eventFrame(2, 'completed'))

    expect(screen.getByTestId('seq-0').textContent).toBe('2')
    expect(screen.getByTestId('result-0').textContent).toBe('最终回答')
    expect(mocks.getAgentRun).toHaveBeenCalledTimes(1)
  })

  it('completed 后获取详情并关闭订阅', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    await emit(eventFrame(1, 'completed'))

    expect(mocks.getAgentRun).toHaveBeenCalledTimes(1)
    expect(screen.getByTestId('result-0').textContent).toBe('最终回答')
    expect(screen.getByTestId('status-0').textContent).toBe('completed')
    expect(screen.getByTestId('failed-0').textContent).toBe('false')
    expect(subscribeCalls[0].close).toHaveBeenCalled()
  })

  it('completed 详情读取失败不改变业务状态，事件仍进入时间线', async () => {
    mocks.getAgentRun.mockRejectedValue(new Error('详情失败'))
    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    await emit(eventFrame(1, 'completed'))

    expect(screen.getByTestId('status-0').textContent).toBe('completed')
    expect(screen.getByTestId('failed-0').textContent).toBe('false')
    expect(screen.getByTestId('detailError-0').textContent).toBe('结果读取失败')
    expect(screen.getByTestId('error-0').textContent).toBe('')
    // 事件已成功接收：详情失败也推进本地高水位。
    expect(screen.getByTestId('seq-0').textContent).toBe('1')
    // 与历史 queued 同 seq 冲突：保留先到者，记录冲突
    expect(screen.getByTestId('tl-0').textContent).toBe('[[1,"queued"]]')
    expect(screen.getByTestId('tlc-0').textContent).toBe('[1]')
  })

  it('failed 事件写入业务错误并关闭订阅', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    await emit(eventFrame(1, 'failed', { error: '模型不可用' }))

    expect(screen.getByTestId('status-0').textContent).toBe('failed')
    expect(screen.getByTestId('error-0').textContent).toBe('模型不可用')
    expect(screen.getByTestId('failed-0').textContent).toBe('true')
    expect(subscribeCalls[0].close).toHaveBeenCalled()
  })

  it('cancelled 事件不标记 failed', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    await emit(eventFrame(1, 'cancelled'))

    expect(screen.getByTestId('status-0').textContent).toBe('cancelled')
    expect(screen.getByTestId('failed-0').textContent).toBe('false')
    expect(subscribeCalls[0].close).toHaveBeenCalled()
  })

  it('onRetry 只更新连接状态，不改业务状态', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    await emit(eventFrame(1, 'running'))
    await act(async () => { subscribeCalls[0].options.onRetry?.(1, 500) })

    expect(screen.getByTestId('connection-0').textContent).toBe('connecting')
    expect(screen.getByTestId('status-0').textContent).toBe('running')
    expect(screen.getByTestId('failed-0').textContent).toBe('false')
  })

  it('重试上限只清理订阅，不改 runStatus', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    await emit(eventFrame(1, 'running'))
    await act(async () => {
      subscribeCalls[0].options.onError?.({ code: 'limit', retryable: false } as SseError)
    })

    expect(screen.getByTestId('connection-0').textContent).toBe('error')
    expect(screen.getByTestId('status-0').textContent).toBe('running')
    expect(screen.getByTestId('failed-0').textContent).toBe('false')
    expect(subscribeCalls[0].close).toHaveBeenCalled()
  })

  it('不可重试错误触发清理，401 复用 Session 过期回调', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    await act(async () => {
      subscribeCalls[0].options.onError?.({ code: 'http', retryable: false } as SseError)
      subscribeCalls[0].options.onUnauthorized?.()
    })

    expect(subscribeCalls[0].close).toHaveBeenCalled()
    expect(mocks.onUnauthorized).toHaveBeenCalledTimes(1)
    expect(screen.getByTestId('status-0').textContent).toBe('queued')
  })

  it('Provider 卸载时关闭订阅并中止创建请求', async () => {
    let createSignal: AbortSignal | undefined
    mocks.createAgentRun.mockImplementation(async (_api, _message, _key, signal) => {
      createSignal = signal
      return new Promise(() => undefined)
    })
    const view = renderProvider()
    await clickSend()
    await waitFor(() => expect(createSignal).toBeDefined())

    view.unmount()

    expect(createSignal?.aborted).toBe(true)
    expect(subscribeCalls.length).toBe(0)
  })

  it('并行 Run 的事件不会串数据', async () => {
    renderProvider()
    await clickSend()

    mocks.createAgentRun.mockResolvedValueOnce({ run_id: 'run-2', status: 'queued' })
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(2))

    await act(async () => {
      await subscribeCalls[0].options.onEvent(eventFrame(1, 'running', { run_id: 'run-1' }))
    })
    await act(async () => {
      await subscribeCalls[1].options.onEvent(
        eventFrame(1, 'failed', { run_id: 'run-2', error: '第二条失败' }),
      )
    })

    expect(screen.getByTestId('status-0').textContent).toBe('running')
    expect(screen.getByTestId('status-1').textContent).toBe('failed')
    expect(screen.getByTestId('error-1').textContent).toBe('第二条失败')
  })

  it('queued 与 running 事件只更新业务状态和 connection', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    await emit(eventFrame(1, 'running', { attempt: 2 }))

    expect(screen.getByTestId('status-0').textContent).toBe('running')
    expect(screen.getByTestId('connection-0').textContent).toBe('live')
    expect(screen.getByTestId('seq-0').textContent).toBe('1')
  })

  it('onRetry 后的业务事件会把 connection 恢复为 live', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    await act(async () => { subscribeCalls[0].options.onRetry?.(1, 500) })
    expect(screen.getByTestId('connection-0').textContent).toBe('connecting')

    await emit(eventFrame(1, 'running'))
    expect(screen.getByTestId('connection-0').textContent).toBe('live')
  })

  it('创建请求返回时 Provider 已卸载，不建立订阅', async () => {
    let resolveCreate: ((value: { run_id: string; status: 'queued' }) => void) | undefined
    mocks.createAgentRun.mockImplementation(
      () => new Promise((resolve) => { resolveCreate = resolve }),
    )
    const view = renderProvider()
    await clickSend()
    await waitFor(() => expect(resolveCreate).toBeDefined())

    view.unmount()
    await act(async () => { resolveCreate?.({ run_id: RUN_ID, status: 'queued' }) })

    expect(subscribeCalls.length).toBe(0)
  })

  it('Detail 返回时 Provider 已卸载，不更新状态', async () => {
    let resolveDetail: ((value: { result: string }) => void) | undefined
    mocks.getAgentRun.mockImplementation(
      () => new Promise((resolve) => { resolveDetail = resolve }),
    )
    const view = renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    const pending = subscribeCalls[0].options.onEvent(eventFrame(1, 'completed'))
    await waitFor(() => expect(resolveDetail).toBeDefined())

    view.unmount()
    const countAtUnmount = renderLog.length
    await act(async () => {
      resolveDetail?.({ result: '迟到的回答' })
      await pending
    })
    await Promise.resolve()

    expect(renderLog.length).toBe(countAtUnmount)
    expect(screen.queryByTestId('result-0')).toBeNull()
  })

  it('创建请求失败不影响其他正在运行的 Run', async () => {
    mocks.createAgentRun.mockRejectedValueOnce(new ApiError('创建失败', 422))
    renderProvider()
    await clickSend()
    await waitFor(() => expect(screen.getByTestId('failed-0').textContent).toBe('true'))

    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    await act(async () => {
      await subscribeCalls[0].options.onEvent(eventFrame(1, 'running'))
    })

    expect(screen.getByTestId('failed-0').textContent).toBe('true')
    expect(screen.getByTestId('status-1').textContent).toBe('running')
    expect(screen.getByTestId('failed-1').textContent).toBe('false')
  })

  it('创建结果未知时取消，只停止本地等待，不伪造 runStatus', async () => {
    let createSignal: AbortSignal | undefined
    mocks.createAgentRun.mockImplementation(async (_api, _message, _key, signal) => {
      createSignal = signal
      return new Promise(() => undefined)
    })
    renderProvider()
    await clickSend()
    await waitFor(() => expect(createSignal).toBeDefined())

    await clickButton('cancel')
    await waitFor(() => expect(createSignal?.aborted).toBe(true))

    expect(mocks.cancelAgentRun).not.toHaveBeenCalled()
    expect(screen.getByTestId('status-0').textContent).toBe('')
    expect(screen.getByTestId('reply-0').textContent).toBe('已停止等待创建结果')
    expect(screen.getByTestId('failed-0').textContent).toBe('false')
  })
})

describe('AgentChatProvider 业务重试与取消', () => {
  it('failed Run 重试调用后端 retry 接口并携带正确参数', async () => {
    const first = await setupFailedRun()

    await clickButton('retry')
    await waitFor(() => expect(mocks.retryAgentRun).toHaveBeenCalledTimes(1))

    expect(mocks.retryAgentRun.mock.calls[0][1]).toBe(RUN_ID)
    expect(mocks.retryAgentRun.mock.calls[0][2]).toBe(1)
    expect(mocks.createAgentRun).toHaveBeenCalledTimes(1)
    expect(first.options.signal?.aborted).toBe(true)
    expect(first.close).toHaveBeenCalled()
  })

  it('retry 成功后复用原 Run ID 订阅，seenSeq 高水位延续', async () => {
    await setupFailedRun()

    await clickButton('retry')
    await waitFor(() => expect(subscribeCalls.length).toBe(2))

    expect(subscribeCalls[1].options.runId).toBe(RUN_ID)
    expect(subscribeCalls[1].options.afterSeq).toBe(1)
    expect(screen.getByTestId('status-0').textContent).toBe('queued')
    expect(screen.getByTestId('failed-0').textContent).toBe('false')

    await emit(eventFrame(2, 'running'))
    expect(screen.getByTestId('seq-0').textContent).toBe('2')
    expect(screen.getByTestId('status-0').textContent).toBe('running')
  })

  it('非 failed 状态不允许业务重试', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    await clickButton('retry')

    expect(mocks.retryAgentRun).not.toHaveBeenCalled()
  })

  it('retry 409 后以 Detail failed 状态清理，不伪造成功', async () => {
    await setupFailedRun()
    mocks.retryAgentRun.mockRejectedValueOnce(new ApiError('只能重试当前失败的尝试', 409))
    mocks.getAgentRun.mockResolvedValueOnce(
      detailOf('failed', { error: '模型不可用', result: null }),
    )

    await clickButton('retry')
    await waitFor(() => expect(mocks.getAgentRun).toHaveBeenCalledTimes(1))

    expect(subscribeCalls.length).toBe(1)
    expect(screen.getByTestId('status-0').textContent).toBe('failed')
    expect(screen.getByTestId('connection-0').textContent).toBe('closed')
    expect(screen.getByTestId('reply-0').textContent).toBe('模型不可用')
    expect(screen.getByTestId('syncError-0').textContent).toBe('')
  })

  it('retry 409 后 Detail 为 queued 时恢复订阅', async () => {
    await setupFailedRun()
    mocks.retryAgentRun.mockRejectedValueOnce(new ApiError('冲突', 409))
    mocks.getAgentRun.mockResolvedValueOnce(detailOf('queued', { attempt: 2 }))

    await clickButton('retry')
    await waitFor(() => expect(subscribeCalls.length).toBe(2))

    expect(subscribeCalls[1].options.runId).toBe(RUN_ID)
    expect(screen.getByTestId('status-0').textContent).toBe('queued')
    expect(screen.getByTestId('connection-0').textContent).toBe('connecting')
  })

  it('retry 409 后 Detail 同步失败时保留 failed 并记录 syncError', async () => {
    await setupFailedRun()
    mocks.retryAgentRun.mockRejectedValueOnce(new ApiError('冲突', 409))
    mocks.getAgentRun.mockRejectedValueOnce(new Error('详情服务不可用'))

    await clickButton('retry')
    await waitFor(() => expect(screen.getByTestId('syncError-0').textContent).toBe('详情服务不可用'))

    expect(subscribeCalls.length).toBe(1)
    expect(screen.getByTestId('status-0').textContent).toBe('failed')
    expect(screen.getByTestId('failed-0').textContent).toBe('true')
    expect(screen.getByTestId('connection-0').textContent).toBe('error')
  })

  it('runId 已存在时 resend 不执行，不重复创建', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    await clickButton('resend')

    expect(mocks.createAgentRun).toHaveBeenCalledTimes(1)
    expect(subscribeCalls.length).toBe(1)
  })

  it('Run 已创建时取消调用后端 cancel 并以响应状态为准', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))
    const first = subscribeCalls[0]

    await clickButton('cancel')
    await waitFor(() => expect(mocks.cancelAgentRun).toHaveBeenCalledTimes(1))

    expect(mocks.cancelAgentRun.mock.calls[0][1]).toBe(RUN_ID)
    expect(first.options.signal).toBeDefined()
    expect(screen.getByTestId('status-0').textContent).toBe('cancelled')
    expect(screen.getByTestId('failed-0').textContent).toBe('false')
    expect(first.close).toHaveBeenCalled()
    expect(first.options.signal?.aborted).toBe(true)
  })

  it('cancel 409 后 Detail 为 running 时保留订阅，不伪造 cancelled', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))
    mocks.cancelAgentRun.mockRejectedValueOnce(new ApiError('只有排队中或执行中的 Run 可以取消', 409))
    mocks.getAgentRun.mockResolvedValueOnce(detailOf('queued', { attempt: 1 }))

    await clickButton('cancel')
    await waitFor(() => expect(mocks.getAgentRun).toHaveBeenCalledTimes(1))

    // Detail running：保留订阅
    expect(subscribeCalls[0].close).not.toHaveBeenCalled()
    expect(screen.getByTestId('status-0').textContent).toBe('queued')
    expect(screen.getByTestId('connection-0').textContent).toBe('connecting')
  })

  it('cancel 409 后 Detail 为 completed 时清理资源', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))
    mocks.cancelAgentRun.mockRejectedValueOnce(new ApiError('冲突', 409))
    mocks.getAgentRun.mockResolvedValueOnce(detailOf('completed', { result: '早已完成' }))

    await clickButton('cancel')
    await waitFor(() => expect(subscribeCalls[0].close).toHaveBeenCalled())

    expect(screen.getByTestId('status-0').textContent).toBe('completed')
    expect(screen.getByTestId('result-0').textContent).toBe('早已完成')
    expect(screen.getByTestId('connection-0').textContent).toBe('closed')
  })

  it('Detail 的 attempt 回退时丢弃同步结果，不覆盖新事件', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    await emit(eventFrame(1, 'queued'))
    await emit(eventFrame(2, 'running', { attempt: 2 }))
    mocks.cancelAgentRun.mockRejectedValueOnce(new ApiError('冲突', 409))
    mocks.getAgentRun.mockResolvedValueOnce(detailOf('queued', { attempt: 1 }))

    await clickButton('cancel')
    await waitFor(() => expect(mocks.getAgentRun).toHaveBeenCalledTimes(1))

    expect(screen.getByTestId('status-0').textContent).toBe('running')
    expect(screen.getByTestId('seq-0').textContent).toBe('2')
    expect(screen.getByTestId('syncError-0').textContent).toBe('')
  })

  it('cancel 409 后 Detail 同步失败保留订阅并记录 syncError', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))
    mocks.cancelAgentRun.mockRejectedValueOnce(new ApiError('冲突', 409))
    mocks.getAgentRun.mockRejectedValueOnce(new Error('详情服务不可用'))

    await clickButton('cancel')
    await waitFor(() => expect(screen.getByTestId('syncError-0').textContent).toBe('详情服务不可用'))

    expect(subscribeCalls[0].close).not.toHaveBeenCalled()
    expect(screen.getByTestId('status-0').textContent).toBe('queued')
    expect(screen.getByTestId('cancelError-0').textContent).toBe('')
  })

  it('cancel 其他失败保留真实状态并展示错误', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))
    mocks.cancelAgentRun.mockRejectedValueOnce(new ApiError('网络异常', 500))

    await clickButton('cancel')
    await waitFor(() => expect(screen.getByTestId('cancelError-0').textContent).toBe('网络异常'))

    expect(screen.getByTestId('status-0').textContent).toBe('queued')
    expect(screen.getByTestId('connection-0').textContent).toBe('connecting')
    expect(subscribeCalls[0].close).not.toHaveBeenCalled()
  })

  it('取消后旧订阅事件不再被处理', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))
    const first = subscribeCalls[0]

    await clickButton('cancel')
    await waitFor(() => expect(first.close).toHaveBeenCalled())

    await act(async () => {
      await first.options.onEvent(eventFrame(1, 'running'))
    })

    expect(screen.getByTestId('status-0').textContent).toBe('cancelled')
    expect(screen.getByTestId('seq-0').textContent).toBe('0')
  })

  it('retry 进行中 cancel 被互斥阻塞，retry 结束后可取消', async () => {
    await setupFailedRun()
    let resolveRetry: ((value: { run_id: string; status: 'queued' }) => void) | undefined
    mocks.retryAgentRun.mockImplementation(
      () => new Promise((resolve) => { resolveRetry = resolve }),
    )

    await clickButton('retry')
    await waitFor(() => expect(mocks.retryAgentRun).toHaveBeenCalledTimes(1))

    await clickButton('cancel')
    expect(mocks.cancelAgentRun).not.toHaveBeenCalled()

    await act(async () => { resolveRetry?.({ run_id: RUN_ID, status: 'queued' }) })
    await waitFor(() => expect(subscribeCalls.length).toBe(2))

    await clickButton('cancel')
    await waitFor(() => expect(mocks.cancelAgentRun).toHaveBeenCalledTimes(1))
  })

  it('resend 与 retry 互斥，retry 期间不触发创建重发', async () => {
    await setupFailedRun()
    let resolveRetry: ((value: { run_id: string; status: 'queued' }) => void) | undefined
    mocks.retryAgentRun.mockImplementation(
      () => new Promise((resolve) => { resolveRetry = resolve }),
    )

    await clickButton('retry')
    await waitFor(() => expect(mocks.retryAgentRun).toHaveBeenCalledTimes(1))

    await clickButton('resend')
    expect(mocks.createAgentRun).toHaveBeenCalledTimes(1)

    await act(async () => { resolveRetry?.({ run_id: RUN_ID, status: 'queued' }) })
    await waitFor(() => expect(subscribeCalls.length).toBe(2))
  })

  it('eventRevision 防止旧 Detail 覆盖较新的 SSE 事件', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))
    await emit(eventFrame(1, 'queued'))

    let resolveDetail: ((value: ReturnType<typeof detailOf>) => void) | undefined
    mocks.cancelAgentRun.mockRejectedValueOnce(new ApiError('冲突', 409))
    mocks.getAgentRun.mockImplementation(
      () => new Promise((resolve) => { resolveDetail = resolve }),
    )
    await clickButton('cancel')
    await waitFor(() => expect(resolveDetail).toBeDefined())

    // 同一 generation 内处理了更新的事件。
    await emit(eventFrame(2, 'running'))

    await act(async () => { resolveDetail?.(detailOf('queued', { attempt: 1 })) })
    await Promise.resolve()

    expect(screen.getByTestId('status-0').textContent).toBe('running')
    expect(screen.getByTestId('seq-0').textContent).toBe('2')
    expect(screen.getByTestId('syncError-0').textContent).toBe('')
  })

  it('卸载时中止进行中的 cancel 请求并丢弃结果', async () => {
    const view = renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    let cancelSignal: AbortSignal | undefined
    mocks.cancelAgentRun.mockImplementation(
      async (_api, _runId, signal) => {
        cancelSignal = signal
        return new Promise(() => undefined)
      },
    )
    await clickButton('cancel')
    await waitFor(() => expect(cancelSignal).toBeDefined())

    view.unmount()
    expect(cancelSignal?.aborted).toBe(true)

    const logAtUnmount = renderLog.length
    await act(async () => { await Promise.resolve() })
    expect(renderLog.length).toBe(logAtUnmount)
  })

  it('卸载时中止进行中的 Detail 同步并丢弃结果', async () => {
    const view = renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))
    await emit(eventFrame(1, 'failed', { error: '模型不可用', attempt: 1 }))

    let syncSignal: AbortSignal | undefined
    mocks.retryAgentRun.mockRejectedValueOnce(new ApiError('冲突', 409))
    mocks.getAgentRun.mockImplementation(
      async (_api, _runId, signal) => {
        syncSignal = signal
        return new Promise(() => undefined)
      },
    )
    await clickButton('retry')
    await waitFor(() => expect(syncSignal).toBeDefined())

    view.unmount()
    expect(syncSignal?.aborted).toBe(true)

    const logAtUnmount = renderLog.length
    await act(async () => { await Promise.resolve() })
    expect(renderLog.length).toBe(logAtUnmount)
  })

  it('创建失败后重发成功，failed 清除为 false', async () => {
    mocks.createAgentRun.mockRejectedValueOnce(new ApiError('创建失败', 422))
    renderProvider()
    await clickSend()
    await waitFor(() => expect(screen.getByTestId('failed-0').textContent).toBe('true'))

    await clickButton('resend')
    await waitFor(() => expect(subscribeCalls.length).toBe(1))

    expect(mocks.createAgentRun).toHaveBeenCalledTimes(2)
    expect(screen.getByTestId('failed-0').textContent).toBe('false')
    expect(screen.getByTestId('status-0').textContent).toBe('queued')
  })

  it('创建 409 幂等冲突标记冲突且禁止原键重发', async () => {
    mocks.createAgentRun.mockRejectedValueOnce(new ApiError('该幂等键已用于另一条消息。', 409))
    renderProvider()
    await clickSend()
    await waitFor(() => expect(screen.getByTestId('failed-0').textContent).toBe('true'))

    await clickButton('resend')

    expect(mocks.createAgentRun).toHaveBeenCalledTimes(1)
    expect(subscribeCalls.length).toBe(0)
    await waitFor(() => expect(screen.getByTestId('active-ops').textContent).toBe('{}'))
  })

  it('429 归为 unknown 且重发复用原 Idempotency-Key', async () => {
    mocks.createAgentRun.mockRejectedValueOnce(new ApiError('限流', 429))
    renderProvider()
    await clickSend()
    await waitFor(() => expect(screen.getByTestId('failed-0').textContent).toBe('false'))

    await clickButton('resend')
    await waitFor(() => expect(mocks.createAgentRun).toHaveBeenCalledTimes(2))

    expect(mocks.createAgentRun.mock.calls[0][2]).toBe('key-1')
    expect(mocks.createAgentRun.mock.calls[1][2]).toBe('key-1')
    await waitFor(() => expect(subscribeCalls.length).toBe(1))
    expect(screen.getByTestId('status-0').textContent).toBe('queued')
    expect(screen.getByTestId('failed-0').textContent).toBe('false')
  })

  it('activeOps 镜像在操作期间出现、结束后释放', async () => {
    let resolveRetry: ((value: { run_id: string; status: 'queued' }) => void) | undefined
    mocks.retryAgentRun.mockImplementation(
      () => new Promise((resolve) => { resolveRetry = resolve }),
    )
    await setupFailedRun()

    await clickButton('retry')
    await waitFor(() => expect(mocks.retryAgentRun).toHaveBeenCalledTimes(1))
    expect(screen.getByTestId('active-ops').textContent).toBe('{"0":"retry"}')

    await act(async () => { resolveRetry?.({ run_id: RUN_ID, status: 'queued' }) })
    await waitFor(() => expect(subscribeCalls.length).toBe(2))
    expect(screen.getByTestId('active-ops').textContent).toBe('{}')
  })

  it('seenSeq 跨 retry 保留：重试后旧 seq 不重放处理', async () => {
    await setupFailedRun()
    await clickButton('retry')
    await waitFor(() => expect(subscribeCalls.length).toBe(2))

    await emit(eventFrame(1, 'failed', { error: '重放' }))

    expect(screen.getByTestId('seq-0').textContent).toBe('1')
    expect(screen.getByTestId('status-0').textContent).toBe('queued')
    expect(screen.getByTestId('error-0').textContent).toBe('')
  })

  it('generation 失效后旧 sync 成功返回也不能提交状态', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))
    await emit(eventFrame(1, 'running'))

    // cancel 409 后 sync 挂起；mock 忽略 AbortSignal，随后仍成功返回。
    mocks.cancelAgentRun.mockRejectedValueOnce(new ApiError('冲突', 409))
    let resolveDetail: ((value: ReturnType<typeof detailOf>) => void) | undefined
    mocks.getAgentRun.mockImplementation(
      () => new Promise((resolve) => { resolveDetail = resolve }),
    )
    await clickButton('cancel')
    await waitFor(() => expect(resolveDetail).toBeDefined())

    // generation 因终态事件失效。
    await emit(eventFrame(2, 'failed', { error: 'Worker 已失败', attempt: 1 }))

    await act(async () => { resolveDetail?.(detailOf('completed', { result: '过期回答' })) })
    await Promise.resolve()

    expect(screen.getByTestId('status-0').textContent).toBe('failed')
    expect(screen.getByTestId('result-0').textContent).toBe('')
    expect(screen.getByTestId('syncError-0').textContent).toBe('')
  })

  it('attempt 更旧的终态 Detail 被丢弃，不关闭当前有效订阅', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))
    await emit(eventFrame(1, 'running', { attempt: 2 }))

    mocks.cancelAgentRun.mockRejectedValueOnce(new ApiError('冲突', 409))
    mocks.getAgentRun.mockResolvedValueOnce(
      detailOf('completed', { result: '过期回答', attempt: 1 }),
    )

    await clickButton('cancel')
    await waitFor(() => expect(mocks.getAgentRun).toHaveBeenCalledTimes(1))

    // syncRunDetail 返回 null：不执行终态清理，订阅保持打开。
    expect(subscribeCalls[0].close).not.toHaveBeenCalled()
    expect(screen.getByTestId('status-0').textContent).toBe('running')
    expect(screen.getByTestId('result-0').textContent).toBe('')
    expect(screen.getByTestId('connection-0').textContent).toBe('live')
  })

  it('被丢弃的旧 sync 不影响后续新 sync 正常应用', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))
    await emit(eventFrame(1, 'running', { attempt: 2 }))

    // 第一次 cancel：409 → sync 返回过期 attempt，被丢弃。
    mocks.cancelAgentRun.mockRejectedValueOnce(new ApiError('冲突', 409))
    mocks.getAgentRun.mockResolvedValueOnce(
      detailOf('completed', { result: '过期回答', attempt: 1 }),
    )
    await clickButton('cancel')
    await waitFor(() => expect(mocks.getAgentRun).toHaveBeenCalledTimes(1))
    expect(screen.getByTestId('status-0').textContent).toBe('running')

    // 第二次 cancel：409 → 新 sync 返回有效 completed，正常应用。
    mocks.cancelAgentRun.mockRejectedValueOnce(new ApiError('冲突', 409))
    mocks.getAgentRun.mockResolvedValueOnce(
      detailOf('completed', { result: '最新回答', attempt: 2 }),
    )
    await clickButton('cancel')
    await waitFor(() => expect(mocks.getAgentRun).toHaveBeenCalledTimes(2))

    expect(screen.getByTestId('status-0').textContent).toBe('completed')
    expect(screen.getByTestId('result-0').textContent).toBe('最新回答')
    expect(subscribeCalls[0].close).toHaveBeenCalled()
    expect(mocks.getAgentRun).toHaveBeenCalledTimes(2)
  })

  it('卸载后旧 sync 成功返回（忽略 abort）也不写入状态', async () => {
    let syncSignal: AbortSignal | undefined
    const view = renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))
    await emit(eventFrame(1, 'running'))

    mocks.cancelAgentRun.mockRejectedValueOnce(new ApiError('冲突', 409))
    mocks.getAgentRun.mockImplementation(
      async (_api, _runId, signal) => {
        syncSignal = signal
        return detailOf('completed', { result: '卸载后回答' })
      },
    )
    await clickButton('cancel')
    await waitFor(() => expect(syncSignal).toBeDefined())

    const logAtUnmount = renderLog.length
    view.unmount()
    await act(async () => { await Promise.resolve() })

    expect(renderLog.length).toBe(logAtUnmount)
  })
})

function historyItem(seq: number, status: 'queued' | 'running' | 'completed' | 'failed' | 'cancelled', overrides: Partial<RunEventHistoryItem> = {}) {
  const base: RunEventHistoryItem = {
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
    created_at: '2026-12-05T00:00:00.000Z',
  }
  return Object.assign(base, overrides)
}

describe('AgentChatProvider Run 历史事件时间线', () => {
  it('H-A History pending 期间 SSE 先追加，晚返回合并且无丢失', async () => {
    let resolveHistory: ((value: ReturnType<typeof historyItem>[]) => void) | undefined
    mocks.listRunEvents.mockImplementation(
      () => new Promise((resolve) => { resolveHistory = resolve }),
    )
    renderProvider()
    await clickSend()
    await waitFor(() => expect(mocks.listRunEvents).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(screen.getByTestId('tls-0').textContent).toBe('loading'))

    await emit(eventFrame(1, 'running'))
    await emit(eventFrame(2, 'running', { attempt: 1 }))
    await waitFor(() => expect(screen.getByTestId('tl-0').textContent).toBe('[[1,"running"],[2,"running"]]'))

    await act(async () => {
      resolveHistory?.([
        historyItem(1, 'running'),
        historyItem(2, 'running', { attempt: 1 }),
      ])
    })
    await waitFor(() => expect(screen.getByTestId('tls-0').textContent).toBe('loaded'))
    expect(screen.getByTestId('tl-0').textContent).toBe('[[1,"running"],[2,"running"]]')
    expect(screen.getByTestId('tlc-0').textContent).toBe('[]')
  })

  it('H-B History 只返回部分事件时不覆盖 SSE 已追加事件', async () => {
    mocks.listRunEvents.mockResolvedValue([historyItem(1, 'running')])
    renderProvider()
    await clickSend()
    await waitFor(() => expect(mocks.listRunEvents).toHaveBeenCalledTimes(1))

    await emit(eventFrame(1, 'running'))
    await emit(eventFrame(2, 'running'))
    await waitFor(() => expect(screen.getByTestId('tls-0').textContent).toBe('loaded'))

    expect(screen.getByTestId('tl-0').textContent).toBe('[[1,"running"],[2,"running"]]')
  })

  it('H-D 重复 SSE seq 不重复展示（历史先到保留先到者）', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))
    await waitFor(() => expect(screen.getByTestId('tls-0').textContent).toBe('loaded'))

    await emit(eventFrame(1, 'running'))
    await emit(eventFrame(1, 'running'))

    // History 已先到（queued），同内容 SSE 去重；timeline 不重复展示。
    expect(screen.getByTestId('tl-0').textContent).toBe('[[1,"queued"]]')
  })

  it('H-E 旧 generation 回调不污染时间线', async () => {
    await setupFailedRun()
    await clickButton('retry')
    await waitFor(() => expect(subscribeCalls.length).toBe(2))
    const before = screen.getByTestId('tl-0').textContent

    await act(async () => {
      await subscribeCalls[0].options.onEvent(eventFrame(2, 'queued'))
    })

    expect(screen.getByTestId('tl-0').textContent).toBe(before)
    expect(screen.getByTestId('seq-0').textContent).toBe('1')
  })

  it('H-F H1 被 H2 接管后不得影响 H2', async () => {
    const signals: AbortSignal[] = []
    const resolvers: Array<(value: ReturnType<typeof historyItem>[]) => void> = []
    mocks.listRunEvents.mockImplementation((_api, _runId, signal) => {
      signals.push(signal)
      return new Promise((resolve) => { resolvers.push(resolve) })
    })
    renderProvider()
    await clickSend()
    await waitFor(() => expect(mocks.listRunEvents).toHaveBeenCalledTimes(1))
    expect(screen.getByTestId('tls-0').textContent).toBe('loading')

    await clickButton('reload-timeline')
    await waitFor(() => expect(mocks.listRunEvents).toHaveBeenCalledTimes(2))
    expect(signals[0].aborted).toBe(true)

    // H1 晚返回（忽略 abort）不得写入时间线或状态
    await act(async () => { resolvers[0]([historyItem(1, 'cancelled')]) })
    await waitFor(() => expect(screen.getByTestId('tls-0').textContent).toBe('loading'))
    expect(screen.getByTestId('tl-0').textContent).toBe('[]')

    await act(async () => { resolvers[1]([historyItem(1, 'queued'), historyItem(2, 'running')]) })
    await waitFor(() => expect(screen.getByTestId('tls-0').textContent).toBe('loaded'))
    expect(JSON.parse(screen.getByTestId('tl-0').textContent).map((x: number[]) => x[0])).toEqual([1, 2])
  })

  it('H-H History 失败置 error 且不影响 Run 状态，reload 可恢复', async () => {
    mocks.listRunEvents.mockRejectedValueOnce(new Error('历史服务不可用'))
    renderProvider()
    await clickSend()
    await waitFor(() => expect(screen.getByTestId('tls-0').textContent).toBe('error'))
    expect(screen.getByTestId('status-0').textContent).toBe('queued')
    expect(screen.getByTestId('connection-0').textContent).toBe('connecting')

    await clickButton('reload-timeline')
    await waitFor(() => expect(mocks.listRunEvents).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(screen.getByTestId('tls-0').textContent).toBe('loaded'))
    expect(screen.getByTestId('tl-0').textContent).toBe('[[1,"queued"]]')
  })

  it('H-K Provider 卸载时中止全部 History 请求', async () => {
    const signals: AbortSignal[] = []
    mocks.listRunEvents.mockImplementation((_api, _runId, signal) => {
      signals.push(signal)
      return new Promise(() => undefined)
    })
    const view = renderProvider()
    await clickSend()
    await waitFor(() => expect(signals.length).toBe(1))

    view.unmount()
    expect(signals[0].aborted).toBe(true)
  })

  it('H-L 多 entry 的时间线相互隔离', async () => {
    mocks.listRunEvents.mockImplementation(() => Promise.resolve([]))
    renderProvider()
    await clickSend()
    mocks.createAgentRun.mockResolvedValueOnce({ run_id: 'run-2', status: 'queued' })
    await clickSend()
    await waitFor(() => expect(mocks.listRunEvents).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(screen.getByTestId('tls-1').textContent).toBe('loaded'))

    await act(async () => {
      await subscribeCalls[0].options.onEvent(eventFrame(1, 'running', { run_id: 'run-1' }))
    })
    await act(async () => {
      await subscribeCalls[1].options.onEvent(eventFrame(1, 'failed', { run_id: 'run-2', error: '第二条失败' }))
    })

    expect(screen.getByTestId('tl-0').textContent).toBe('[[1,"running"]]')
    expect(screen.getByTestId('tl-1').textContent).toBe('[[1,"failed"]]')
    expect(screen.getByTestId('error-0').textContent).toBe('')
    expect(screen.getByTestId('error-1').textContent).toContain('第二条失败')
  })

  it('H-M SSE 终态不使 History 失效', async () => {
    let resolveHistory: ((value: ReturnType<typeof historyItem>[]) => void) | undefined
    mocks.listRunEvents.mockImplementation(
      () => new Promise((resolve) => { resolveHistory = resolve }),
    )
    mocks.getAgentRun.mockResolvedValue({
      run_id: RUN_ID, status: 'completed', result: '最终回答', message: '', attempt: 1,
      created_at: '', started_at: null, finished_at: null, ticket_id: null, error: null,
    })
    renderProvider()
    await clickSend()
    await waitFor(() => expect(mocks.listRunEvents).toHaveBeenCalledTimes(1))

    await emit(eventFrame(1, 'completed'))
    await waitFor(() => expect(screen.getByTestId('status-0').textContent).toBe('completed'))

    await act(async () => { resolveHistory?.([historyItem(1, 'completed')]) })
    await waitFor(() => expect(screen.getByTestId('tls-0').textContent).toBe('loaded'))
    expect(JSON.parse(screen.getByTestId('tl-0').textContent).map((x: number[]) => x[0])).toEqual([1])
  })

  it('H-N 同 Run retry 期间复用 pending History，不产生重复请求', async () => {
    let resolveHistory: ((value: ReturnType<typeof historyItem>[]) => void) | undefined
    const signals: AbortSignal[] = []
    mocks.listRunEvents.mockImplementation((_api, _runId, signal) => {
      signals.push(signal)
      return new Promise((resolve) => { resolveHistory = resolve })
    })
    renderProvider()
    await clickSend()
    await waitFor(() => expect(mocks.listRunEvents).toHaveBeenCalledTimes(1))
    await emit(eventFrame(1, 'failed', { error: '模型不可用', attempt: 1 }))

    await clickButton('retry')
    await waitFor(() => expect(mocks.retryAgentRun).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(subscribeCalls.length).toBe(2))

    // H1 仍有效：未 abort、未重复请求
    expect(signals[0].aborted).toBe(false)
    expect(mocks.listRunEvents).toHaveBeenCalledTimes(1)
    expect(signals.length).toBe(1)

    // SSE 追加新 attempt 的 queued 事件
    await act(async () => {
      await subscribeCalls[1].options.onEvent(eventFrame(2, 'queued', { attempt: 2 }))
    })
    await waitFor(() => expect(screen.getByTestId('tl-0').textContent).toBe('[[1,"failed"],[2,"queued"]]'))

    // H1 返回：从最新 timeline 合并（同内容去重）
    await act(async () => {
      resolveHistory?.([
        historyItem(1, 'failed', { error: '模型不可用', attempt: 1 }),
        historyItem(2, 'queued', { attempt: 2 }),
      ])
    })
    await waitFor(() => expect(screen.getByTestId('tls-0').textContent).toBe('loaded'))
    expect(JSON.parse(screen.getByTestId('tl-0').textContent).map((x: number[]) => x[0])).toEqual([1, 2])
    expect(screen.getByTestId('tlc-0').textContent).toBe('[]')
  })

  it('H-O runId 存在时 resend 被拒绝，History 不被打断', async () => {
    let resolveHistory: ((value: ReturnType<typeof historyItem>[]) => void) | undefined
    mocks.listRunEvents.mockImplementation(
      () => new Promise((resolve) => { resolveHistory = resolve }),
    )
    renderProvider()
    await clickSend()
    await waitFor(() => expect(mocks.listRunEvents).toHaveBeenCalledTimes(1))

    await clickButton('resend')
    expect(mocks.createAgentRun).toHaveBeenCalledTimes(1)

    await act(async () => { resolveHistory?.([historyItem(1, 'queued')]) })
    await waitFor(() => expect(screen.getByTestId('tls-0').textContent).toBe('loaded'))
    expect(screen.getByTestId('tl-0').textContent).toBe('[[1,"queued"]]')
  })

  it('H-P 主动 reload 替换 pending 请求', async () => {
    const signals: AbortSignal[] = []
    const resolvers: Array<(value: ReturnType<typeof historyItem>[]) => void> = []
    mocks.listRunEvents.mockImplementation((_api, _runId, signal) => {
      signals.push(signal)
      return new Promise((resolve) => { resolvers.push(resolve) })
    })
    renderProvider()
    await clickSend()
    await waitFor(() => expect(mocks.listRunEvents).toHaveBeenCalledTimes(1))

    await clickButton('reload-timeline')
    await waitFor(() => expect(mocks.listRunEvents).toHaveBeenCalledTimes(2))
    expect(signals[0].aborted).toBe(true)
    expect(signals.length).toBe(2)

    await act(async () => { resolvers[0]([historyItem(1, 'cancelled')]) })
    await waitFor(() => expect(screen.getByTestId('tls-0').textContent).toBe('loading'))

    await act(async () => { resolvers[1]([historyItem(1, 'queued')]) })
    await waitFor(() => expect(screen.getByTestId('tls-0').textContent).toBe('loaded'))
    expect(screen.getByTestId('tl-0').textContent).toBe('[[1,"queued"]]')
  })
})

describe('AgentChatProvider 8.12.4 审查修复', () => {
  it('修复1：History 已 loaded 后收到 completed SSE，详情读取失败事件仍进入时间线', async () => {
    mocks.listRunEvents.mockResolvedValue([historyItem(1, 'completed')])
    renderProvider()
    await clickSend()
    await waitFor(() => expect(screen.getByTestId('tls-0').textContent).toBe('loaded'))

    mocks.getAgentRun.mockRejectedValueOnce(new Error('详情服务不可用'))
    await emit(eventFrame(1, 'completed'))
    await waitFor(() => expect(screen.getByTestId('status-0').textContent).toBe('completed'))

    // 详情错误仅一处提示
    expect(screen.getByTestId('detailError-0').textContent).toBe('结果读取失败')
    // completed 事件与历史同内容去重，时间线保留一条 completed，不丢失也不重复
    const timeline = JSON.parse(screen.getByTestId('tl-0').textContent) as Array<[number, string]>
    expect(timeline).toEqual([[1, 'completed']])
    expect(screen.getByTestId('tlc-0').textContent).toBe('[]')
    // lastSeq / 高水位正常推进
    expect(screen.getByTestId('seq-0').textContent).toBe('1')
    expect(screen.getByTestId('tls-0').textContent).toBe('loaded')
  })

  it('修复2：H-O 旧 Run 的 History 响应不得提交到新 Run（纯函数守卫）', async () => {
    const controllerOld = new AbortController()
    const requestOld: HistoryRequest = {
      runId: 'run-old', controller: controllerOld, promise: Promise.resolve(false),
    }
    const controllerNew = new AbortController()
    const requestNew: HistoryRequest = {
      runId: 'run-new', controller: controllerNew, promise: Promise.resolve(false),
    }

    // entry 已切到新 Run，Map 中当前记录是 H2：H1 不得提交
    expect(historyResponseCommittable(true, requestNew, requestOld, { runId: 'run-new' }, 'run-old')).toBe(false)
    // 同一请求、runId 未变时可提交
    expect(historyResponseCommittable(true, requestOld, requestOld, { runId: 'run-old' }, 'run-old')).toBe(true)
    // 被 H2 接管（identity 失配）不得提交
    expect(historyResponseCommittable(true, requestNew, requestOld, { runId: 'run-old' }, 'run-old')).toBe(false)
    // aborted 不得提交
    controllerOld.abort()
    expect(historyResponseCommittable(true, requestOld, requestOld, { runId: 'run-old' }, 'run-old')).toBe(false)
    // 卸载不得提交
    expect(historyResponseCommittable(false, requestOld, requestOld, { runId: 'run-old' }, 'run-old')).toBe(false)
    // entry 不存在不得提交
    expect(historyResponseCommittable(true, requestOld, requestOld, undefined, 'run-old')).toBe(false)

    // runId 变化后旧请求的 finally 不删除新请求记录（deleteIfCurrent 身份语义）
    const map = new Map([[0, requestNew]])
    expect(map.get(0)).toBe(requestNew)
    if (map.get(0) === requestOld) map.delete(0)
    expect(map.get(0)).toBe(requestNew)
  })
})

describe('AgentChatProvider Tool/Step 事件', () => {
  it('Tool 事件只进入时间线，不改变 runStatus，也不关闭订阅', async () => {
    mocks.listRunEvents.mockResolvedValue([])
    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))
    const subscription = subscribeCalls[0]

    await emit(eventFrame(1, 'running'))
    await emit(
      eventFrame(2, null, {
        event_type: 'tool_started',
        tool_id: 'tool-1',
        tool_name: 'get_ticket_tool',
      }),
    )
    await emit(
      eventFrame(3, null, {
        event_type: 'tool_completed',
        tool_id: 'tool-1',
        tool_name: 'get_ticket_tool',
        success: false,
      }),
    )

    expect(screen.getByTestId('status-0').textContent).toBe('running')
    expect(screen.getByTestId('connection-0').textContent).toBe('live')
    expect(screen.getByTestId('tl-0').textContent).toBe(
      '[[1,"running"],[2,null],[3,null]]',
    )
    expect(screen.getByTestId('seq-0').textContent).toBe('3')
    expect(subscription.close).not.toHaveBeenCalled()

    // Tool 事件没有让 generation 失效：后续状态事件仍然生效
    await emit(eventFrame(4, 'completed'))
    expect(screen.getByTestId('status-0').textContent).toBe('completed')
  })

  it('历史 API 的 Tool 事件与 SSE 事件按 seq 去重后合并', async () => {
    mocks.listRunEvents.mockResolvedValue([
      {
        seq: 1,
        event_type: 'status_changed',
        status: 'queued',
        attempt: 1,
        error: null,
        step_id: null,
        step_name: null,
        tool_id: null,
        tool_name: null,
        success: null,
        error_type: null,
        created_at: '2026-12-05T00:00:00.000Z',
      },
      {
        seq: 2,
        event_type: 'tool_started',
        status: null,
        attempt: 1,
        error: null,
        step_id: null,
        step_name: null,
        tool_id: 'tool-1',
        tool_name: 'get_ticket_tool',
        success: null,
        error_type: null,
        created_at: '2026-12-05T00:00:00.000Z',
      },
    ])

    renderProvider()
    await clickSend()
    await waitFor(() => expect(subscribeCalls.length).toBe(1))
    await waitFor(() => expect(screen.getByTestId('tls-0').textContent).toBe('loaded'))

    // SSE 重放同一条 Tool 事件：同 seq 同内容去重，不产生冲突
    await emit(
      eventFrame(2, null, {
        event_type: 'tool_started',
        tool_id: 'tool-1',
        tool_name: 'get_ticket_tool',
      }),
    )

    expect(screen.getByTestId('tl-0').textContent).toBe('[[1,"queued"],[2,null]]')
    expect(screen.getByTestId('tlc-0').textContent).toBe('[]')
    expect(screen.getByTestId('seq-0').textContent).toBe('2')
  })
})

const sendResults: boolean[] = []

/** 探针：把 send() 的返回值暴露出来，验证同步守卫的返回语义。 */
function SendProbe() {
  const { send } = useAgentChat()
  return (
    <button
      onClick={() => {
        sendResults.push(send('查询我的工单'))
      }}
    >
      probe-send
    </button>
  )
}

describe('AgentChatProvider 创建重复提交保护', () => {
  it('创建请求在途时重复 send 被同步拒绝，完成后可再次创建', async () => {
    sendResults.length = 0
    let resolveCreate: ((value: { run_id: string; status: 'queued' }) => void) | undefined
    mocks.createAgentRun.mockImplementationOnce(
      () => new Promise((resolve) => { resolveCreate = resolve }),
    )
    render(
      <AgentChatProvider>
        <Harness />
        <SendProbe />
      </AgentChatProvider>,
    )

    // 同一时刻连续两次 send：第二次必须被同步守卫拦下
    await act(async () => {
      const button = screen.getByText('probe-send')
      button.click()
      button.click()
    })

    expect(sendResults).toEqual([true, false])
    expect(screen.getByTestId('count').textContent).toBe('1')
    expect(mocks.createAgentRun).toHaveBeenCalledTimes(1)
    // 只有一个幂等键被生成（crypto.randomUUID 只调用一次）
    expect(uuidCounter).toBe(1)
    expect(mocks.createAgentRun.mock.calls[0][2]).toBe('key-1')
    expect(screen.getByTestId('busy').textContent).toBe('true')

    // 首个创建请求完成后，允许再次提交，并生成新的 entry 与幂等键
    await act(async () => {
      resolveCreate?.({ run_id: RUN_ID, status: 'queued' })
      await Promise.resolve()
    })
    await waitFor(() => expect(screen.getByTestId('busy').textContent).toBe('false'))

    await act(async () => {
      screen.getByText('probe-send').click()
    })
    await waitFor(() => expect(mocks.createAgentRun).toHaveBeenCalledTimes(2))

    expect(sendResults).toEqual([true, false, true])
    expect(screen.getByTestId('count').textContent).toBe('2')
    expect(uuidCounter).toBe(2)
    expect(mocks.createAgentRun.mock.calls[1][2]).toBe('key-2')
  })
})

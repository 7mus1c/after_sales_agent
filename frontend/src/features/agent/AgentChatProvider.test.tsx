// @vitest-environment jsdom
import { act, cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useAgentChat } from './chat'
import type { RunEventPayload, SseError, SubscribeOptions, Subscription } from './sse/types'

const mocks = vi.hoisted(() => ({
  createAgentRun: vi.fn(),
  getAgentRun: vi.fn(),
  subscribeRunEvents: vi.fn(),
  onUnauthorized: vi.fn(),
}))

vi.mock('./api', () => ({
  createAgentRun: mocks.createAgentRun,
  getAgentRun: mocks.getAgentRun,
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

import { AgentChatProvider } from './AgentChatProvider'

const RUN_ID = 'run-1'

let closeMock: ReturnType<typeof vi.fn>
let captured: SubscribeOptions
let uuidCounter = 0
const renderLog: string[] = []

function eventFrame(
  seq: number,
  status: RunEventPayload['status'],
  overrides: Partial<RunEventPayload> = {},
): RunEventPayload {
  return {
    run_id: RUN_ID,
    seq,
    event_type: 'status_changed',
    status,
    attempt: 1,
    error: null,
    created_at: '2026-12-05T00:00:00Z',
    ...overrides,
  }
}

function Harness() {
  const { entries, busy, send, retry, cancel } = useAgentChat()
  renderLog.push(entries.map((entry) => entry.reply ?? '').join('|'))
  return (
    <div>
      <button onClick={() => send('查询我的工单')}>send</button>
      <button onClick={() => retry(0)}>retry</button>
      <button onClick={() => cancel(0)}>cancel</button>
      <span data-testid="busy">{String(busy)}</span>
      <span data-testid="count">{entries.length}</span>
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
        </div>
      ))}
    </div>
  )
}

function renderProvider() {
  return render(<AgentChatProvider><Harness /></AgentChatProvider>)
}

async function clickSend() {
  await act(async () => {
    screen.getByText('send').click()
  })
}

async function emit(event: RunEventPayload) {
  await act(async () => {
    await captured.onEvent(event)
  })
}

beforeEach(() => {
  uuidCounter = 0
  renderLog.length = 0
  vi.stubGlobal('crypto', {
    randomUUID: () => `key-${++uuidCounter}`,
  })
  closeMock = vi.fn()
  captured = undefined as unknown as SubscribeOptions
  mocks.createAgentRun.mockReset().mockResolvedValue({ run_id: RUN_ID, status: 'queued' })
  mocks.getAgentRun.mockReset().mockResolvedValue({
    run_id: RUN_ID,
    result: '最终回答',
    status: 'completed',
  })
  mocks.subscribeRunEvents.mockReset().mockImplementation((options: SubscribeOptions) => {
    captured = options
    return { close: closeMock } as Subscription
  })
  mocks.onUnauthorized.mockReset()
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

describe('AgentChatProvider 后台 Run 模式', () => {
  it('创建 Run 后初始化状态并建立订阅', async () => {
    renderProvider()
    await clickSend()

    await waitFor(() => expect(mocks.subscribeRunEvents).toHaveBeenCalledTimes(1))
    expect(captured.runId).toBe(RUN_ID)
    expect(captured.token).toBe('test-token')
    expect(screen.getByTestId('status-0').textContent).toBe('queued')
    expect(screen.getByTestId('connection-0').textContent).toBe('connecting')
    expect(screen.getByTestId('busy').textContent).toBe('false')
  })

  it('创建失败时标记 failed，不建立订阅', async () => {
    mocks.createAgentRun.mockRejectedValue(new Error('创建失败'))
    renderProvider()
    await clickSend()

    await waitFor(() => expect(screen.getByTestId('failed-0').textContent).toBe('true'))
    expect(mocks.subscribeRunEvents).not.toHaveBeenCalled()
    expect(screen.getByTestId('reply-0').textContent).toBe('创建失败')
  })

  it('每条消息使用独立幂等键，重试复用原键', async () => {
    renderProvider()
    await clickSend()
    await clickSend()

    expect(mocks.createAgentRun.mock.calls[0][2]).toBe('key-1')
    expect(mocks.createAgentRun.mock.calls[1][2]).toBe('key-2')

    await act(async () => { screen.getByText('retry').click() })
    await waitFor(() => expect(mocks.createAgentRun).toHaveBeenCalledTimes(3))
    expect(mocks.createAgentRun.mock.calls[2][2]).toBe('key-1')
  })

  it('重复 seq 不重复处理，seq 高水位按 run_id 维护', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(captured).toBeDefined())

    await emit(eventFrame(1, 'running'))
    await emit(eventFrame(1, 'running'))
    await emit(eventFrame(2, 'completed'))
    mocks.getAgentRun.mockResolvedValue({ result: '最终回答' })
    await emit(eventFrame(2, 'completed'))

    expect(screen.getByTestId('seq-0').textContent).toBe('2')
    expect(screen.getByTestId('result-0').textContent).toBe('最终回答')
    expect(mocks.getAgentRun).toHaveBeenCalledTimes(1)
  })

  it('completed 后获取详情并关闭订阅', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(captured).toBeDefined())

    await emit(eventFrame(1, 'completed'))

    expect(mocks.getAgentRun).toHaveBeenCalledTimes(1)
    expect(screen.getByTestId('result-0').textContent).toBe('最终回答')
    expect(screen.getByTestId('status-0').textContent).toBe('completed')
    expect(screen.getByTestId('failed-0').textContent).toBe('false')
    expect(closeMock).toHaveBeenCalled()
  })

  it('completed 详情读取失败不改变业务状态', async () => {
    mocks.getAgentRun.mockRejectedValue(new Error('详情失败'))
    renderProvider()
    await clickSend()
    await waitFor(() => expect(captured).toBeDefined())

    await emit(eventFrame(1, 'completed'))

    expect(screen.getByTestId('status-0').textContent).toBe('completed')
    expect(screen.getByTestId('failed-0').textContent).toBe('false')
    expect(screen.getByTestId('detailError-0').textContent).toBe('详情失败')
    expect(screen.getByTestId('error-0').textContent).toBe('')
    // 处理未成功，不能提前推进本地高水位。
    expect(screen.getByTestId('seq-0').textContent).toBe('0')
  })

  it('failed 事件写入业务错误并关闭订阅', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(captured).toBeDefined())

    await emit(eventFrame(1, 'failed', { error: '模型不可用' }))

    expect(screen.getByTestId('status-0').textContent).toBe('failed')
    expect(screen.getByTestId('error-0').textContent).toBe('模型不可用')
    expect(screen.getByTestId('failed-0').textContent).toBe('true')
    expect(closeMock).toHaveBeenCalled()
  })

  it('cancelled 事件不标记 failed', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(captured).toBeDefined())

    await emit(eventFrame(1, 'cancelled'))

    expect(screen.getByTestId('status-0').textContent).toBe('cancelled')
    expect(screen.getByTestId('failed-0').textContent).toBe('false')
    expect(closeMock).toHaveBeenCalled()
  })

  it('onRetry 只更新连接状态，不改业务状态', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(captured).toBeDefined())

    await emit(eventFrame(1, 'running'))
    await act(async () => { captured.onRetry?.(1, 500) })

    expect(screen.getByTestId('connection-0').textContent).toBe('connecting')
    expect(screen.getByTestId('status-0').textContent).toBe('running')
    expect(screen.getByTestId('failed-0').textContent).toBe('false')
  })

  it('重试上限只清理订阅，不改 runStatus', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(captured).toBeDefined())

    await emit(eventFrame(1, 'running'))
    await act(async () => {
      captured.onError?.({ code: 'limit', retryable: false } as SseError)
    })

    expect(screen.getByTestId('connection-0').textContent).toBe('error')
    expect(screen.getByTestId('status-0').textContent).toBe('running')
    expect(screen.getByTestId('failed-0').textContent).toBe('false')
    expect(closeMock).toHaveBeenCalled()
  })

  it('不可重试错误触发清理，401 复用 Session 过期回调', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(captured).toBeDefined())

    await act(async () => {
      captured.onError?.({ code: 'http', retryable: false } as SseError)
      captured.onUnauthorized?.()
    })

    expect(closeMock).toHaveBeenCalled()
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
    expect(closeMock).not.toHaveBeenCalled()
  })

  it('并行 Run 的事件不会串数据', async () => {
    renderProvider()
    await clickSend()

    mocks.createAgentRun.mockResolvedValueOnce({ run_id: 'run-2', status: 'queued' })
    await clickSend()
    await waitFor(() => expect(mocks.subscribeRunEvents).toHaveBeenCalledTimes(2))

    const first = mocks.subscribeRunEvents.mock.calls[0][0] as SubscribeOptions
    const second = mocks.subscribeRunEvents.mock.calls[1][0] as SubscribeOptions
    await act(async () => { await first.onEvent(eventFrame(1, 'running', { run_id: 'run-1' })) })
    await act(async () => {
      await second.onEvent(eventFrame(1, 'failed', { run_id: 'run-2', error: '第二条失败' }))
    })

    expect(screen.getByTestId('status-0').textContent).toBe('running')
    expect(screen.getByTestId('status-1').textContent).toBe('failed')
    expect(screen.getByTestId('error-1').textContent).toBe('第二条失败')
  })

  it('queued 与 running 事件只更新业务状态和 connection', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(captured).toBeDefined())

    await emit(eventFrame(1, 'running', { attempt: 2 }))

    expect(screen.getByTestId('status-0').textContent).toBe('running')
    expect(screen.getByTestId('connection-0').textContent).toBe('live')
    expect(screen.getByTestId('seq-0').textContent).toBe('1')
  })

  it('onRetry 后的业务事件会把 connection 恢复为 live', async () => {
    renderProvider()
    await clickSend()
    await waitFor(() => expect(captured).toBeDefined())

    await act(async () => { captured.onRetry?.(1, 500) })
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

    expect(mocks.subscribeRunEvents).not.toHaveBeenCalled()
    expect(closeMock).not.toHaveBeenCalled()
  })

  it('Detail 返回时 Provider 已卸载，不更新状态', async () => {
    let resolveDetail: ((value: { result: string }) => void) | undefined
    mocks.getAgentRun.mockImplementation(
      () => new Promise((resolve) => { resolveDetail = resolve }),
    )
    const view = renderProvider()
    await clickSend()
    await waitFor(() => expect(captured).toBeDefined())

    const pending = captured.onEvent(eventFrame(1, 'completed'))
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
    mocks.createAgentRun.mockRejectedValueOnce(new Error('创建失败'))
    renderProvider()
    await clickSend()
    await waitFor(() => expect(screen.getByTestId('failed-0').textContent).toBe('true'))

    await clickSend()
    await waitFor(() => expect(mocks.subscribeRunEvents).toHaveBeenCalledTimes(1))

    const second = mocks.subscribeRunEvents.mock.calls[0][0] as SubscribeOptions
    await act(async () => { await second.onEvent(eventFrame(1, 'running')) })

    expect(screen.getByTestId('failed-0').textContent).toBe('true')
    expect(screen.getByTestId('status-1').textContent).toBe('running')
    expect(screen.getByTestId('failed-1').textContent).toBe('false')
  })

  it('用户主动取消不会误判为创建失败', async () => {
    mocks.createAgentRun.mockImplementation(
      (_api, _message, _key, signal: AbortSignal) =>
        new Promise((_resolve, reject) => {
          signal.addEventListener('abort', () => {
            reject(new DOMException('Aborted', 'AbortError'))
          })
        }),
    )
    renderProvider()
    await clickSend()
    await waitFor(() => expect(mocks.createAgentRun).toHaveBeenCalledTimes(1))

    await act(async () => { screen.getByText('cancel').click() })
    await waitFor(() => expect(screen.getByTestId('connection-0').textContent).toBe('closed'))

    expect(screen.getByTestId('failed-0').textContent).toBe('false')
    expect(mocks.subscribeRunEvents).not.toHaveBeenCalled()
  })
})

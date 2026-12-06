// @vitest-environment jsdom
/**
 * 10.8 Run 链路前端集成：真实 SSE Client（runEventStream + SseParser）+ 真实 Provider 状态，
 * 只替换 HTTP 边界（api 模块的创建/历史接口）和 fetch（SSE 响应体）。
 *
 * 这里验证的是「已持久化事件 → 前端状态 → Timeline」这一段，不是浏览器端真实后端联调；
 * 后端到 SSE 的链路由 backend/tests/test_run_e2e_flow.py 用真实 HTTP 路由验证。
 */
import { act, cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useAgentChat } from './chat'
import { AgentChatProvider } from './AgentChatProvider'
import { RunEventTimeline } from './RunEventTimeline'

const mocks = vi.hoisted(() => ({
  createAgentRun: vi.fn(),
  getAgentRun: vi.fn(),
  retryAgentRun: vi.fn(),
  cancelAgentRun: vi.fn(),
  listRunEvents: vi.fn(),
}))

vi.mock('./api', () => ({
  createAgentRun: mocks.createAgentRun,
  getAgentRun: mocks.getAgentRun,
  retryAgentRun: mocks.retryAgentRun,
  cancelAgentRun: mocks.cancelAgentRun,
  listRunEvents: mocks.listRunEvents,
  sendAgentMessage: vi.fn(),
}))

vi.mock('../auth/session', () => ({
  useSession: () => ({ api: {}, token: 'test-token', onUnauthorized: vi.fn() }),
}))

const RUN_ID = 'run-1'
const encoder = new TextEncoder()

interface FetchCall {
  url: string
  headers: Headers
}

const fetchCalls: FetchCall[] = []

function sseResponse(frames: string[]): Response {
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(encoder.encode(frames.join('')))
      controller.close()
    },
  })
  return new Response(body, {
    status: 200,
    headers: { 'content-type': 'text/event-stream' },
  })
}

function frame(seq: number, payload: Record<string, unknown> = {}): string {
  return `id: ${seq}\nevent: run_event\ndata: ${JSON.stringify({
    run_id: RUN_ID,
    seq,
    event_type: 'status_changed',
    status: null,
    attempt: 1,
    error: null,
    step_id: null,
    step_name: null,
    tool_id: null,
    tool_name: null,
    success: null,
    error_type: null,
    created_at: '2026-12-05T00:00:00Z',
    ...payload,
  })}\n\n`
}

function stubFetch(responses: Response[]) {
  const queue = [...responses]
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      fetchCalls.push({ url: String(input), headers: new Headers(init?.headers) })
      const next = queue.shift()
      if (!next) throw new Error('fetch 调用次数超出预期')
      return next
    }),
  )
}

function FlowProbe() {
  const { entries, send } = useAgentChat()
  const entry = entries[0]
  return (
    <div>
      <button onClick={() => send('查询我的工单')}>send</button>
      <span data-testid="count">{entries.length}</span>
      <span data-testid="status">{entry?.runStatus ?? ''}</span>
      <span data-testid="connection">{entry?.connection ?? ''}</span>
      <span data-testid="seqs">
        {entry ? entry.timeline.map((event) => event.seq).join(',') : ''}
      </span>
      {entry && (
        <RunEventTimeline
          timeline={entry.timeline}
          state={entry.timelineState}
          conflicts={entry.timelineConflicts}
          rejectedRunIds={entry.timelineRejectedRunIds}
          hasRunId={Boolean(entry.runId)}
          onReload={() => undefined}
        />
      )}
    </div>
  )
}

async function clickSend() {
  await act(async () => {
    screen.getByText('send').click()
  })
}

async function expandTimeline() {
  await act(async () => {
    screen.getByRole('button', { name: /事件时间线/ }).click()
  })
}

beforeEach(() => {
  fetchCalls.length = 0
  mocks.createAgentRun.mockReset().mockResolvedValue({ run_id: RUN_ID, status: 'queued' })
  mocks.listRunEvents.mockReset().mockResolvedValue([])
  mocks.getAgentRun.mockReset().mockResolvedValue({
    run_id: RUN_ID,
    status: 'completed',
    message: '查询我的工单',
    attempt: 1,
    created_at: '2026-12-05T00:00:00Z',
    started_at: null,
    finished_at: null,
    ticket_id: null,
    result: '已完成',
    error: null,
  })
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

describe('Run 链路前端集成：事件 → Provider → Timeline', () => {
  it('断线后按已应用 seq 恢复：补齐缺失事件且不重复应用', async () => {
    stubFetch([
      // 第一次连接：先推两条 Tool 事件，然后连接中断（无终态）
      sseResponse([
        frame(3, {
          event_type: 'tool_started',
          tool_id: 'tool-1',
          tool_name: 'get_ticket_tool',
        }),
        frame(4, {
          event_type: 'tool_completed',
          tool_id: 'tool-1',
          tool_name: 'get_ticket_tool',
          success: false,
        }),
      ]),
      // 第二次连接：服务端从游标 4 之后补发；这里额外重放一条 4 验证去重
      sseResponse([
        frame(4, {
          event_type: 'tool_completed',
          tool_id: 'tool-1',
          tool_name: 'get_ticket_tool',
          success: false,
        }),
        frame(5, {
          event_type: 'step_completed',
          step_id: 'step-1',
          step_name: 'tools',
        }),
        frame(6, { status: 'completed' }),
      ]),
    ])

    render(<AgentChatProvider><FlowProbe /></AgentChatProvider>)
    await clickSend()

    await waitFor(
      () => expect(screen.getByTestId('status').textContent).toBe('completed'),
      { timeout: 5000 },
    )

    // 两个 Run 业务状态：终态与连接状态正确（终态后订阅永久关闭）
    expect(screen.getByTestId('count').textContent).toBe('1')
    expect(screen.getByTestId('connection').textContent).toBe('closed')

    // 重连只发生一次，且恢复游标来自「已成功应用」的最后一个 seq（4）
    expect(fetchCalls).toHaveLength(2)
    expect(fetchCalls[0].url).toContain('after_seq=0')
    expect(fetchCalls[1].headers.get('Last-Event-ID')).toBe('4')
    // 第二次连接仍带认证头
    expect(fetchCalls[1].headers.get('Authorization')).toBe('Bearer test-token')

    // 断线期间的事件被补齐，重放的 seq=4 被去重：3,4,5,6 各出现一次
    expect(screen.getByTestId('seqs').textContent).toBe('3,4,5,6')

    await expandTimeline()
    const items = screen.getAllByRole('listitem')
    expect(items).toHaveLength(4)
    expect(items.map((item) => item.getAttribute('data-event-type'))).toEqual([
      'tool_started',
      'tool_completed',
      'step_completed',
      'status_changed',
    ])
    // Tool 事件展示：名称 + 「执行完成但业务失败」；Step 事件展示节点名
    expect(items[0].textContent).toContain('get_ticket_tool')
    expect(items[0].textContent).toContain('执行中')
    expect(items[1].textContent).toContain('业务失败')
    expect(items[2].textContent).toContain('节点完成')
    expect(items[2].textContent).toContain('tools')
    // 终态事件正确展示
    expect(items[3].textContent).toContain('已完成')
  })

  it('其他 run_id 的事件不会进入当前 Run 的 Timeline', async () => {
    stubFetch([
      sseResponse([
        frame(3, {
          event_type: 'tool_started',
          run_id: 'run-2',
          tool_id: 'tool-x',
          tool_name: 'get_ticket_tool',
        }),
      ]),
    ])

    render(<AgentChatProvider><FlowProbe /></AgentChatProvider>)
    await clickSend()

    // 协议层直接拒绝：不会把别的 Run 的事件写进当前 entry
    await waitFor(
      () => expect(screen.getByTestId('connection').textContent).toBe('error'),
      { timeout: 5000 },
    )
    expect(screen.getByTestId('count').textContent).toBe('1')
    expect(screen.getByTestId('seqs').textContent).toBe('')
    expect(fetchCalls).toHaveLength(1)
  })
})

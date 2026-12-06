// @vitest-environment jsdom
/**
 * 第十一章联动：审批事件进入 Run 时间线，审批事件不修改 Run 状态，
 * 历史事件与 SSE 重复到达时只保留一份。
 */
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { AgentChatProvider } from './AgentChatProvider'
import { RunEventTimeline } from './RunEventTimeline'
import { useAgentChat } from './chat'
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

const session = vi.hoisted(() => ({
  api: {},
  token: 'test-token',
  onUnauthorized: mocks.onUnauthorized,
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
  useSession: () => session,
}))

const RUN_ID = 'run-1'
const APPROVAL_ID = '33333333-3333-3333-3333-333333333333'

interface SubscribeCall {
  options: SubscribeOptions
  close: ReturnType<typeof vi.fn>
}

const subscribeCalls: SubscribeCall[] = []

function event(seq: number, overrides: Partial<RunEventPayload> = {}): RunEventPayload {
  return {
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
    approval_id: null,
    created_at: `2026-12-06T09:00:0${seq}.000Z`,
    ...overrides,
  }
}

function approvalEvent(
  seq: number,
  eventType: 'approval_requested' | 'approval_resolved',
): RunEventPayload {
  return event(seq, { event_type: eventType, approval_id: APPROVAL_ID })
}

function Harness() {
  const { entries, send } = useAgentChat()
  const entry = entries[0]
  return (
    <div>
      <button onClick={() => send('创建工单')}>send</button>
      <span data-testid="status">{entry?.runStatus ?? ''}</span>
      <span data-testid="seqs">{entry ? entry.timeline.map((item) => item.seq).join(',') : ''}</span>
      <span data-testid="approvals">
        {entry ? entry.timeline.map((item) => item.approvalId ?? '-').join(',') : ''}
      </span>
      {entry && (
        <RunEventTimeline
          timeline={entry.timeline}
          state={entry.timelineState}
          conflicts={entry.timelineConflicts}
          rejectedRunIds={entry.timelineRejectedRunIds}
          hasRunId={Boolean(entry.runId)}
          onReload={() => undefined}
          testId="timeline"
        />
      )}
    </div>
  )
}

async function startRun() {
  render(
    <AgentChatProvider>
      <Harness />
    </AgentChatProvider>,
  )
  await act(async () => {
    screen.getByText('send').click()
  })
  await waitFor(() => expect(subscribeCalls.length).toBe(1))
}

async function emit(payload: RunEventPayload) {
  await act(async () => {
    await subscribeCalls[subscribeCalls.length - 1].options.onEvent(payload)
  })
}

beforeEach(() => {
  subscribeCalls.length = 0
  mocks.createAgentRun.mockReset().mockResolvedValue({ run_id: RUN_ID, status: 'queued' })
  mocks.getAgentRun.mockReset().mockResolvedValue({
    run_id: RUN_ID,
    status: 'completed',
    message: '创建工单',
    attempt: 1,
    created_at: '2026-12-06T09:00:00Z',
    started_at: null,
    finished_at: null,
    ticket_id: null,
    result: '已创建',
    error: null,
  })
  mocks.listRunEvents.mockReset().mockResolvedValue([])
  mocks.subscribeRunEvents.mockReset().mockImplementation((options: SubscribeOptions) => {
    subscribeCalls.push({ options, close: vi.fn() })
    return { close: subscribeCalls[subscribeCalls.length - 1].close }
  })
})

afterEach(() => cleanup())

describe('审批事件与 Run 状态联动', () => {
  it('收到 approval_requested 后：Run 保持等待审批，并可从时间线定位审批单', async () => {
    await startRun()
    await emit(event(1, { event_type: 'status_changed', status: 'waiting_approval' }))
    await emit(approvalEvent(2, 'approval_requested'))

    expect(screen.getByTestId('status').textContent).toBe('waiting_approval')
    expect(screen.getByTestId('seqs').textContent).toBe('1,2')
    expect(screen.getByTestId('approvals').textContent).toBe('-,33333333-3333-3333-3333-333333333333')

    fireEvent.click(screen.getByTestId('timeline-toggle'))
    const link = screen.getByText('查看审批').closest('a')
    expect(link?.getAttribute('href')).toBe(`/approvals?approval_id=${APPROVAL_ID}`)
  })

  it('approval_resolved 不修改 Run 状态，直到收到 Run 状态事件', async () => {
    await startRun()
    await emit(event(1, { event_type: 'status_changed', status: 'waiting_approval' }))
    await emit(approvalEvent(2, 'approval_requested'))
    await emit(approvalEvent(3, 'approval_resolved'))

    // 审批已完成不等于 Run 已完成：Run 仍停在等待审批。
    expect(screen.getByTestId('status').textContent).toBe('waiting_approval')
    expect(screen.getByTestId('seqs').textContent).toBe('1,2,3')

    await emit(event(4, { event_type: 'status_changed', status: 'completed' }))
    expect(screen.getByTestId('status').textContent).toBe('completed')
    expect(screen.getByTestId('seqs').textContent).toBe('1,2,3,4')
  })

  it('历史事件已包含审批事件时，SSE 重复事件只保留一份', async () => {
    mocks.listRunEvents.mockResolvedValue([
      {
        seq: 1,
        event_type: 'status_changed',
        status: 'waiting_approval',
        attempt: 1,
        error: null,
        step_id: null,
        step_name: null,
        tool_id: null,
        tool_name: null,
        success: null,
        error_type: null,
        approval_id: null,
        created_at: '2026-12-06T09:00:01.000Z',
      },
      {
        seq: 2,
        event_type: 'approval_requested',
        status: null,
        attempt: 1,
        error: null,
        step_id: null,
        step_name: null,
        tool_id: null,
        tool_name: null,
        success: null,
        error_type: null,
        approval_id: APPROVAL_ID,
        created_at: '2026-12-06T09:00:02.000Z',
      },
    ])

    await startRun()
    // 页面刷新后：历史事件已恢复审批事件与 approval_id。
    await waitFor(() => expect(screen.getByTestId('seqs').textContent).toBe('1,2'))
    expect(screen.getByTestId('approvals').textContent).toBe(`-,${APPROVAL_ID}`)

    // SSE 重放同一条审批事件：按 (runId, seq) 去重，不产生重复。
    await emit(approvalEvent(2, 'approval_requested'))
    expect(screen.getByTestId('seqs').textContent).toBe('1,2')
    expect(screen.getByTestId('approvals').textContent).toBe(`-,${APPROVAL_ID}`)
  })
})

// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '../../../shared/http'
import type {
  AttemptSummary,
  CheckpointDetail,
  CitationTrace,
  DurationWindow,
  KnowledgeTrace,
  ModelCallList,
  RunEventPage,
  RunApprovalDetail,
  TokenUsage,
  ToolCallDetail,
  ToolCallPage,
  TraceOverview,
} from './api'
import { TraceConsolePage } from './TraceConsolePage'

const mocks = vi.hoisted(() => ({
  getRunTrace: vi.fn(),
  listAttemptEvents: vi.fn(),
  listAttemptTools: vi.fn(),
  getAttemptKnowledge: vi.fn(),
  listAttemptApprovals: vi.fn(),
  listAttemptModelCalls: vi.fn(),
  listAttemptCheckpoints: vi.fn(),
  getAttemptCheckpoint: vi.fn(),
}))

const session = vi.hoisted(() => ({
  api: {},
  token: 'test-token',
  onUnauthorized: vi.fn(),
}))

vi.mock('./api', () => mocks)
vi.mock('../../auth/session', () => ({ useSession: () => session }))

function window_(
  durationMs: number | null,
  complete = true,
): DurationWindow {
  return {
    started_at: '2026-12-08T09:00:00Z',
    finished_at: complete ? '2026-12-08T09:00:01Z' : null,
    duration_ms: durationMs,
    complete,
  }
}

function tokens(overrides: Partial<TokenUsage> = {}): TokenUsage {
  return {
    available: true,
    input_tokens: 10,
    output_tokens: 4,
    total_tokens: 14,
    calls: 1,
    calls_without_usage: 0,
    ...overrides,
  }
}

function attemptOf(attempt: number, overrides: Partial<AttemptSummary> = {}): AttemptSummary {
  return {
    attempt,
    status: 'completed',
    started_at: '2026-12-08T09:00:00Z',
    finished_at: '2026-12-08T09:00:02Z',
    error: null,
    event_count: 4,
    has_approval_wait: false,
    recovered: false,
    retried: false,
    superseded_by: null,
    duration: window_(2000),
    tokens: tokens(),
    step_count: 2,
    step_duration: { total_ms: 30, item_count: 2, incomplete_count: 0, complete: true },
    model_call_count: 1,
    model_duration: { total_ms: 12, item_count: 1, incomplete_count: 0, complete: true },
    tool_call_count: 1,
    tool_duration: { total_ms: 5, item_count: 1, incomplete_count: 0, complete: true },
    knowledge_search_count: 1,
    knowledge_duration: { total_ms: 7, item_count: 1, incomplete_count: 0, complete: true },
    approval_count: 0,
    ...overrides,
  }
}

function overviewOf(overrides: Partial<TraceOverview> = {}): TraceOverview {
  return {
    run: {
      run_id: 'run-1',
      status: 'completed',
      message: '查询我的工单',
      attempt: 2,
      created_at: '2026-12-08T08:59:00Z',
      started_at: '2026-12-08T09:00:00Z',
      finished_at: '2026-12-08T09:00:05Z',
      ticket_id: null,
      error: null,
      result_available: true,
      citations_count: 0,
      thread_id: 'base-thread-a2',
    },
    attempts: [attemptOf(1, { status: 'failed', error: 'provider down' }), attemptOf(2)],
    totals: {
      run_duration: window_(5000),
      tokens: tokens(),
      steps: 3,
      step_duration: { total_ms: 30, item_count: 3, incomplete_count: 0, complete: true },
      model_calls: 1,
      model_duration: { total_ms: 12, item_count: 1, incomplete_count: 0, complete: true },
      tool_calls: 1,
      tool_duration: { total_ms: 5, item_count: 1, incomplete_count: 0, complete: true },
      knowledge_searches: 1,
      knowledge_duration: { total_ms: 7, item_count: 1, incomplete_count: 0, complete: true },
      approvals: 0,
      citations: 0,
    },
    ...overrides,
  }
}

function toolOf(overrides: Partial<ToolCallDetail> = {}): ToolCallDetail {
  return {
    tool_id: 'tool-1',
    tool_call_id: 'tc-1',
    tool_name: 'create_ticket_tool',
    status: 'succeeded',
    business_success: true,
    started_at: '2026-12-08T09:00:00Z',
    finished_at: '2026-12-08T09:00:01Z',
    duration: window_(5),
    snapshot_available: true,
    input_summary: { title: '打印机故障' },
    output_summary: { success: true },
    redacted_fields: 0,
    hidden_fields: 0,
    truncated: false,
    error_type: null,
    error: null,
    seq_started: 3,
    seq_finished: 4,
    ...overrides,
  }
}

function toolPage(items: ToolCallDetail[]): ToolCallPage {
  return { items, total: items.length, page: 1, page_size: 50 }
}

function eventPage(): RunEventPage {
  return {
    items: [
      {
        seq: 1,
        event_type: 'status_changed',
        status: 'running',
        attempt: 2,
        error: null,
        step_id: null,
        step_name: null,
        tool_id: null,
        tool_name: null,
        success: null,
        error_type: null,
        approval_id: null,
        knowledge_search_id: null,
        hit_count: null,
        created_at: '2026-12-08T09:00:00Z',
      },
      {
        seq: 2,
        event_type: 'tool_started',
        status: null,
        attempt: 2,
        error: null,
        step_id: null,
        step_name: null,
        tool_id: 'tool-1',
        tool_name: 'create_ticket_tool',
        success: null,
        error_type: null,
        approval_id: null,
        knowledge_search_id: null,
        hit_count: null,
        created_at: '2026-12-08T09:00:00Z',
      },
      {
        seq: 3,
        event_type: 'knowledge_search_completed',
        status: null,
        attempt: 2,
        error: null,
        step_id: null,
        step_name: null,
        tool_id: null,
        tool_name: null,
        success: null,
        error_type: null,
        approval_id: null,
        knowledge_search_id: 'search-1',
        hit_count: 1,
        created_at: '2026-12-08T09:00:01Z',
      },
    ],
    total: 3,
    page: 1,
    page_size: 100,
  }
}

function citationOf(overrides: Partial<CitationTrace> = {}): CitationTrace {
  return {
    citation_id: 'cit-1',
    accessible: true,
    attempt: 2,
    document_id: 'doc-1',
    document_version_id: 'ver-1',
    chunk_id: 'chunk-1',
    document_title: '退款政策',
    page_number: 1,
    section_title: '退款政策',
    excerpt: '签收后 7 天内支持退货。',
    ...overrides,
  }
}

function knowledgeOf(overrides: Partial<KnowledgeTrace> = {}): KnowledgeTrace {
  return {
    searches: [
      {
        knowledge_search_id: 'search-1',
        status: 'completed',
        started_at: '2026-12-08T09:00:00Z',
        finished_at: '2026-12-08T09:00:01Z',
        duration: window_(7),
        hit_count: 1,
        error: null,
      },
    ],
    citations: [citationOf()],
    ...overrides,
  }
}

function approvalOf(overrides: Partial<RunApprovalDetail> = {}): RunApprovalDetail {
  return {
    approval_id: 'approval-1',
    attempt: 2,
    tool_name: 'create_ticket_tool',
    tool_call_id: 'tc-1',
    approval_type: 'tool_call',
    title: '创建工单',
    description: '需要人工确认',
    status: 'approved',
    decision: 'approved',
    requested_by: 'user-1',
    decided_by: 'agent-1',
    rejection_reason: null,
    created_at: '2026-12-08T09:00:00Z',
    expires_at: '2026-12-08T10:00:00Z',
    decided_at: '2026-12-08T09:10:00Z',
    payload_summary: { tool_name: 'create_ticket_tool' },
    redacted_fields: 0,
    hidden_fields: 0,
    truncated: false,
    ...overrides,
  }
}

function modelCalls(): ModelCallList {
  return {
    items: [
      {
        call_id: 'call-1',
        model_name: 'ChatDeepSeek',
        node_name: 'agent',
        status: 'succeeded',
        started_at: '2026-12-08T09:00:00Z',
        finished_at: '2026-12-08T09:00:01Z',
        duration: window_(12),
        tokens: tokens(),
        error_type: null,
      },
    ],
    tokens: tokens(),
    duration: { total_ms: 12, item_count: 1, incomplete_count: 0, complete: true },
  }
}

function checkpointPage() {
  return {
    items: [
      {
        checkpoint_id: 'cp-2',
        parent_checkpoint_id: 'cp-1',
        checkpoint_ns: '',
        thread_id: 'base-thread-a2',
        created_at: '2026-12-08T09:00:01Z',
        step: 1,
        source: 'loop',
      },
    ],
    total: 1,
    page: 1,
    page_size: 20,
  }
}

function checkpointDetail(): CheckpointDetail {
  return {
    ...checkpointPage().items[0],
    updated_channels: ['messages'],
    channel_names: ['messages', 'task_status'],
    has_messages: true,
    message_count: null,
    state: { task_status: 'completed', intent: 'query_ticket' },
  }
}

function renderPage() {
  return render(
    <MemoryRouter initialEntries={['/agent/runs/run-1']}>
      <Routes>
        <Route path="/agent/runs/:runId" element={<TraceConsolePage />} />
      </Routes>
    </MemoryRouter>,
  )
}

async function click(testId: string) {
  await act(async () => {
    fireEvent.click(screen.getByTestId(testId))
  })
}

beforeEach(() => {
  mocks.getRunTrace.mockReset().mockResolvedValue(overviewOf())
  mocks.listAttemptEvents.mockReset().mockResolvedValue(eventPage())
  mocks.listAttemptTools.mockReset().mockResolvedValue(toolPage([toolOf()]))
  mocks.getAttemptKnowledge.mockReset().mockResolvedValue(knowledgeOf())
  mocks.listAttemptApprovals.mockReset().mockResolvedValue([])
  mocks.listAttemptModelCalls.mockReset().mockResolvedValue(modelCalls())
  mocks.listAttemptCheckpoints.mockReset().mockResolvedValue(checkpointPage())
  mocks.getAttemptCheckpoint.mockReset().mockResolvedValue(checkpointDetail())
})

afterEach(() => cleanup())

describe('TraceConsolePage 总览', () => {
  it('展示 Run 基本信息、Token 与耗时，并默认选中最新 Attempt', async () => {
    renderPage()

    expect((await screen.findByTestId('trace-run-status')).textContent).toContain('已完成')
    expect(screen.getByTestId('trace-run-message').textContent).toContain('查询我的工单')
    expect(screen.getByTestId('trace-tokens').textContent).toContain('10 / 4 / 14')
    expect(screen.getByTestId('trace-run-duration').textContent).toContain('5000 ms')
    expect(screen.getByTestId('trace-model-calls').textContent).toContain('1 次')
    expect(screen.getByTestId('trace-knowledge-count').textContent).toContain('1 次')

    await waitFor(() => {
      expect(screen.getByTestId('trace-attempt-detail').getAttribute('data-attempt')).toBe('2')
    })
    expect(screen.getByTestId('trace-attempt-2').getAttribute('aria-pressed')).toBe('true')
    expect(mocks.listAttemptTools).toHaveBeenCalledWith(
      expect.anything(), 'run-1', 2, 1, 50, expect.anything(),
    )
  })

  it('切换 Attempt 后重新加载数据，不混入上一次尝试的内容', async () => {
    mocks.listAttemptTools.mockImplementation(
      async (_api: unknown, _runId: string, attempt: number) => (
        attempt === 1
          ? toolPage([toolOf({ tool_id: 'tool-old', tool_name: '旧尝试工具' })])
          : toolPage([toolOf({ tool_id: 'tool-new', tool_name: '新尝试工具' })])
      ),
    )
    renderPage()

    await screen.findByTestId('trace-attempt-detail')
    await click('trace-tool-toggle-0')
    expect(screen.getByTestId('trace-tool-0').textContent).toContain('新尝试工具')

    await click('trace-attempt-1')
    await waitFor(() => {
      expect(screen.getByTestId('trace-attempt-detail').getAttribute('data-attempt')).toBe('1')
    })
    expect(screen.queryByText('新尝试工具')).toBeNull()

    await click('trace-tool-toggle-0')
    expect(screen.getByTestId('trace-tool-0').textContent).toContain('旧尝试工具')

    await click('trace-attempt-2')
    await waitFor(() => {
      expect(screen.getByTestId('trace-attempt-detail').getAttribute('data-attempt')).toBe('2')
    })
    expect(screen.queryByText('旧尝试工具')).toBeNull()
    expect(screen.getByTestId('trace-tool-toggle-0').textContent).toContain('新尝试工具')
  })

  it('Token 不可用与耗时 incomplete 有明确展示，不显示为 0', async () => {
    mocks.getRunTrace.mockResolvedValue(overviewOf({
      run: { ...overviewOf().run, status: 'running', finished_at: null },
      totals: {
        ...overviewOf().totals,
        run_duration: window_(null, false),
        tokens: tokens({
          available: false,
          input_tokens: null,
          output_tokens: null,
          total_tokens: null,
          calls_without_usage: 1,
        }),
        model_duration: { total_ms: 12, item_count: 2, incomplete_count: 1, complete: false },
      },
    }))
    renderPage()

    expect((await screen.findByTestId('trace-tokens')).textContent).toContain('unavailable')
    expect(screen.getByTestId('trace-run-duration').textContent).toContain('incomplete')
    expect(screen.getByTestId('trace-total-model-duration').textContent).toContain('incomplete')
    expect(screen.getByTestId('trace-tokens').textContent).not.toContain('0 / 0 / 0')
  })
})

describe('TraceConsolePage 详情', () => {
  it('Tool 详情：有快照展示脱敏摘要，只读工具明确提示不可用', async () => {
    mocks.listAttemptTools.mockResolvedValue(toolPage([
      toolOf({ hidden_fields: 2 }),
      toolOf({
        tool_id: 'tool-2',
        tool_call_id: null,
        tool_name: 'get_ticket_tool',
        status: 'business_failed',
        business_success: false,
        snapshot_available: false,
        input_summary: null,
        output_summary: null,
        duration: window_(null, false),
        seq_started: 5,
        seq_finished: null,
      }),
    ]))
    renderPage()

    await screen.findByTestId('trace-attempt-detail')
    await click('trace-tool-toggle-0')
    expect(screen.getByTestId('trace-tool-input-0').textContent).toContain('打印机故障')
    expect(screen.getByTestId('trace-tool-status-0').textContent).toContain('执行成功')
    expect(screen.getByTestId('trace-tool-hidden-0').textContent).toContain('2 个字段不在展示白名单内')

    await click('trace-tool-toggle-1')
    expect(screen.getByTestId('trace-tool-unavailable-1').textContent).toContain('不展示伪造的输入输出')
    expect(screen.getByTestId('trace-tool-status-1').textContent).toContain('执行完成，业务失败')
    expect(screen.getByTestId('trace-tool-duration-1').textContent).toContain('incomplete')
  })

  it('从时间线点击工具事件可以直接打开对应详情', async () => {
    renderPage()
    await screen.findByTestId('trace-attempt-detail')
    await click('trace-timeline-toggle')
    await click('timeline-tool-detail-2')

    expect(screen.getByTestId('trace-tool-input-0').textContent).toContain('打印机故障')
  })

  it('RAG 检索展示命中数与耗时，引用按当前授权标记不可访问', async () => {
    mocks.getAttemptKnowledge.mockResolvedValue(knowledgeOf({
      citations: [citationOf(), citationOf({
        citation_id: 'cit-2',
        accessible: false,
        document_id: null,
        document_version_id: null,
        chunk_id: null,
        document_title: null,
        page_number: null,
        section_title: null,
        excerpt: null,
      })],
    }))
    renderPage()

    await screen.findByTestId('trace-attempt-detail')
    expect(screen.getByTestId('trace-knowledge-hits-0').textContent).toContain('命中 1 条')
    expect(screen.getByTestId('trace-knowledge-duration-0').textContent).toContain('7 ms')
    expect(screen.getByTestId('trace-citation-0').textContent).toContain('退款政策')
    expect(screen.getByTestId('trace-citation-denied-1').textContent).toContain('已无权访问')
  })

  it('审批详情展示决策结果，但 Run 状态仍以 AgentRun 为准', async () => {
    mocks.getRunTrace.mockResolvedValue(overviewOf({
      run: { ...overviewOf().run, status: 'waiting_approval', finished_at: null },
    }))
    mocks.listAttemptApprovals.mockResolvedValue([approvalOf({ hidden_fields: 1 })])
    renderPage()

    expect((await screen.findByTestId('trace-run-status')).textContent).toContain('等待审批')
    await screen.findByTestId('trace-attempt-detail')
    expect(screen.getByTestId('trace-approval-status-0').textContent).toContain('已批准')
    expect(screen.getByTestId('trace-approval-0').textContent).toContain('agent-1')
    expect(screen.getByTestId('trace-approval-hidden-0').textContent).toContain('1 个字段不在展示白名单内')
    expect(screen.getByTestId('trace-run-status').textContent).not.toContain('已完成')
  })

  it('Checkpoint 无权限时展示明确提示', async () => {
    mocks.listAttemptCheckpoints.mockRejectedValue(new ApiError('forbidden', 403))
    renderPage()

    await screen.findByTestId('trace-attempt-detail')
    expect(screen.getByTestId('trace-checkpoint-denied').textContent).toContain('没有查看 Checkpoint')
  })

  it('Checkpoint 安全摘要只展示白名单字段与通道信息', async () => {
    renderPage()

    await screen.findByTestId('trace-attempt-detail')
    expect(screen.getByTestId('trace-checkpoint-0').textContent).toContain('cp-2')
    await click('trace-checkpoint-open-0')

    const state = await screen.findByTestId('trace-checkpoint-state')
    expect(state.textContent).toContain('任务状态')
    expect(state.textContent).toContain('completed')
    expect(state.textContent).not.toContain('messages')
    expect(screen.getByTestId('trace-checkpoint-messages').textContent).toContain('存在')
    expect(screen.getByTestId('trace-checkpoint-channels').textContent).toContain('messages')
  })
})

describe('TraceConsolePage 错误与空状态', () => {
  it('Run 不存在时展示 404 提示', async () => {
    mocks.getRunTrace.mockRejectedValue(new ApiError('not found', 404))
    renderPage()

    expect((await screen.findByTestId('trace-overview-state')).textContent).toContain('不存在')
  })

  it('没有轨迹权限时展示 403 提示', async () => {
    mocks.getRunTrace.mockRejectedValue(new ApiError('forbidden', 403))
    renderPage()

    expect((await screen.findByTestId('trace-overview-state')).textContent)
      .toContain('没有查看该 Run 执行轨迹的权限')
  })
})

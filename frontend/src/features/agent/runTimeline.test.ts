import { describe, expect, it } from 'vitest'
import type { RunEventHistoryItem } from './api'
import type { RunTimelineEvent } from './runTimeline'
import {
  mergeTimelineEvents,
  sameCreatedAt,
  toTimelineEventFromHistory,
  toTimelineEventFromSse,
} from './runTimeline'

const RUN_ID = 'run-1'

function historyItem(seq: number, status: RunTimelineEvent['status'], overrides: Partial<RunEventHistoryItem> = {}): RunEventHistoryItem {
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
    created_at: '2026-12-05T10:00:00.123456Z',
  }
  return Object.assign(base, overrides)
}

function timelineEvent(seq: number, status: RunTimelineEvent['status'], overrides: Partial<RunTimelineEvent> = {}): RunTimelineEvent {
  const base: RunTimelineEvent = {
    runId: RUN_ID,
    seq,
    eventType: 'status_changed',
    status,
    attempt: 1,
    error: null,
    stepId: null,
    stepName: null,
    toolId: null,
    toolName: null,
    success: null,
    errorType: null,
    approvalId: null,
    createdAt: '2026-12-05T10:00:00.123456Z',
    source: 'sse',
  }
  return Object.assign(base, overrides)
}

function ssePayload(seq: number, status: RunTimelineEvent['status'], overrides: Partial<Parameters<typeof toTimelineEventFromSse>[0]> = {}) {
  const base: Parameters<typeof toTimelineEventFromSse>[0] = {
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
    created_at: '2026-12-05T10:00:00.123456Z',
  }
  return Object.assign(base, overrides)
}

describe('sameCreatedAt', () => {
  it('补零等价的小数秒视为相同', () => {
    expect(sameCreatedAt('2026-12-05T10:00:00.123Z', '2026-12-05T10:00:00.123000Z')).toBe(true)
    expect(sameCreatedAt('2026-12-05T10:00:00.1234Z', '2026-12-05T10:00:00.12340Z')).toBe(true)
  })

  it('同一时刻不同 UTC 时区偏移视为相同', () => {
    expect(sameCreatedAt('2026-12-05T10:00:00.123Z', '2026-12-05T18:00:00.123+08:00')).toBe(true)
    expect(sameCreatedAt('2026-12-05T10:00:00Z', '2026-12-05T11:00:00+01:00')).toBe(true)
  })

  it('同一毫秒内微秒不同视为不同', () => {
    expect(sameCreatedAt('2026-12-05T10:00:00.123456Z', '2026-12-05T10:00:00.123457Z')).toBe(false)
    expect(sameCreatedAt('2026-12-05T10:00:00.123456Z', '2026-12-05T10:00:00.123000Z')).toBe(false)
  })

  it('不同毫秒视为不同', () => {
    expect(sameCreatedAt('2026-12-05T10:00:00.123Z', '2026-12-05T10:00:00.124Z')).toBe(false)
  })

  it('无法解析时回退原始字符串比较', () => {
    expect(sameCreatedAt('not-a-date', 'not-a-date')).toBe(true)
    expect(sameCreatedAt('not-a-date', 'other')).toBe(false)
  })

  it('非法月份回退字符串比较，不与滚动后的日期等价', () => {
    expect(sameCreatedAt('2026-13-01T00:00:00Z', '2026-13-01T00:00:00Z')).toBe(true)
    expect(sameCreatedAt('2026-13-01T00:00:00Z', '2027-01-01T00:00:00Z')).toBe(false)
  })

  it('非法日（含平年 2 月 30 日）回退字符串比较', () => {
    expect(sameCreatedAt('2026-02-30T00:00:00Z', '2026-03-02T00:00:00Z')).toBe(false)
    expect(sameCreatedAt('2026-04-31T00:00:00Z', '2026-05-01T00:00:00Z')).toBe(false)
  })

  it('闰年 2 月 29 日有效，平年无效', () => {
    expect(sameCreatedAt('2024-02-29T00:00:00Z', '2024-02-29T00:00:00.000Z')).toBe(true)
    expect(sameCreatedAt('2026-02-29T00:00:00Z', '2026-03-01T00:00:00Z')).toBe(false)
  })

  it('非法小时/分钟/秒回退字符串比较，不与滚动后的时间等价', () => {
    expect(sameCreatedAt('2026-12-05T25:00:00Z', '2026-12-06T01:00:00Z')).toBe(false)
    expect(sameCreatedAt('2026-12-05T10:60:00Z', '2026-12-05T11:00:00Z')).toBe(false)
    expect(sameCreatedAt('2026-12-05T10:00:60Z', '2026-12-05T10:01:00Z')).toBe(false)
  })

  it('非法时区偏移回退字符串比较', () => {
    expect(sameCreatedAt('2026-12-05T10:00:00+24:00', '2026-12-06T10:00:00Z')).toBe(false)
    expect(sameCreatedAt('2026-12-05T10:00:00-99:00', '2026-12-05T10:00:00Z')).toBe(false)
  })

  it('合法边界仍按时间比较', () => {
    expect(sameCreatedAt('2026-12-05T00:00:00+23:59', '2026-12-04T00:01:00Z')).toBe(true)
    expect(sameCreatedAt('2026-12-05T23:59:59-23:59', '2026-12-06T23:58:59Z')).toBe(true)
  })
})

describe('mergeTimelineEvents', () => {
  it('按 seq 升序合并多条事件', () => {
    const result = mergeTimelineEvents(RUN_ID, [], [
      timelineEvent(3, 'completed'),
      timelineEvent(1, 'queued'),
      timelineEvent(2, 'running'),
    ])
    expect(result.events.map((event) => event.seq)).toEqual([1, 2, 3])
    expect(result.conflictSeqs).toEqual([])
    expect(result.rejectedRunIds).toEqual([])
  })

  it('同内容事件（不同 source）去重', () => {
    const history = [toTimelineEventFromHistory(historyItem(1, 'running'), RUN_ID)]
    const sse = [toTimelineEventFromSse(ssePayload(1, 'running'))]
    const result = mergeTimelineEvents(RUN_ID, history, sse)
    expect(result.events).toHaveLength(1)
    expect(result.events[0].source).toBe('history')
    expect(result.conflictSeqs).toEqual([])
  })

  it('同 seq 内容冲突保留先到者并记录冲突 seq', () => {
    const existing = [timelineEvent(1, 'queued')]
    const incoming = [timelineEvent(1, 'completed')]
    const result = mergeTimelineEvents(RUN_ID, existing, incoming)
    expect(result.events[0].status).toBe('queued')
    expect(result.conflictSeqs).toEqual([1])
  })

  it('conflictSeqs 去重', () => {
    const existing = [timelineEvent(1, 'queued'), timelineEvent(2, 'running')]
    const incoming = [timelineEvent(1, 'completed'), timelineEvent(2, 'completed'), timelineEvent(1, 'cancelled')]
    const result = mergeTimelineEvents(RUN_ID, existing, incoming)
    expect(result.conflictSeqs).toEqual([1, 2])
  })

  it('跨 Run 事件拒绝进入时间线并记录 rejectedRunIds（去重）', () => {
    const foreign = timelineEvent(1, 'running', { runId: 'run-other' })
    const foreign2 = timelineEvent(2, 'running', { runId: 'run-other' })
    const result = mergeTimelineEvents(RUN_ID, [], [foreign, foreign2])
    expect(result.events).toEqual([])
    expect(result.rejectedRunIds).toEqual(['run-other'])
    expect(result.conflictSeqs).toEqual([])
  })

  it('跨 Run 事件不计入 conflictSeqs', () => {
    const existing = [timelineEvent(1, 'queued')]
    const foreign = timelineEvent(1, 'completed', { runId: 'run-other' })
    const result = mergeTimelineEvents(RUN_ID, existing, [foreign])
    expect(result.events[0].status).toBe('queued')
    expect(result.conflictSeqs).toEqual([])
    expect(result.rejectedRunIds).toEqual(['run-other'])
  })

  it('retry 后同一 runId 的新 attempt 事件按 seq 续接', () => {
    const existing = [
      timelineEvent(1, 'failed', { attempt: 1, error: '模型不可用' }),
      timelineEvent(2, 'cancelled', { attempt: 1 }),
    ]
    const incoming = [timelineEvent(3, 'queued', { attempt: 2 })]
    const result = mergeTimelineEvents(RUN_ID, existing, incoming)
    expect(result.events.map((event) => event.seq)).toEqual([1, 2, 3])
    expect(result.events[2].attempt).toBe(2)
  })

  it('toTimelineEventFromHistory 补齐 runId 并映射字段', () => {
    const event = toTimelineEventFromHistory(historyItem(1, 'failed', { error: '模型不可用' }), RUN_ID)
    expect(event).toEqual({
      runId: RUN_ID,
      seq: 1,
      eventType: 'status_changed',
      status: 'failed',
      attempt: 1,
      error: '模型不可用',
      stepId: null,
      stepName: null,
      toolId: null,
      toolName: null,
      success: null,
      errorType: null,
      approvalId: null,
      // 第十三章扩展：历史事件没有知识检索字段时归一化为 null。
      knowledgeSearchId: null,
      hitCount: null,
      createdAt: '2026-12-05T10:00:00.123456Z',
      source: 'history',
    })
  })

  it('toTimelineEventFromSse 映射 payload', () => {
    const event = toTimelineEventFromSse(ssePayload(2, 'running', { attempt: 2 }))
    expect(event).toMatchObject({
      runId: RUN_ID,
      seq: 2,
      eventType: 'status_changed',
      status: 'running',
      attempt: 2,
      source: 'sse',
    })
  })
})

describe('Tool 事件映射与合并', () => {
  const TOOL_ID = '22222222-2222-2222-2222-222222222222'

  it('toTimelineEventFromHistory 映射 Tool 字段', () => {
    const event = toTimelineEventFromHistory(
      historyItem(3, 'running', {
        event_type: 'tool_completed',
        status: null,
        tool_id: TOOL_ID,
        tool_name: 'get_ticket_tool',
        success: false,
        error_type: null,
      }),
      RUN_ID,
    )
    expect(event).toMatchObject({
      runId: RUN_ID,
      seq: 3,
      eventType: 'tool_completed',
      status: null,
      toolId: TOOL_ID,
      toolName: 'get_ticket_tool',
      success: false,
      errorType: null,
      source: 'history',
    })
  })

  it('toTimelineEventFromSse 映射 Tool 字段', () => {
    const event = toTimelineEventFromSse(
      ssePayload(3, null, {
        event_type: 'tool_failed',
        tool_id: TOOL_ID,
        tool_name: 'get_ticket_tool',
        error_type: 'RuntimeError',
        error: '工具执行异常',
      }),
    )
    expect(event).toMatchObject({
      eventType: 'tool_failed',
      status: null,
      toolId: TOOL_ID,
      success: null,
      errorType: 'RuntimeError',
      source: 'sse',
    })
  })

  it('历史与 SSE 的同一条 Tool 事件按 (runId, seq) 去重', () => {
    const history = [
      toTimelineEventFromHistory(
        historyItem(2, 'running', {
          event_type: 'tool_started',
          status: null,
          tool_id: TOOL_ID,
          tool_name: 'get_ticket_tool',
        }),
        RUN_ID,
      ),
    ]
    const sse = [
      toTimelineEventFromSse(
        ssePayload(2, null, {
          event_type: 'tool_started',
          tool_id: TOOL_ID,
          tool_name: 'get_ticket_tool',
        }),
      ),
    ]
    const result = mergeTimelineEvents(RUN_ID, history, sse)
    expect(result.events).toHaveLength(1)
    expect(result.events[0].source).toBe('history')
    expect(result.conflictSeqs).toEqual([])
  })

  it('同 seq 但 success 不同视为冲突', () => {
    const existing = [timelineEvent(2, null, { eventType: 'tool_completed', success: true })]
    const incoming = [timelineEvent(2, null, { eventType: 'tool_completed', success: false })]
    const result = mergeTimelineEvents(RUN_ID, existing, incoming)
    expect(result.conflictSeqs).toEqual([2])
    expect(result.events[0].success).toBe(true)
  })

  it('同名工具不同 tool_id 保留为独立事件并按 seq 排序', () => {
    const result = mergeTimelineEvents(RUN_ID, [], [
      timelineEvent(4, null, { eventType: 'tool_completed', toolId: 'tool-b', toolName: 'get_ticket_tool', success: false }),
      timelineEvent(1, null, { eventType: 'tool_started', toolId: 'tool-a', toolName: 'get_ticket_tool' }),
      timelineEvent(3, null, { eventType: 'tool_completed', toolId: 'tool-a', toolName: 'get_ticket_tool', success: true }),
      timelineEvent(2, null, { eventType: 'tool_started', toolId: 'tool-b', toolName: 'get_ticket_tool' }),
    ])
    expect(result.events.map((event) => [event.seq, event.toolId])).toEqual([
      [1, 'tool-a'],
      [2, 'tool-b'],
      [3, 'tool-a'],
      [4, 'tool-b'],
    ])
    expect(result.conflictSeqs).toEqual([])
  })
})

describe('审批事件映射与合并', () => {
  const APPROVAL_ID = '33333333-3333-3333-3333-333333333333'
  const APPROVAL_TYPES = [
    'approval_requested',
    'approval_resolved',
    'approval_expired',
    'approval_cancelled',
  ] as const

  it('历史事件为四种审批事件保留 approval_id', () => {
    APPROVAL_TYPES.forEach((eventType, index) => {
      const event = toTimelineEventFromHistory(
        historyItem(index + 1, 'running', {
          event_type: eventType,
          status: null,
          approval_id: APPROVAL_ID,
        }),
        RUN_ID,
      )
      expect(event).toMatchObject({
        eventType,
        status: null,
        approvalId: APPROVAL_ID,
        source: 'history',
      })
    })
  })

  it('SSE 事件为四种审批事件保留 approval_id', () => {
    APPROVAL_TYPES.forEach((eventType, index) => {
      const event = toTimelineEventFromSse(
        ssePayload(index + 1, null, { event_type: eventType, approval_id: APPROVAL_ID }),
      )
      expect(event).toMatchObject({ eventType, approvalId: APPROVAL_ID, source: 'sse' })
    })
  })

  it('非审批事件的 approvalId 为 null', () => {
    expect(toTimelineEventFromSse(ssePayload(1, 'running')).approvalId).toBeNull()
    expect(toTimelineEventFromHistory(historyItem(1, 'running'), RUN_ID).approvalId).toBeNull()
  })

  it('历史与 SSE 的同一条审批事件按 (runId, seq) 去重', () => {
    const payload = { event_type: 'approval_requested' as const, status: null, approval_id: APPROVAL_ID }
    const history = [toTimelineEventFromHistory(historyItem(2, null, payload), RUN_ID)]
    const sse = [toTimelineEventFromSse(ssePayload(2, null, payload))]
    const result = mergeTimelineEvents(RUN_ID, history, sse)
    expect(result.events).toHaveLength(1)
    expect(result.events[0].source).toBe('history')
    expect(result.events[0].approvalId).toBe(APPROVAL_ID)
    expect(result.conflictSeqs).toEqual([])
  })

  it('先 SSE 后历史同样只保留一份', () => {
    const payload = { event_type: 'approval_resolved' as const, status: null, approval_id: APPROVAL_ID }
    const sse = [toTimelineEventFromSse(ssePayload(3, null, payload))]
    const history = [toTimelineEventFromHistory(historyItem(3, null, payload), RUN_ID)]
    const result = mergeTimelineEvents(RUN_ID, sse, history)
    expect(result.events).toHaveLength(1)
    expect(result.events[0].source).toBe('sse')
    expect(result.conflictSeqs).toEqual([])
  })

  it('同 seq 但 approval_id 不同视为内容冲突', () => {
    const existing = [
      timelineEvent(4, null, {
        eventType: 'approval_resolved',
        approvalId: APPROVAL_ID,
      }),
    ]
    const incoming = [
      timelineEvent(4, null, {
        eventType: 'approval_resolved',
        approvalId: '44444444-4444-4444-4444-444444444444',
      }),
    ]
    const result = mergeTimelineEvents(RUN_ID, existing, incoming)
    expect(result.conflictSeqs).toEqual([4])
    expect(result.events[0].approvalId).toBe(APPROVAL_ID)
  })

  it('审批事件不携带 status，不参与 Run 状态推断', () => {
    const event = toTimelineEventFromSse(
      ssePayload(5, null, { event_type: 'approval_resolved', approval_id: APPROVAL_ID }),
    )
    expect(event.status).toBeNull()
    expect(event.eventType).toBe('approval_resolved')
  })
})

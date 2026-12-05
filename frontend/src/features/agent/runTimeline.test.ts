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

function historyItem(seq: number, status: 'queued' | 'running' | 'completed' | 'failed' | 'cancelled', overrides: Partial<RunEventHistoryItem> = {}): RunEventHistoryItem {
  return {
    seq,
    event_type: 'status_changed',
    status,
    attempt: 1,
    error: null,
    created_at: '2026-12-05T10:00:00.123456Z',
    ...overrides,
  }
}

function timelineEvent(seq: number, status: RunTimelineEvent['status'], overrides: Partial<RunTimelineEvent> = {}): RunTimelineEvent {
  return {
    runId: RUN_ID,
    seq,
    eventType: 'status_changed',
    status,
    attempt: 1,
    error: null,
    createdAt: '2026-12-05T10:00:00.123456Z',
    source: 'sse',
    ...overrides,
  }
}

function ssePayload(seq: number, status: RunTimelineEvent['status'], overrides: Partial<Parameters<typeof toTimelineEventFromSse>[0]> = {}) {
  return {
    run_id: RUN_ID,
    seq,
    event_type: 'status_changed' as const,
    status,
    attempt: 1,
    error: null,
    created_at: '2026-12-05T10:00:00.123456Z',
    ...overrides,
  }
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

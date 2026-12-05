import type { RunEventHistoryItem } from './api'
import type { RunEventPayload, RunEventStatus } from './sse/types'

/** 统一事件模型：历史 API 与 SSE 都映射为该结构，唯一身份是 (runId, seq)。 */
export interface RunTimelineEvent {
  runId: string
  seq: number
  eventType: 'status_changed'
  status: RunEventStatus
  attempt: number
  error: string | null
  createdAt: string
  source: 'history' | 'sse'
}

export interface MergeResult {
  events: RunTimelineEvent[]
  conflictSeqs: number[]
  rejectedRunIds: string[]
}

export type TimelineState = 'idle' | 'loading' | 'loaded' | 'error'

/** 历史 API 条目映射：runId 从请求路径补齐，source 固定为 history。 */
export function toTimelineEventFromHistory(item: RunEventHistoryItem, runId: string): RunTimelineEvent {
  return {
    runId,
    seq: item.seq,
    eventType: item.event_type,
    status: item.status,
    attempt: item.attempt,
    error: item.error,
    createdAt: item.created_at,
    source: 'history',
  }
}

/** SSE 事件映射：payload 已含 run_id。 */
export function toTimelineEventFromSse(event: RunEventPayload): RunTimelineEvent {
  return {
    runId: event.run_id,
    seq: event.seq,
    eventType: event.event_type,
    status: event.status,
    attempt: event.attempt,
    error: event.error,
    createdAt: event.created_at,
    source: 'sse',
  }
}

const ISO_RE =
  /^(\d{4}-\d{2}-\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?$/

function normalizeOffset(offset: string | undefined): string {
  if (!offset || offset === 'Z') return 'Z'
  // 把 +HHMM 归一化为 +HH:MM，保证 Date.parse 可解析。
  if (/^[+-]\d{4}$/.test(offset)) return `${offset.slice(0, 3)}:${offset.slice(3)}`
  return offset
}

/**
 * createdAt 完整精度比较：秒级 epoch（含时区归一化）+ 小数秒补零逐位比较。
 * 同一时刻的不同 UTC 时区表示视为相同；毫秒以下的精度差异视为不同。
 * 无法解析时回退原始字符串严格相等。
 */
export function sameCreatedAt(a: string, b: string): boolean {
  const ma = ISO_RE.exec(a)
  const mb = ISO_RE.exec(b)
  if (!ma || !mb) return a === b

  const epochA = Date.parse(`${ma[1]}T${ma[2]}:${ma[3]}:${ma[4]}${normalizeOffset(ma[6])}`)
  const epochB = Date.parse(`${mb[1]}T${mb[2]}:${mb[3]}:${mb[4]}${normalizeOffset(mb[6])}`)
  if (Number.isNaN(epochA) || Number.isNaN(epochB)) return a === b
  if (epochA !== epochB) return false

  const fractionA = ma[5] ?? ''
  const fractionB = mb[5] ?? ''
  const width = Math.max(fractionA.length, fractionB.length)
  return fractionA.padEnd(width, '0') === fractionB.padEnd(width, '0')
}

function sameContent(a: RunTimelineEvent, b: RunTimelineEvent): boolean {
  return (
    a.eventType === b.eventType &&
    a.status === b.status &&
    a.attempt === b.attempt &&
    a.error === b.error &&
    sameCreatedAt(a.createdAt, b.createdAt)
  )
}

function uniqueSorted<T extends string | number>(values: T[]): T[] {
  return [...new Set(values)].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0))
}

/**
 * 合并历史与 SSE 事件：唯一身份是 (runId, seq)。
 * - 跨 Run 事件拒绝进入时间线，记录 rejectedRunIds；
 * - 同 seq 内容一致去重（source 不参与比较）；
 * - 同 seq 内容冲突保留先到者并记录 conflictSeqs；
 * - 最终按 seq 升序排列。
 */
export function mergeTimelineEvents(
  runId: string,
  existing: RunTimelineEvent[],
  incoming: RunTimelineEvent[],
): MergeResult {
  const conflictSeqs: number[] = []
  const rejectedRunIds: string[] = []
  const bySeq = new Map<number, RunTimelineEvent>()
  for (const event of existing) bySeq.set(event.seq, event)

  for (const item of incoming) {
    if (item.runId !== runId) {
      rejectedRunIds.push(item.runId)
      continue
    }
    const previous = bySeq.get(item.seq)
    if (!previous) {
      bySeq.set(item.seq, item)
      continue
    }
    if (sameContent(previous, item)) continue
    conflictSeqs.push(item.seq)
  }

  const events = [...bySeq.values()].sort((a, b) => a.seq - b.seq)
  return {
    events,
    conflictSeqs: uniqueSorted(conflictSeqs),
    rejectedRunIds: uniqueSorted(rejectedRunIds),
  }
}

/** 冲突序号并入既有列表（去重升序）。 */
export function unionConflictSeqs(current: number[] | undefined, added: number[]): number[] {
  return uniqueSorted([...(current ?? []), ...added])
}

/** 拒绝 Run ID 并入既有列表（去重升序）。 */
export function unionRejectedRunIds(current: string[] | undefined, added: string[]): string[] {
  return uniqueSorted([...(current ?? []), ...added])
}

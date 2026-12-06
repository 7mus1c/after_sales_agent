import type { RunEventHistoryItem } from './api'
import type { RunEventPayload, RunEventStatus, RunEventType } from './sse/types'

/** 统一事件模型：历史 API 与 SSE 都映射为该结构，唯一身份是 (runId, seq)。 */
export interface RunTimelineEvent {
  runId: string
  seq: number
  eventType: RunEventType
  status: RunEventStatus | null
  attempt: number
  error: string | null
  stepId: string | null
  stepName: string | null
  toolId: string | null
  toolName: string | null
  success: boolean | null
  errorType: string | null
  /** 仅 approval_* 事件有值；参与内容一致性比较，避免不同审批被误判为同一事件。 */
  approvalId: string | null
  /** 知识检索事件：一次检索的稳定 ID；非知识事件为 null。 */
  knowledgeSearchId?: string | null
  /** 知识检索完成时的命中数量。 */
  hitCount?: number | null
  createdAt: string
  source: 'history' | 'sse'
}

export interface MergeResult {
  events: RunTimelineEvent[]
  conflictSeqs: number[]
  rejectedRunIds: string[]
}

export type TimelineState = 'idle' | 'loading' | 'loaded' | 'error'

/** History 请求元数据：runId + controller + promise，用于身份判定与 single-flight 复用。 */
export interface HistoryRequest {
  runId: string
  controller: AbortController
  promise: Promise<boolean>
}

/**
 * History 响应是否可提交（可设置 error）。
 * 与 SSE generation 解耦，仅依赖：mounted、Map 内身份、未 abort、entry 存在、runId 匹配。
 * current 为 Map 中当前记录；entry 为提交时最新的 ChatEntry。
 */
export function historyResponseCommittable(
  mounted: boolean,
  current: HistoryRequest | undefined,
  request: HistoryRequest,
  entry: { runId?: string } | undefined,
  requestedRunId: string,
): boolean {
  return (
    mounted &&
    current === request &&
    !request.controller.signal.aborted &&
    entry !== undefined &&
    entry.runId === requestedRunId
  )
}

/** 历史 API 条目映射：runId 从请求路径补齐，source 固定为 history。 */
export function toTimelineEventFromHistory(item: RunEventHistoryItem, runId: string): RunTimelineEvent {
  return {
    runId,
    seq: item.seq,
    eventType: item.event_type,
    status: item.status,
    attempt: item.attempt,
    error: item.error,
    stepId: item.step_id,
    stepName: item.step_name,
    toolId: item.tool_id,
    toolName: item.tool_name,
    success: item.success,
    errorType: item.error_type,
    approvalId: item.approval_id ?? null,
    knowledgeSearchId: item.knowledge_search_id ?? null,
    hitCount: item.hit_count ?? null,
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
    stepId: event.step_id,
    stepName: event.step_name,
    toolId: event.tool_id,
    toolName: event.tool_name,
    success: event.success,
    errorType: event.error_type,
    approvalId: event.approval_id ?? null,
    knowledgeSearchId: event.knowledge_search_id ?? null,
    hitCount: event.hit_count ?? null,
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

function daysInMonth(year: number, month: number): number {
  if (month === 2) {
    const leap = (year % 4 === 0 && year % 100 !== 0) || year % 400 === 0
    return leap ? 29 : 28
  }
  return [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1] ?? 28
}

interface ParsedIso {
  epochMs: number
  fraction: string
}

/** 严格解析：非法日历日期/时间/偏移一律返回 null，避免 Date.parse 静默滚动日期。 */
function parseIsoStrict(value: string): ParsedIso | null {
  const match = ISO_RE.exec(value)
  if (!match) return null
  const [, date, hourText, minuteText, secondText, fraction, offsetRaw] = match

  const [year, month, day] = date.split('-').map(Number)
  if (month < 1 || month > 12) return null
  if (day < 1 || day > daysInMonth(year, month)) return null

  const hour = Number(hourText)
  const minute = Number(minuteText)
  const second = Number(secondText)
  if (hour > 23 || minute > 59 || second > 59) return null

  const offset = normalizeOffset(offsetRaw)
  if (offset !== 'Z') {
    const offsetHour = Number(offset.slice(1, 3))
    const offsetMinute = Number(offset.slice(4))
    if (offsetHour > 23 || offsetMinute > 59) return null
  }

  const epochMs = Date.parse(`${date}T${hourText}:${minuteText}:${secondText}${offset}`)
  if (Number.isNaN(epochMs)) return null
  return { epochMs, fraction: fraction ?? '' }
}

/**
 * createdAt 完整精度比较：严格校验日历日期/时间/偏移后，
 * 秒级 epoch（含时区归一化）+ 小数秒补零逐位比较。
 * 同一时刻的不同 UTC 时区表示视为相同；毫秒以下精度差异视为不同。
 * 无法解析时回退原始字符串严格相等。
 */
export function sameCreatedAt(a: string, b: string): boolean {
  const parsedA = parseIsoStrict(a)
  const parsedB = parseIsoStrict(b)
  if (!parsedA || !parsedB) return a === b

  if (parsedA.epochMs !== parsedB.epochMs) return false
  const width = Math.max(parsedA.fraction.length, parsedB.fraction.length)
  return parsedA.fraction.padEnd(width, '0') === parsedB.fraction.padEnd(width, '0')
}

function sameContent(a: RunTimelineEvent, b: RunTimelineEvent): boolean {
  return (
    a.eventType === b.eventType &&
    a.status === b.status &&
    a.attempt === b.attempt &&
    a.error === b.error &&
    a.stepId === b.stepId &&
    a.stepName === b.stepName &&
    a.toolId === b.toolId &&
    a.toolName === b.toolName &&
    a.success === b.success &&
    a.errorType === b.errorType &&
    a.approvalId === b.approvalId &&
    (a.knowledgeSearchId ?? null) === (b.knowledgeSearchId ?? null) &&
    (a.hitCount ?? null) === (b.hitCount ?? null) &&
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

export type RunEventStatus =
  | 'queued'
  | 'running'
  /** 恢复中：执行 Worker 退出后，新 Worker 正从 Checkpoint 继续，不是终态。 */
  | 'recovering'
  /** 等待人工审批：Run 暂停在 Interrupt 上，尚未进入终态。 */
  | 'waiting_approval'
  | 'completed'
  | 'failed'
  | 'cancelled'

/** RunEvent 的事件类型：状态变更、节点生命周期、工具调用生命周期、人工审批生命周期、知识检索生命周期。 */
export type RunEventType =
  | 'status_changed'
  | 'step_started'
  | 'step_completed'
  | 'step_failed'
  | 'tool_started'
  | 'tool_completed'
  | 'tool_failed'
  | 'approval_requested'
  | 'approval_resolved'
  | 'approval_expired'
  | 'approval_cancelled'
  | 'knowledge_search_started'
  | 'knowledge_search_completed'
  | 'knowledge_search_failed'

/**
 * 一条 Run 事件（历史 API 与 SSE payload 的公共字段）。
 * status 只有 status_changed 事件有值，其余事件为 null；
 * step_id/step_name 仅 Step 事件有值，tool 字段仅 Tool 事件有值；
 * approval_id 仅 approval_* 事件有值；
 * knowledge_search_id / hit_count 仅 knowledge_search_* 事件有值。
 */
export interface RunEventPayload {
  run_id: string
  seq: number
  event_type: RunEventType
  status: RunEventStatus | null
  attempt: number
  error: string | null
  step_id: string | null
  step_name: string | null
  tool_id: string | null
  tool_name: string | null
  success: boolean | null
  error_type: string | null
  approval_id: string | null
  /** 兼容旧后端：缺失表示没有知识检索字段。 */
  knowledge_search_id?: string | null
  hit_count?: number | null
  created_at: string
}

/** 一条完整的 SSE 帧。id 已经按 SSE 继承语义解析为有效值。 */
export interface SseFrame {
  id: string | null
  event: string | null
  data: string[]
  /** 区分「data:」空值与完全没有 data 字段。 */
  hasDataField: boolean
  retry: number | null
}

export type SseErrorCode =
  | 'http'
  | 'network'
  | 'parse'
  | 'read'
  | 'non-retryable'
  | 'cancelled'
  | 'limit'

interface SseErrorOptions {
  status?: number | null
  retryable?: boolean
  retryAfterMs?: number | null
}

export class SseError extends Error {
  readonly code: SseErrorCode
  readonly status: number | null
  readonly retryable: boolean
  readonly retryAfterMs: number | null

  constructor(code: SseErrorCode, message: string, options: SseErrorOptions = {}) {
    super(message)
    this.name = 'SseError'
    this.code = code
    this.status = options.status ?? null
    this.retryable = options.retryable ?? false
    this.retryAfterMs = options.retryAfterMs ?? null
  }
}

export interface SubscribeOptions {
  runId: string
  token: string
  afterSeq?: number
  signal?: AbortSignal
  onEvent: (event: RunEventPayload) => void | Promise<void>
  onError?: (error: SseError) => void
  onRetry?: (attempt: number, delayMs: number) => void
  onUnauthorized?: () => void
  fetchImpl?: typeof fetch
}

export interface Subscription {
  close(): void
}

export const SSE_BASE_DELAY_MS = 500
export const SSE_MIN_DELAY_MS = 250
export const SSE_MAX_DELAY_MS = 15_000
export const SSE_MAX_CONSECUTIVE_FAILURES = 5
export const SSE_MAX_RETRIES = 8
export const SSE_STABLE_CONNECTION_MS = 10_000

export const TERMINAL_STATUSES: ReadonlySet<string> = new Set([
  'completed',
  'failed',
  'cancelled',
])

export const RUN_EVENT_STATUSES: ReadonlySet<string> = new Set([
  'queued',
  'running',
  'recovering',
  'waiting_approval',
  'completed',
  'failed',
  'cancelled',
])

export const RUN_EVENT_TYPES: ReadonlySet<string> = new Set([
  'status_changed',
  'step_started',
  'step_completed',
  'step_failed',
  'tool_started',
  'tool_completed',
  'tool_failed',
  'approval_requested',
  'approval_resolved',
  'approval_expired',
  'approval_cancelled',
  'knowledge_search_started',
  'knowledge_search_completed',
  'knowledge_search_failed',
])

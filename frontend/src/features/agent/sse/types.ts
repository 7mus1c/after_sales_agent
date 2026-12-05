export type RunEventStatus = 'queued' | 'running' | 'completed' | 'failed' | 'cancelled'

export interface RunEventPayload {
  run_id: string
  seq: number
  event_type: 'status_changed'
  status: RunEventStatus
  attempt: number
  error: string | null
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
  'completed',
  'failed',
  'cancelled',
])

import { SseParser } from './sseParser'
import {
  RUN_EVENT_STATUSES,
  RUN_EVENT_TYPES,
  SseError,
  SSE_BASE_DELAY_MS,
  SSE_MAX_CONSECUTIVE_FAILURES,
  SSE_MAX_DELAY_MS,
  SSE_MAX_RETRIES,
  SSE_MIN_DELAY_MS,
  SSE_STABLE_CONNECTION_MS,
  TERMINAL_STATUSES,
} from './types'
import { getApiV1Url } from '../../../shared/apiBase'
import type {
  RunEventPayload,
  RunEventStatus,
  RunEventType,
  SubscribeOptions,
  Subscription,
} from './types'

const STREAM_PATH = (runId: string) =>
  getApiV1Url(`/agent/runs/${encodeURIComponent(runId)}/events/stream`)

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

/**
 * 对 JSON 解析结果做运行时校验，并确认 run_id 与当前订阅一致。
 * 按 event_type 分别校验专属字段：status_changed 只带 status；
 * step_* 只带 step_id/step_name；tool_* 只带 tool_* 与 success/error_type；
 * approval_* 只带 approval_id；knowledge_search_* 只带 knowledge_search_id/hit_count。
 */
function validateRunEvent(value: unknown, runId: string): RunEventPayload | null {
  if (!isRecord(value)) return null
  if (value.run_id !== runId) return null
  if (
    typeof value.event_type !== 'string' ||
    !RUN_EVENT_TYPES.has(value.event_type)
  ) {
    return null
  }
  const eventType = value.event_type as RunEventType
  if (
    typeof value.seq !== 'number' ||
    !Number.isInteger(value.seq) ||
    value.seq < 1
  ) {
    return null
  }
  if (
    typeof value.attempt !== 'number' ||
    !Number.isInteger(value.attempt) ||
    value.attempt < 0
  ) {
    return null
  }
  if (value.error !== null && typeof value.error !== 'string') return null
  if (
    typeof value.created_at !== 'string' ||
    Number.isNaN(Date.parse(value.created_at))
  ) {
    return null
  }

  // status：仅 status_changed 有值，其余必须为空。
  let status: RunEventStatus | null = null
  if (eventType === 'status_changed') {
    if (typeof value.status !== 'string' || !RUN_EVENT_STATUSES.has(value.status)) {
      return null
    }
    status = value.status as RunEventStatus
  } else if (value.status !== null && value.status !== undefined) {
    return null
  }

  const stepId = readOptionalString(value.step_id)
  const stepName = readOptionalString(value.step_name)
  const toolId = readOptionalString(value.tool_id)
  const toolName = readOptionalString(value.tool_name)
  const errorType = readOptionalString(value.error_type)
  // 旧数据可能没有该字段：缺失按 null 处理；approval_* 事件必须携带。
  const approvalId = readOptionalString(value.approval_id)
  // 知识检索事件字段同样兼容旧后端（缺失按 null）。
  const knowledgeSearchId = readOptionalString(value.knowledge_search_id)
  if (
    !stepId.ok ||
    !stepName.ok ||
    !toolId.ok ||
    !toolName.ok ||
    !errorType.ok ||
    !approvalId.ok ||
    !knowledgeSearchId.ok
  ) {
    return null
  }
  if (
    value.hit_count !== null &&
    value.hit_count !== undefined &&
    (typeof value.hit_count !== 'number' ||
      !Number.isInteger(value.hit_count) ||
      value.hit_count < 0)
  ) {
    return null
  }
  const hitCount = typeof value.hit_count === 'number' ? value.hit_count : null
  if (value.success !== null && value.success !== undefined && typeof value.success !== 'boolean') {
    return null
  }
  const success = typeof value.success === 'boolean' ? value.success : null
  const error = (value.error ?? null) as string | null

  // 事件专属字段互斥，与后端 CHECK 约束保持一致。
  if (eventType === 'status_changed') {
    if (stepId.value || stepName.value || toolId.value || toolName.value) return null
    if (success !== null || errorType.value || approvalId.value) return null
    if (knowledgeSearchId.value || hitCount !== null) return null
  } else if (eventType.startsWith('step_')) {
    if (!stepId.value || !stepName.value) return null
    if (toolId.value || toolName.value || success !== null || errorType.value) return null
    if (approvalId.value || knowledgeSearchId.value || hitCount !== null) return null
  } else if (eventType.startsWith('tool_')) {
    if (!toolId.value || !toolName.value) return null
    if (stepId.value || stepName.value) return null
    if (approvalId.value || knowledgeSearchId.value || hitCount !== null) return null
    if (eventType === 'tool_completed' && errorType.value) return null
    if (eventType !== 'tool_completed' && success !== null) return null
    if (eventType !== 'tool_failed' && errorType.value) return null
    // 与后端 CHECK 一致：只有 tool_failed 允许携带 error。
    if (eventType !== 'tool_failed' && error !== null) return null
  } else if (eventType.startsWith('knowledge_search_')) {
    // 知识检索：必须带 knowledge_search_id，不得与 step/tool/审批字段混用。
    if (!knowledgeSearchId.value) return null
    if (stepId.value || stepName.value || toolId.value || toolName.value) return null
    if (success !== null || errorType.value || approvalId.value) return null
    if (eventType === 'knowledge_search_started' && (hitCount !== null || error !== null)) return null
    if (eventType === 'knowledge_search_completed' && (hitCount === null || error !== null)) return null
    if (eventType === 'knowledge_search_failed' && (hitCount !== null || !error)) return null
  } else {
    // approval_*：必须携带 approval_id，不得携带 step/tool/success/error 字段。
    if (!approvalId.value) return null
    if (stepId.value || stepName.value || toolId.value || toolName.value) return null
    if (success !== null || errorType.value || error !== null) return null
    if (knowledgeSearchId.value || hitCount !== null) return null
  }

  return {
    run_id: value.run_id,
    seq: value.seq,
    event_type: eventType,
    status,
    attempt: value.attempt,
    error,
    step_id: stepId.value,
    step_name: stepName.value,
    tool_id: toolId.value,
    tool_name: toolName.value,
    success,
    error_type: errorType.value,
    approval_id: approvalId.value,
    knowledge_search_id: knowledgeSearchId.value,
    hit_count: hitCount,
    created_at: value.created_at,
  }
}

/** 可空字符串字段：null/undefined 归一为 null，其他类型视为协议错误。 */
function readOptionalString(
  value: unknown,
): { ok: true; value: string | null } | { ok: false } {
  if (value === null || value === undefined) return { ok: true, value: null }
  if (typeof value === 'string') return { ok: true, value }
  return { ok: false }
}

/** 同时支持「秒」和 HTTP 日期两种 Retry-After 格式。 */
export function parseRetryAfter(value: string | null, now = Date.now()): number | null {
  if (value === null) return null
  const trimmed = value.trim()
  if (/^\d+$/.test(trimmed)) return Number(trimmed) * 1000
  const parsed = Date.parse(trimmed)
  if (Number.isNaN(parsed)) return null
  return Math.max(0, parsed - now)
}

function clampDelay(value: number): number {
  return Math.max(SSE_MIN_DELAY_MS, Math.min(SSE_MAX_DELAY_MS, value))
}

/** 可被 abort 唤醒的退避等待。 */
function sleep(delayMs: number, signal: AbortSignal): Promise<void> {
  if (delayMs <= 0) return Promise.resolve()
  return new Promise<void>((resolve) => {
    const finish = () => {
      clearTimeout(timer)
      signal.removeEventListener('abort', finish)
      resolve()
    }
    const timer = setTimeout(finish, delayMs)
    signal.addEventListener('abort', finish, { once: true })
  })
}

interface ConnectResult {
  connectedAt: number
  terminalSeen: boolean
}

export function subscribeRunEvents(options: SubscribeOptions): Subscription {
  const {
    runId,
    token,
    afterSeq,
    signal: externalSignal,
    onEvent,
    onError,
    onRetry,
    onUnauthorized,
    fetchImpl = fetch,
  } = options

  const internal = new AbortController()
  const signal = externalSignal
    ? AbortSignal.any([externalSignal, internal.signal])
    : internal.signal

  let closed = false
  let generation = 0
  let failures = 0
  let retries = 0
  let firstConnection = true
  let unauthorizedNotified = false

  // 客户端业务恢复游标，独立于 Parser 的协议 lastEventId。
  let restoreCursor: string | null = afterSeq === undefined ? null : String(afterSeq)

  const handleExternalAbort = () => close()

  function close(): void {
    if (closed) return
    closed = true
    generation += 1
    internal.abort()
    externalSignal?.removeEventListener('abort', handleExternalAbort)
  }

  externalSignal?.addEventListener('abort', handleExternalAbort, { once: true })

  function notifyError(error: SseError): void {
    if (closed) return
    onError?.(error)
  }

  function notifyUnauthorized(): void {
    if (unauthorizedNotified) return
    unauthorizedNotified = true
    onUnauthorized?.()
  }

  async function connect(myGeneration: number): Promise<ConnectResult> {
    const headers = new Headers({
      Accept: 'text/event-stream',
      Authorization: `Bearer ${token}`,
      'Cache-Control': 'no-cache',
    })
    if (restoreCursor !== null) headers.set('Last-Event-ID', restoreCursor)

    const query = firstConnection && afterSeq !== undefined ? `?after_seq=${afterSeq}` : ''
    const url = `${STREAM_PATH(runId)}${query}`

    let response: Response
    try {
      response = await fetchImpl(url, { headers, signal })
    } catch {
      throw signal.aborted || closed
        ? new SseError('cancelled', '订阅已取消')
        : new SseError('network', '无法连接事件服务', { retryable: true })
    }

    if (!response.ok) {
      const status = response.status
      if (status === 401) notifyUnauthorized()
      const retryAfterMs =
        status === 429 ? parseRetryAfter(response.headers.get('Retry-After')) : null
      throw new SseError('http', `事件服务返回 HTTP ${status}`, {
        status,
        retryable: status === 429 || status >= 500,
        retryAfterMs,
      })
    }

    const contentType = response.headers.get('content-type') ?? ''
    if (!contentType.toLowerCase().startsWith('text/event-stream')) {
      throw new SseError('http', '事件服务返回了非 SSE 响应', { retryable: false })
    }
    if (!response.body) {
      throw new SseError('http', '事件响应没有可读流', { retryable: false })
    }

    const connectedAt = Date.now()
    const reader = response.body.getReader()
    const parser = new SseParser()
    let terminalSeen = false

    try {
      while (!closed && !signal.aborted && generation === myGeneration && !terminalSeen) {
        let result: ReadableStreamReadResult<Uint8Array>
        try {
          result = await reader.read()
        } catch {
          throw closed || signal.aborted || generation !== myGeneration
            ? new SseError('cancelled', '订阅已取消')
            : new SseError('read', '事件流读取失败', { retryable: true })
        }
        if (result.done) break

        const frames = parser.push(result.value)
        for (const frame of frames) {
          if (!frame.hasDataField) continue
          const raw = frame.data.join('\n')
          if (raw === '') continue

          let decoded: unknown
          try {
            decoded = JSON.parse(raw)
          } catch {
            throw new SseError('parse', '事件数据不是合法 JSON', { retryable: false })
          }
          const payload = validateRunEvent(decoded, runId)
          if (payload === null) {
            throw new SseError('parse', '事件数据不符合 RunEvent 约定', {
              retryable: false,
            })
          }

          try {
            await onEvent(payload)
          } catch {
            throw new SseError('parse', '事件交付失败', { retryable: false })
          }

          // 只有完整解析并成功交付后才推进业务恢复游标。
          if (frame.id !== null && /^\d+$/.test(frame.id)) {
            restoreCursor = frame.id
          }
          if (
            payload.event_type === 'status_changed' &&
            payload.status !== null &&
            TERMINAL_STATUSES.has(payload.status)
          ) {
            terminalSeen = true
            break
          }
        }
      }
    } finally {
      try {
        await reader.cancel()
      } catch {
        // 流已关闭时 cancel 可能失败，不影响释放。
      }
      reader.releaseLock()
      parser.finish()
    }

    return { connectedAt, terminalSeen }
  }

  async function run(): Promise<void> {
    try {
      while (
        !closed &&
        !signal.aborted &&
        failures < SSE_MAX_CONSECUTIVE_FAILURES &&
        retries < SSE_MAX_RETRIES
      ) {
        const myGeneration = generation
        let retryAfterMs: number | null = null
        let connectedAt: number | null = null
        let terminalSeen = false

        try {
          const result = await connect(myGeneration)
          connectedAt = result.connectedAt
          terminalSeen = result.terminalSeen
        } catch (error) {
          if (closed || signal.aborted || generation !== myGeneration) return
          const sseError =
            error instanceof SseError
              ? error
              : new SseError('network', '订阅连接失败', { retryable: true })
          retryAfterMs = sseError.retryAfterMs
          if (!sseError.retryable) {
            notifyError(sseError)
            return
          }
        } finally {
          firstConnection = false
        }

        if (closed || signal.aborted || generation !== myGeneration) return
        if (terminalSeen) return

        // 收到事件不重置计数；只有稳定连接才允许重置。
        if (connectedAt !== null && Date.now() - connectedAt >= SSE_STABLE_CONNECTION_MS) {
          failures = 0
          retries = 0
        } else {
          failures += 1
          retries += 1
        }

        if (
          failures >= SSE_MAX_CONSECUTIVE_FAILURES ||
          retries >= SSE_MAX_RETRIES
        ) {
          notifyError(new SseError('limit', '重连次数已达上限'))
          return
        }

        const exponential = Math.min(
          SSE_MAX_DELAY_MS,
          SSE_BASE_DELAY_MS * 2 ** Math.max(0, retries - 1),
        )
        const jittered = exponential * (0.8 + Math.random() * 0.4)
        const backoff = clampDelay(jittered)
        // Retry-After 为 0 时仍遵守最小重连延迟。
        const delay =
          retryAfterMs === null ? backoff : clampDelay(retryAfterMs)
        onRetry?.(retries, delay)
        await sleep(delay, signal)
      }
    } catch (error) {
      if (!closed) {
        notifyError(
          error instanceof SseError
            ? error
            : new SseError('network', '订阅异常终止'),
        )
      }
    }
  }

  void run()
  return { close }
}

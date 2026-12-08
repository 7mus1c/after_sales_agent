import type {
  AggregateDuration,
  AttemptSummary,
  DurationWindow,
  TokenUsage,
  ToolCallDetail,
} from './api'

/** Tool 调用状态文案：区分执行异常、业务失败与结果未知。 */
export const TOOL_STATUS_LABEL: Record<ToolCallDetail['status'], string> = {
  running: '执行中／未完成',
  succeeded: '执行成功',
  business_failed: '执行完成，业务失败',
  unknown_result: '执行完成，业务结果未知',
  failed: '执行异常',
}

export const APPROVAL_STATUS_LABEL: Record<string, string> = {
  pending: '等待审批',
  approved: '已批准',
  rejected: '已拒绝',
  expired: '已过期',
  cancelled: '已撤销',
}

export const KNOWLEDGE_STATUS_LABEL: Record<string, string> = {
  running: '检索中',
  completed: '检索完成',
  failed: '检索失败',
}

export const CHECKPOINT_SOURCE_LABEL: Record<string, string> = {
  input: '输入',
  loop: '节点执行',
  update: '状态更新',
  fork: '分叉',
}

export function formatDateTime(value: string | null): string {
  if (!value) return '—'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}

/** 缺失结束时间时显示 incomplete，绝不把未完成调用显示成 0ms。 */
export function formatWindow(window: DurationWindow): string {
  if (!window.complete || window.duration_ms === null) return 'incomplete'
  return `${window.duration_ms} ms`
}

export function formatAggregate(aggregate: AggregateDuration): string {
  if (aggregate.item_count === 0) return '—'
  if (!aggregate.complete || aggregate.total_ms === null) {
    return `incomplete（${aggregate.incomplete_count}/${aggregate.item_count} 条缺少结束事件）`
  }
  return `${aggregate.total_ms} ms`
}

/** Provider 没有返回用量时显示 unavailable，不用 0 或估算值代替。 */
export function formatTokens(usage: TokenUsage): string {
  if (!usage.available) return 'unavailable'
  return `${usage.input_tokens ?? 0} / ${usage.output_tokens ?? 0} / ${usage.total_tokens ?? 0}`
}

export function formatTokenDetail(usage: TokenUsage): string {
  if (!usage.available) {
    return usage.calls > 0
      ? `unavailable（${usage.calls_without_usage}/${usage.calls} 次调用未返回用量）`
      : 'unavailable'
  }
  return `输入 ${usage.input_tokens} · 输出 ${usage.output_tokens} · 总计 ${usage.total_tokens}`
}

/** 安全 JSON 文本预览：只作为文本渲染，不注入 HTML。 */
export function previewJson(value: unknown): string {
  if (value === null || value === undefined) return '—'
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}

export function attemptTitle(attempt: AttemptSummary): string {
  const parts = [`第 ${attempt.attempt} 次尝试`]
  if (attempt.retried && attempt.superseded_by !== null) {
    parts.push(`已被第 ${attempt.superseded_by} 次重试`)
  }
  if (attempt.recovered) parts.push('含崩溃恢复')
  if (attempt.has_approval_wait) parts.push('含审批等待')
  return parts.join(' · ')
}

/** Checkpoint 状态摘要的展示名；只展示白名单内的键。 */
export const CHECKPOINT_STATE_LABEL: Record<string, string> = {
  task_status: '任务状态',
  intent: '意图',
  ticket_id: '工单 ID',
}

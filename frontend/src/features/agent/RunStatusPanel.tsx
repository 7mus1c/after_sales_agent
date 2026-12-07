import { ApiError } from '../../shared/http'
import type { ChatEntry, CreationState, ChatConnectionStatus } from './chat'
import type { RunEventStatus } from './sse/types'

/** 创建失败分类：failed = 明确被拒且未创建 Run；unknown = 结果不确定。 */
export function classifyCreationFailure(
  error: unknown,
): 'failed' | 'unknown' {
  if (!(error instanceof ApiError)) return 'unknown'
  // 408 请求超时、429 限流、5xx 网关错误均无法证明发生在创建事务之前，保守归 unknown。
  if (error.status >= 500 || error.status === 408 || error.status === 429) return 'unknown'
  return 'failed'
}

export const RUN_STATUS_LABEL: Record<RunEventStatus, string> = {
  queued: '排队中',
  running: '执行中',
  recovering: '恢复中',
  waiting_approval: '等待审批',
  completed: '已完成',
  failed: '执行失败',
  cancelled: '已取消',
}

export const CREATION_LABEL: Record<CreationState, string> = {
  submitting: '提交中',
  confirmed: '',
  failed: '创建失败',
  unknown: '创建结果待确认',
  stopped: '已停止等待',
}

export const CONNECTION_LABEL: Record<ChatConnectionStatus, string> = {
  idle: '等待创建',
  connecting: '连接恢复中',
  live: '实时连接',
  interrupted: '连接中断',
  error: '连接异常',
  closed: '连接已关闭',
}

export const CONNECTION_HINT: Record<ChatConnectionStatus, string> = {
  idle: '创建请求尚未返回',
  connecting: '正在建立或恢复事件订阅',
  live: '事件订阅正常',
  interrupted: '任务仍在执行，正在恢复事件订阅',
  error: '事件订阅连接异常',
  closed: '订阅已结束',
}

export type PhaseNodeState = 'current' | 'reached' | 'expected' | 'unconfirmed'

export interface PhaseNode {
  label: string
  state: PhaseNodeState
}

export const PHASE_CAPTION = '阶段指示，非事件历史'

/**
 * 由当前 runStatus 推导阶段指示。
 * failed/cancelled 不能断言是否经过 running（unconfirmed）；
 * completed 依赖后端不变量：worker 必先 claim → running。
 */
export function phaseIndicator(runStatus?: RunEventStatus): PhaseNode[] | null {
  if (!runStatus) return null
  const queued: PhaseNode = { label: '排队中', state: 'current' }
  const running: PhaseNode = { label: '执行中', state: 'expected' }
  if (runStatus === 'queued') {
    return [queued, running, { label: '终态', state: 'expected' }]
  }
  const reachedQueued: PhaseNode = { label: '排队中', state: 'reached' }
  if (runStatus === 'running') {
    return [
      reachedQueued,
      { label: '执行中', state: 'current' },
      { label: '终态', state: 'expected' },
    ]
  }
  // 恢复中：执行 Worker 已退出，新 Worker 正从 Checkpoint 继续。
  if (runStatus === 'recovering') {
    return [
      reachedQueued,
      { label: '执行中', state: 'reached' },
      { label: '恢复中', state: 'current' },
      { label: '终态', state: 'expected' },
    ]
  }
  // 等待审批是暂停态，不是终态：审批决策后仍可能有后续节点。
  if (runStatus === 'waiting_approval') {
    return [
      reachedQueued,
      { label: '执行中', state: 'reached' },
      { label: '等待审批', state: 'current' },
      { label: '终态', state: 'expected' },
    ]
  }
  // 终态：completed 的 running 为 reached；failed/cancelled 为 unconfirmed。
  const runningNode: PhaseNode =
    runStatus === 'completed'
      ? { label: '执行中', state: 'reached' }
      : { label: '执行中', state: 'unconfirmed' }
  const terminal: PhaseNode = {
    label: RUN_STATUS_LABEL[runStatus],
    state: 'current',
  }
  return [reachedQueued, runningNode, terminal]
}

/** 连接芯片：仅 Run 已创建（或提交在途）时展示；无 runId 一律显示「等待创建」。 */
export function showConnectionChip(entry: ChatEntry): boolean {
  return Boolean(entry.runId) || entry.creationState === 'submitting'
}

export function connectionChip(entry: ChatEntry): { text: string; hint: string } {
  if (!entry.runId) {
    return { text: '等待创建', hint: '创建请求尚未返回' }
  }
  return {
    text: CONNECTION_LABEL[entry.connection],
    hint: CONNECTION_HINT[entry.connection],
  }
}

function isTerminal(runStatus?: RunEventStatus) {
  return runStatus === 'completed' || runStatus === 'failed' || runStatus === 'cancelled'
}

export function canRetry(entry: ChatEntry) {
  return Boolean(entry.runId) && entry.runStatus === 'failed'
}

export function canCancel(entry: ChatEntry) {
  if (isTerminal(entry.runStatus)) return false
  if (entry.runId) return true
  return entry.creationState === 'submitting' || entry.creationState === 'unknown'
}

export function canResend(entry: ChatEntry) {
  if (entry.runId) return false
  if (entry.creationState === 'unknown') return true
  if (entry.creationState === 'stopped') return true
  return entry.creationState === 'failed' && !entry.idempotencyConflict
}

export function runBadge(entry: ChatEntry): { text: string; kind: string } {
  if (entry.runId && entry.runStatus) {
    return { text: RUN_STATUS_LABEL[entry.runStatus], kind: `run-${entry.runStatus}` }
  }
  const state = entry.creationState
  return { text: CREATION_LABEL[state], kind: `creation-${state}` }
}

interface Notice {
  kind: 'error' | 'warn' | 'muted'
  label: string
  text: string
}

/** 通知区：只收集运行期错误；创建阶段信息只在正文区渲染，避免重复。 */
export function collectNotices(entry: ChatEntry): Notice[] {
  const notices: Notice[] = []
  if (!entry.runId) return notices
  if (entry.runStatus === 'failed') {
    notices.push({
      kind: 'error',
      label: '执行失败',
      text: entry.error ?? entry.reply ?? 'Run 执行失败',
    })
  }
  if (entry.detailError) {
    notices.push({ kind: 'warn', label: '结果读取失败', text: entry.detailError })
  }
  if (entry.cancelError) {
    notices.push({ kind: 'warn', label: '取消失败', text: entry.cancelError })
  }
  if (entry.syncError) {
    notices.push({ kind: 'warn', label: '状态同步失败', text: entry.syncError })
  }
  if (notices.length === 0 && entry.connection === 'error') {
    notices.push({ kind: 'muted', label: '连接', text: '连接异常，事件暂不可用' })
  }
  return notices
}

/** 正文区：每条 entry 至多一种正文（§6 唯一展示规则）。 */
export function entryBody(entry: ChatEntry): { text: string; kind: 'body' | 'warn' | 'error' | 'muted' } | null {
  if (entry.runId) {
    if (entry.runStatus === 'completed' && entry.result !== undefined) {
      return { text: entry.result, kind: 'body' }
    }
    if (entry.runStatus === 'completed' && entry.detailError) return null
    if (entry.runStatus === 'failed') return null
    if (entry.reply) return { text: entry.reply, kind: 'body' }
    return null
  }
  switch (entry.creationState) {
    case 'submitting':
      return { text: '正在提交…', kind: 'body' }
    case 'failed':
      return entry.idempotencyConflict
        ? { text: '该幂等键已被其他消息占用，无法使用原键重发', kind: 'error' }
        : { text: entry.reply ?? '创建失败', kind: 'error' }
    case 'unknown':
      return { text: '创建结果待确认，可复用原 Idempotency-Key 安全重发', kind: 'warn' }
    case 'stopped':
      return { text: '已停止等待创建结果', kind: 'muted' }
    default:
      return null
  }
}

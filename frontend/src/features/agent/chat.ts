import { createContext, useContext } from 'react'
import type { Citation } from '../knowledge/types'
import type { TimelineState, RunTimelineEvent } from './runTimeline'
import type { RunEventStatus } from './sse/types'

/** SSE 连接层状态，与 Run 业务状态严格分离。 */
export type ChatConnectionStatus =
  | 'idle'
  | 'connecting'
  | 'live'
  | 'interrupted'
  | 'error'
  | 'closed'

/** 创建请求的阶段，与 Run 业务状态（runStatus）严格分离。 */
export type CreationState =
  | 'submitting'
  | 'confirmed'
  | 'failed'
  | 'unknown'
  | 'stopped'

export interface ChatEntry {
  id: number
  message: string
  reply?: string
  failed?: boolean

  runId?: string
  runStatus?: RunEventStatus
  attempt?: number
  /** 展示用高水位；去重权威在 Provider 的 ref Map 中。 */
  lastSeq: number
  result?: string
  /** 知识库引用：只展示后端依据真实检索结果生成的来源。 */
  citations?: Citation[]
  /** RunEvent.failed 携带的业务错误。 */
  error?: string
  /** completed 后详情读取失败的连接层错误，与业务 error 分开。 */
  detailError?: string
  /** 后端 cancel 请求失败的业务冲突提示。 */
  cancelError?: string
  /** 409 后 GET Detail 同步权威状态失败，与 error/detailError/cancelError 分开。 */
  syncError?: string
  connection: ChatConnectionStatus
  idempotencyKey: string
  /** 创建请求阶段，与 runStatus 分离。 */
  creationState: CreationState
  /** 创建请求因幂等键冲突被拒；此时复用原键重发必然再次失败。 */
  idempotencyConflict?: boolean

  /** Run 历史事件时间线（history + SSE 合并，按 seq 升序）。 */
  timeline: RunTimelineEvent[]
  /** 历史事件加载状态，与 Run 业务状态、SSE 连接状态分离。 */
  timelineState: TimelineState
  /** 当前 Run 内内容冲突的事件 seq（去重升序）。 */
  timelineConflicts: number[]
  /** 收到过但被拒绝的其他 Run 事件来源（去重）。 */
  timelineRejectedRunIds: string[]
}

export type UiOperationKind = 'retry' | 'cancel' | 'resend'

export const AgentChatContext = createContext<{
  entries: ChatEntry[]
  busy: boolean
  draft: string
  setDraft: (value: string) => void
  send: (message: string) => boolean
  retry: (id: number) => boolean
  resend: (id: number) => boolean
  cancel: (id: number) => void
  /** activeOps Map 的只读 UI 镜像；仅用于按钮展示，互斥权威仍是 Provider 内的 Map。 */
  activeOps: Readonly<Record<number, UiOperationKind>>
  /** 手动重新加载指定消息的 Run 历史事件时间线。 */
  reloadTimeline: (id: number) => void
} | null>(null)

export function useAgentChat() {
  const chat = useContext(AgentChatContext)
  if (!chat) throw new Error('useAgentChat requires AgentChatProvider')
  return chat
}

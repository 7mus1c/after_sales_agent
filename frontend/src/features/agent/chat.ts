import { createContext, useContext } from 'react'
import type { RunEventStatus } from './sse/types'

/** SSE 连接层状态，与 Run 业务状态严格分离。 */
export type ChatConnectionStatus =
  | 'idle'
  | 'connecting'
  | 'live'
  | 'interrupted'
  | 'error'
  | 'closed'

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
}

export const AgentChatContext = createContext<{
  entries: ChatEntry[]
  busy: boolean
  draft: string
  setDraft: (value: string) => void
  send: (message: string) => boolean
  retry: (id: number) => boolean
  resend: (id: number) => boolean
  cancel: (id: number) => void
} | null>(null)

export function useAgentChat() {
  const chat = useContext(AgentChatContext)
  if (!chat) throw new Error('useAgentChat requires AgentChatProvider')
  return chat
}

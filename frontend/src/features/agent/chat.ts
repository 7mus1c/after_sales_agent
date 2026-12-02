import { createContext, useContext } from 'react'

export interface ChatEntry {
  id: number
  message: string
  reply?: string
  failed?: boolean
}

export const AgentChatContext = createContext<{
  entries: ChatEntry[]
  busy: boolean
  draft: string
  setDraft: (value: string) => void
  send: (message: string) => boolean
} | null>(null)

export function useAgentChat() {
  const chat = useContext(AgentChatContext)
  if (!chat) throw new Error('useAgentChat requires AgentChatProvider')
  return chat
}

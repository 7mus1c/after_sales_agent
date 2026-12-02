import { useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { errorMessage } from '../../shared/http'
import { useSession } from '../auth/session'
import { sendAgentMessage } from './api'
import { AgentChatContext } from './chat'
import type { ChatEntry } from './chat'

export function AgentChatProvider({ children }: { children: ReactNode }) {
  const { api } = useSession()
  const [entries, setEntries] = useState<ChatEntry[]>([])
  const [busy, setBusy] = useState(false)
  const [draft, setDraft] = useState('')
  const pending = useRef(false)
  const nextId = useRef(0)

  function send(message: string) {
    if (pending.current) return false
    pending.current = true
    setBusy(true)
    const id = nextId.current++
    setEntries((previous) => [...previous, { id, message }])

    function updateReply(reply: string, failed: boolean) {
      setEntries((previous) => previous.map((entry) => entry.id === id ? { ...entry, reply, failed } : entry))
    }

    void sendAgentMessage(api, message)
      .then((data) => updateReply(data.response, data.task_status === 'failed'))
      .catch((error: unknown) => updateReply(errorMessage(error), true))
      .finally(() => {
        pending.current = false
        setBusy(false)
      })

    return true
  }

  return (
    <AgentChatContext.Provider value={{ entries, busy, draft, setDraft, send }}>
      {children}
    </AgentChatContext.Provider>
  )
}

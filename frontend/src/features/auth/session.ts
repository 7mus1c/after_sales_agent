import { createContext, useContext } from 'react'
import type { AuthenticatedRequest } from '../../shared/http'

export const SessionContext = createContext<{
  token: string | null
  expired: boolean
  logIn: (token: string) => void
  logOut: () => void
  api: AuthenticatedRequest
  /** 供 SSE 等原生 fetch 调用方复用现有的 401 会话过期处理。 */
  onUnauthorized: () => void
} | null>(null)

export function useSession() {
  const session = useContext(SessionContext)
  if (!session) throw new Error('useSession requires SessionProvider')
  return session
}

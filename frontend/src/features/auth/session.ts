import { createContext, useContext } from 'react'
import type { AuthenticatedRequest } from '../../shared/http'

export const SessionContext = createContext<{
  token: string | null
  expired: boolean
  logIn: (token: string) => void
  logOut: () => void
  api: AuthenticatedRequest
} | null>(null)

export function useSession() {
  const session = useContext(SessionContext)
  if (!session) throw new Error('useSession requires SessionProvider')
  return session
}

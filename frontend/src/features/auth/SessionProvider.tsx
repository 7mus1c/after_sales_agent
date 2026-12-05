import { useCallback, useState } from 'react'
import type { ReactNode } from 'react'
import { ApiError, request } from '../../shared/http'
import type { AuthenticatedRequest } from '../../shared/http'
import { SessionContext } from './session'

const sessionKey = 'after-sales.session'

export function SessionProvider({ children }: { children: ReactNode }) {
  const [token, setToken] = useState(() => sessionStorage.getItem(sessionKey))
  const [expired, setExpired] = useState(false)

  function logIn(value: string) {
    sessionStorage.setItem(sessionKey, value)
    setExpired(false)
    setToken(value)
  }

  function logOut() {
    sessionStorage.removeItem(sessionKey)
    setExpired(false)
    setToken(null)
  }

  function expireIfCurrent(current: string | null) {
    if (current && sessionStorage.getItem(sessionKey) === current) {
      sessionStorage.removeItem(sessionKey)
      setExpired(true)
      setToken(null)
    }
  }

  const onUnauthorized = useCallback(() => expireIfCurrent(token), [token])

  const api = useCallback<AuthenticatedRequest>(async (path, options) => {
    try {
      return await request(path, { ...options, token: token ?? undefined })
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) expireIfCurrent(token)
      throw error
    }
  }, [token])

  return <SessionContext.Provider value={{ token, expired, logIn, logOut, api, onUnauthorized }}>{children}</SessionContext.Provider>
}

import { Navigate, Outlet, useLocation } from 'react-router'
import { useSession } from './session'

export function RequireSession() {
  const { token } = useSession()
  const { pathname, search } = useLocation()

  return token ? <Outlet /> : <Navigate to="/login" replace state={{ from: pathname + search }} />
}

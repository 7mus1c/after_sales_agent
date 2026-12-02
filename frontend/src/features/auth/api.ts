import { request } from '../../shared/http'

interface Credentials {
  tenant_code: string
  username: string
  password: string
}

export function signIn(credentials: Credentials) {
  return request<{ access_token: string }>('/auth/login', { method: 'POST', body: credentials })
}

import type { AuthenticatedRequest } from '../../shared/http'

export function sendAgentMessage(api: AuthenticatedRequest, message: string) {
  return api<{ response: string; task_status: string }>('/agent/chat', { method: 'POST', body: { message } })
}

import type { AuthenticatedRequest } from '../../shared/http'
import type { Priority, Ticket, TicketPage } from './types'

interface TicketFilters {
  page: number
  status: string
  priority: string
}

export function listTickets(api: AuthenticatedRequest, filters: TicketFilters, signal: AbortSignal) {
  const params = new URLSearchParams({ page: String(filters.page), page_size: '20' })
  if (filters.status) params.set('status', filters.status)
  if (filters.priority) params.set('priority', filters.priority)
  return api<TicketPage>(`/tickets?${params}`, { signal })
}

export function getTicket(api: AuthenticatedRequest, ticketId: string, signal: AbortSignal) {
  return api<Ticket>(`/tickets/${encodeURIComponent(ticketId)}`, { signal })
}

export function createTicket(
  api: AuthenticatedRequest,
  data: { title: string; description: string; priority: Priority },
  signal: AbortSignal,
) {
  return api<Ticket>('/tickets', { method: 'POST', body: data, signal })
}

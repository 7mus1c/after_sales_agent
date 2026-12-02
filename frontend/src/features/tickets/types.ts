export const statuses = { open: '待处理', in_progress: '处理中', resolved: '已解决', closed: '已关闭' }
export const priorities = { low: '低', medium: '普通', high: '高', urgent: '紧急' }

export type TicketStatus = keyof typeof statuses
export type Priority = keyof typeof priorities

export interface Ticket {
  id: string
  title: string
  description: string
  status: TicketStatus
  priority: Priority
  created_at: string
  updated_at: string
}

export interface TicketPage {
  items: Ticket[]
  total: number
  page: number
  page_size: number
}

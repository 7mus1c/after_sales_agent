import type { StatusTone } from '../afterSales/StatusChip'

/** 投诉等级，与后端 ComplaintLevel 一致。 */
export const complaintLevels: Record<string, string> = {
  low: '低',
  medium: '普通',
  high: '高',
  critical: '严重',
}

export const complaintLevelOrder: Record<string, number> = {
  low: 0,
  medium: 1,
  high: 2,
  critical: 3,
}

export const complaintLevelTone: Record<string, StatusTone> = {
  low: 'neutral',
  medium: 'info',
  high: 'warning',
  critical: 'danger',
}

/** 投诉状态，与后端 ComplaintStatus 一致。 */
export const complaintStatuses: Record<string, string> = {
  open: '待处理',
  assigned: '已分配',
  processing: '处理中',
  resolved: '已解决',
}

export const complaintStatusTone: Record<string, StatusTone> = {
  open: 'warning',
  assigned: 'info',
  processing: 'info',
  resolved: 'success',
}

/** 操作审计类型，与后端 ComplaintActionType 一致。 */
export const complaintActionTypes: Record<string, string> = {
  created: '创建投诉',
  escalated: '升级投诉',
  assigned: '分配处理人',
  status_changed: '状态变更',
}

export type ComplaintLevel = 'low' | 'medium' | 'high' | 'critical'

export interface Complaint {
  id: string
  order_id: string | null
  ticket_id: string | null
  created_by: string
  assignee_id: string | null
  title: string
  description: string
  level: string
  status: string
  escalation_reason: string | null
  created_at: string
  updated_at: string
}

export interface ComplaintAction {
  id: string
  action_type: string
  actor_id: string
  reason: string | null
  from_level: string | null
  to_level: string | null
  detail: Record<string, unknown> | null
  created_at: string
}

export interface ComplaintCreateInput {
  title: string
  description: string
  level: ComplaintLevel
  order_id?: string
  ticket_id?: string
}

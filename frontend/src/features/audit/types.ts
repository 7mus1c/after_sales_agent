import type { StatusTone } from '../afterSales/StatusChip'

export type AuditResult = 'success' | 'failure' | 'denied'

/** 与后端 AuditLogResponse 保持一致；页面不渲染 before/after 快照原文。 */
export type AuditLog = {
  id: string
  tenant_id: string
  actor_id: string | null
  action: string
  resource_type: string
  resource_id: string | null
  run_id: string | null
  result: AuditResult
  before_snapshot: Record<string, unknown> | null
  after_snapshot: Record<string, unknown> | null
  metadata: Record<string, unknown> | null
  created_at: string
}

export type AuditLogPage = {
  items: AuditLog[]
  total: number
  page: number
  page_size: number
}

/** 操作类型的中文说明；未登记的动作直接展示原始编码，避免信息丢失。 */
export const auditActionLabels: Record<string, string> = {
  'refund.created': '创建退款申请',
  'refund.cancelled': '取消退款',
  'refund.succeeded': '退款出款成功',
  'refund.failed': '退款出款失败',
  'refund.unknown': '退款结果未知',
  'refund.reconciled': '退款对账完成',
  'approval.requested': '发起审批',
  'approval.approved': '审批通过',
  'approval.rejected': '审批拒绝',
  'approval.cancelled': '审批撤销',
  'approval.expired': '审批过期',
  'ticket.created': '创建工单',
  'ticket.updated': '更新工单',
  'ticket.assigned': '分配处理人',
  'ticket.status_changed': '工单状态变更',
  'ticket.deleted': '删除工单',
  'tool.executed': '工具执行',
}

export const auditResourceLabels: Record<string, string> = {
  refund: '退款',
  approval: '审批',
  ticket: '工单',
  tool_execution: '工具执行',
}

export const auditResultLabels: Record<string, string> = {
  success: '成功',
  failure: '失败',
  denied: '拒绝',
}

export const auditResultTone: Record<string, StatusTone> = {
  success: 'success',
  failure: 'danger',
  denied: 'warning',
}

/** 业务对象类型筛选下拉项。 */
export const auditResourceTypes = ['refund', 'approval', 'ticket', 'tool_execution'] as const

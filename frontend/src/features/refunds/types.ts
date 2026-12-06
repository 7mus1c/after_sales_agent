import type { StatusTone } from '../afterSales/StatusChip'

/** 退款状态文案，与后端 RefundStatus 一一对应。 */
export const refundStatuses: Record<string, string> = {
  pending: '待处理',
  awaiting_approval: '等待审批',
  processing: '处理中',
  succeeded: '已退款',
  failed: '失败',
  unknown: '结果未知',
  cancelled: '已取消',
}

export const refundStatusTone: Record<string, StatusTone> = {
  pending: 'neutral',
  awaiting_approval: 'warning',
  processing: 'info',
  succeeded: 'success',
  failed: 'danger',
  unknown: 'warning',
  cancelled: 'neutral',
}

/** 状态语义说明：创建退款成功不等于已退款。 */
export const refundStatusNotes: Record<string, string> = {
  pending: '退款单已创建，尚未进入审批。',
  awaiting_approval: '等待人工审批，尚未实际退款；审批通过后由后台异步执行。',
  processing: '已提交外部支付通道，正在处理中。',
  succeeded: '退款已完成，最终状态以服务端记录为准。',
  failed: '退款失败，请查看失败信息。',
  unknown: '外部支付结果未知，需要人工对账后才能确定最终状态。',
  cancelled: '退款已取消。',
}

export interface Refund {
  id: string
  order_id: string
  /** Decimal 字符串，前端不做浮点计算。 */
  amount: string
  currency: string
  reason: string
  status: string
  version: number
  approval_id: string | null
  external_operation_id: string | null
  failure_code: string | null
  last_error: string | null
  refunded_at: string | null
  created_at: string
  updated_at: string
}

export interface RefundCreateInput {
  order_id: string
  amount: string
  reason: string
}

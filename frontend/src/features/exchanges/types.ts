import type { StatusTone } from '../afterSales/StatusChip'

/** 换货状态文案，与后端 ExchangeStatus 一一对应。 */
export const exchangeStatuses: Record<string, string> = {
  pending: '待处理',
  awaiting_approval: '等待审批',
  reserved: '已预留库存',
  processing: '处理中',
  succeeded: '已完成',
  failed: '失败',
  unknown: '结果未知',
  cancelled: '已取消',
}

export const exchangeStatusTone: Record<string, StatusTone> = {
  pending: 'neutral',
  awaiting_approval: 'warning',
  reserved: 'info',
  processing: 'info',
  succeeded: 'success',
  failed: 'danger',
  unknown: 'warning',
  cancelled: 'neutral',
}

export const exchangeStatusNotes: Record<string, string> = {
  pending: '换货单已创建，等待后续处理。',
  awaiting_approval: '等待人工审批，尚未预留库存；审批通过后由售后 Worker 执行。',
  reserved: '目标商品库存已预留，等待继续处理。',
  processing: '换货处理中。',
  succeeded: '换货已完成，最终状态以服务端记录为准。',
  failed: '换货失败，请查看错误信息。',
  unknown: '外部执行结果未知，需要人工核对后才能确定最终状态。',
  cancelled: '换货已取消。',
}

export interface Exchange {
  id: string
  order_id: string
  original_product_id: string
  original_sku: string
  target_product_id: string
  target_sku: string
  quantity: number
  status: string
  version: number
  inventory_reservation_id: string | null
  approval_id: string | null
  last_error: string | null
  created_at: string
  updated_at: string
}

export interface ExchangeCreateInput {
  order_id: string
  sku: string
  target_product_id: string
  target_sku: string
  quantity: number
  reason: string
}

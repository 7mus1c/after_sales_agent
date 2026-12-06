import { ApiError } from '../../shared/http'
import type { ApprovalResponse, ApprovalStatus } from './api'

/** 审批单状态文案，与后端 ApprovalStatus 一一对应。 */
export const APPROVAL_STATUS_LABEL: Record<ApprovalStatus, string> = {
  pending: '待审批',
  approved: '已批准',
  rejected: '已拒绝',
  expired: '已过期',
  cancelled: '已撤销',
}

/** 状态筛选下拉的选项；默认「待审批」，全部用 all 表示不传 status。 */
export type ApprovalStatusFilter = ApprovalStatus | 'all'

export const APPROVAL_STATUS_FILTERS: { value: ApprovalStatusFilter; label: string }[] = [
  { value: 'pending', label: '待审批' },
  { value: 'approved', label: '已批准' },
  { value: 'rejected', label: '已拒绝' },
  { value: 'expired', label: '已过期' },
  { value: 'cancelled', label: '已撤销' },
  { value: 'all', label: '全部' },
]

export function isApprovalStatus(value: string | null): value is ApprovalStatus {
  return value !== null && Object.hasOwn(APPROVAL_STATUS_LABEL, value)
}

/** URL 上的筛选值：未知值回落到默认的「待审批」，与列表默认优先展示 PENDING 一致。 */
export function parseApprovalStatusFilter(value: string | null): ApprovalStatusFilter {
  if (value === 'all') return 'all'
  return isApprovalStatus(value) ? value : 'pending'
}

/** 只有 PENDING 允许决策；其他状态一律只读。 */
export function canDecide(status: ApprovalStatus): boolean {
  return status === 'pending'
}

const dateFormat = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'short' })

export function formatApprovalTime(value: string | null): string {
  if (!value) return '—'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : dateFormat.format(date)
}

/**
 * 参数快照的可读展示：只做 JSON 序列化后作为纯文本渲染，
 * 不解析 HTML、也不修改原始对象。
 */
export function formatPayloadSnapshot(snapshot: Record<string, unknown>): string {
  try {
    return JSON.stringify(snapshot, null, 2)
  } catch {
    return String(snapshot)
  }
}

export type ApprovalErrorKind = 'forbidden' | 'notfound' | 'other'

/** 403/404 需要专门的页面提示，其他错误按网络/服务异常处理。 */
export function approvalErrorKind(error: unknown): ApprovalErrorKind {
  if (error instanceof ApiError) {
    if (error.status === 403) return 'forbidden'
    if (error.status === 404) return 'notfound'
  }
  return 'other'
}

/** 业务类型文案；后端当前只支持 refund、exchange。 */
export const BUSINESS_TYPE_LABEL: Record<string, string> = {
  refund: '退款',
  exchange: '换货',
}

export function businessTypeLabel(value: string | null): string {
  if (!value) return '未知业务'
  return BUSINESS_TYPE_LABEL[value] ?? value
}

/**
 * 是否属于 Agent Run 工具审批。
 * 判断依据是 run_id：业务审批的 run_id 恒为 null，不能把业务审批当成 Run 审批展示。
 */
export function isAgentRunApproval(approval: Pick<ApprovalResponse, 'run_id'>): boolean {
  return approval.run_id !== null
}

/** 业务审批对应的业务详情入口；工具审批或不支持的业务类型返回 null。 */
export function businessDetailPath(
  approval: Pick<ApprovalResponse, 'business_type' | 'business_id'>,
): string | null {
  if (!approval.business_id) return null
  if (approval.business_type === 'refund') {
    return `/refunds/${encodeURIComponent(approval.business_id)}`
  }
  if (approval.business_type === 'exchange') {
    return `/exchanges/${encodeURIComponent(approval.business_id)}`
  }
  return null
}

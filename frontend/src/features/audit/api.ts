import type { AuthenticatedRequest } from '../../shared/http'
import type { AuditLogPage } from './types'

export type AuditFilters = {
  page: number
  pageSize: number
  action?: string
  actorId?: string
  resourceType?: string
  resourceId?: string
  runId?: string
  startTime?: string
  endTime?: string
}

/**
 * GET /api/v1/audit-logs。
 * 租户由后端从登录态推导，前端不传 tenant_id，避免出现越权参数。
 */
export function listAuditLogs(
  api: AuthenticatedRequest,
  filters: AuditFilters,
  signal: AbortSignal,
) {
  const params = new URLSearchParams({
    page: String(filters.page),
    page_size: String(filters.pageSize),
  })
  const optional: Array<[string, string | undefined]> = [
    ['action', filters.action],
    ['actor_id', filters.actorId],
    ['resource_type', filters.resourceType],
    ['resource_id', filters.resourceId],
    ['run_id', filters.runId],
    ['start_time', filters.startTime],
    ['end_time', filters.endTime],
  ]
  // 空字符串不进入查询串，交给后端按「未过滤」处理。
  for (const [key, value] of optional) {
    if (value) params.set(key, value)
  }
  return api<AuditLogPage>(`/audit-logs?${params}`, { signal })
}

import type { AuthenticatedRequest } from '../../shared/http'
import type { Refund, RefundCreateInput } from './types'

/**
 * POST /api/v1/refunds。
 * Idempotency-Key 由调用方生成并保持稳定，重复提交只创建一张退款单。
 */
export function createRefund(
  api: AuthenticatedRequest,
  data: RefundCreateInput,
  idempotencyKey: string,
  signal: AbortSignal,
) {
  return api<Refund>('/refunds', {
    method: 'POST',
    body: data,
    headers: { 'Idempotency-Key': idempotencyKey },
    signal,
  })
}

/** GET /api/v1/refunds：后端返回数组，没有 total 字段。 */
export function listRefunds(
  api: AuthenticatedRequest,
  filters: { page: number; pageSize: number },
  signal: AbortSignal,
) {
  const params = new URLSearchParams({
    page: String(filters.page),
    page_size: String(filters.pageSize),
  })
  return api<Refund[]>(`/refunds?${params}`, { signal })
}

/** GET /api/v1/refunds/{refund_id}。 */
export function getRefund(api: AuthenticatedRequest, refundId: string, signal: AbortSignal) {
  return api<Refund>(`/refunds/${encodeURIComponent(refundId)}`, { signal })
}

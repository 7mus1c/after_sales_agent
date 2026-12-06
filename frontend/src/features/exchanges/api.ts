import type { AuthenticatedRequest } from '../../shared/http'
import type { Exchange, ExchangeCreateInput } from './types'

/**
 * POST /api/v1/exchanges。
 * 后端没有换货列表接口，创建成功后只能通过详情接口查询。
 */
export function createExchange(
  api: AuthenticatedRequest,
  data: ExchangeCreateInput,
  idempotencyKey: string,
  signal: AbortSignal,
) {
  return api<Exchange>('/exchanges', {
    method: 'POST',
    body: data,
    headers: { 'Idempotency-Key': idempotencyKey },
    signal,
  })
}

/** GET /api/v1/exchanges/{exchange_id}。 */
export function getExchange(api: AuthenticatedRequest, exchangeId: string, signal: AbortSignal) {
  return api<Exchange>(`/exchanges/${encodeURIComponent(exchangeId)}`, { signal })
}

import type { AuthenticatedRequest } from '../../shared/http'
import type { Logistics, Order, OrderPage } from './types'

/** GET /api/v1/orders：分页查询当前用户可见的订单。 */
export function listOrders(
  api: AuthenticatedRequest,
  filters: { page: number; pageSize: number },
  signal: AbortSignal,
) {
  const params = new URLSearchParams({
    page: String(filters.page),
    page_size: String(filters.pageSize),
  })
  return api<OrderPage>(`/orders?${params}`, { signal })
}

/** GET /api/v1/orders/{order_id}。 */
export function getOrder(api: AuthenticatedRequest, orderId: string, signal: AbortSignal) {
  return api<Order>(`/orders/${encodeURIComponent(orderId)}`, { signal })
}

/** GET /api/v1/orders/{order_id}/logistics：供应商不可用时后端返回 502。 */
export function getOrderLogistics(
  api: AuthenticatedRequest,
  orderId: string,
  signal: AbortSignal,
) {
  return api<Logistics>(`/orders/${encodeURIComponent(orderId)}/logistics`, { signal })
}

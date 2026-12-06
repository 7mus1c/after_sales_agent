import { useCallback } from 'react'
import { Link, useSearchParams } from 'react-router'
import { useSession } from '../auth/session'
import { LoadError } from '../../shared/LoadError'
import { useApiData } from '../../shared/useApiData'
import { formatDateTime } from '../../shared/formatDate'
import { formatAmount } from '../../shared/money'
import { listOrders } from './api'
import { orderStatuses } from './types'
import { StatusChip } from '../afterSales/StatusChip'
import type { StatusTone } from '../afterSales/StatusChip'

const PAGE_SIZE = 20

const ORDER_STATUS_TONE: Record<string, StatusTone> = {
  paid: 'info',
  shipped: 'info',
  delivered: 'success',
  completed: 'success',
  cancelled: 'neutral',
}

export function OrderListPage() {
  const { api } = useSession()
  const [searchParams, setSearchParams] = useSearchParams()
  const requestedPage = Number(searchParams.get('page'))
  const page = Number.isSafeInteger(requestedPage) && requestedPage > 0 ? requestedPage : 1

  const load = useCallback(
    (signal: AbortSignal) => listOrders(api, { page, pageSize: PAGE_SIZE }, signal),
    [api, page],
  )
  const { data, error, reload } = useApiData(load)

  function setPage(nextPage: number) {
    const next = new URLSearchParams(searchParams)
    if (nextPage === 1) next.delete('page')
    else next.set('page', String(nextPage))
    setSearchParams(next)
  }

  const lastPage = data ? Math.max(1, Math.ceil(data.total / data.page_size)) : 1

  return (
    <>
      <header className="page-heading">
        <div>
          <h1>订单管理</h1>
          <p className="muted">查看订单金额、退款金额与商品明细。</p>
        </div>
        <button className="refresh" onClick={reload}>刷新</button>
      </header>
      {error ? (
        <LoadError message={error} reload={reload} />
      ) : !data ? (
        <p className="panel empty muted" role="status">正在加载订单…</p>
      ) : (
        <section className="panel" aria-label="订单列表" data-testid="order-list">
          {data.items.length > 0 ? (
            <div className="table-scroll">
              <table>
                <thead>
                  <tr>
                    <th scope="col">订单号</th>
                    <th scope="col">状态</th>
                    <th scope="col">订单金额</th>
                    <th scope="col">已退款</th>
                    <th scope="col">支付时间</th>
                  </tr>
                </thead>
                <tbody>
                  {data.items.map((order) => (
                    <tr key={order.id} data-testid={`order-row-${order.id}`}>
                      <td>
                        <Link className="ticket-link" to={`/orders/${order.id}`}>
                          {order.order_no}
                        </Link>
                      </td>
                      <td>
                        <StatusChip
                          label={orderStatuses[order.status] ?? order.status}
                          tone={ORDER_STATUS_TONE[order.status] ?? 'neutral'}
                        />
                      </td>
                      <td>{formatAmount(order.total_amount, order.currency)}</td>
                      <td>{formatAmount(order.refunded_amount, order.currency)}</td>
                      <td className="muted">{formatDateTime(order.paid_at)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <p className="empty muted" data-testid="order-empty">暂无订单。</p>
          )}
          <footer className="pagination">
            <span>共 {data.total} 条</span>
            <div>
              <button disabled={page <= 1} onClick={() => setPage(page - 1)} data-testid="order-prev">
                上一页
              </button>
              <span>第 {page} / {lastPage} 页</span>
              <button
                disabled={page >= lastPage}
                onClick={() => setPage(page + 1)}
                data-testid="order-next"
              >
                下一页
              </button>
            </div>
          </footer>
        </section>
      )}
    </>
  )
}

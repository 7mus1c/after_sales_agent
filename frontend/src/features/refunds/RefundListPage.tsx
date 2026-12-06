import { useCallback } from 'react'
import { Link, useSearchParams } from 'react-router'
import { useSession } from '../auth/session'
import { LoadError } from '../../shared/LoadError'
import { useApiData } from '../../shared/useApiData'
import { formatDateTime } from '../../shared/formatDate'
import { formatAmount } from '../../shared/money'
import { listRefunds } from './api'
import { refundStatusTone, refundStatuses } from './types'
import { StatusChip } from '../afterSales/StatusChip'
import '../afterSales/afterSales.css'

const PAGE_SIZE = 20

export function RefundListPage() {
  const { api } = useSession()
  const [searchParams, setSearchParams] = useSearchParams()
  const requestedPage = Number(searchParams.get('page'))
  const page = Number.isSafeInteger(requestedPage) && requestedPage > 0 ? requestedPage : 1

  const load = useCallback(
    (signal: AbortSignal) => listRefunds(api, { page, pageSize: PAGE_SIZE }, signal),
    [api, page],
  )
  const { data, error, reload } = useApiData(load)

  function setPage(nextPage: number) {
    const next = new URLSearchParams(searchParams)
    if (nextPage === 1) next.delete('page')
    else next.set('page', String(nextPage))
    setSearchParams(next)
  }

  return (
    <>
      <header className="page-heading">
        <div>
          <h1>退款管理</h1>
          <p className="muted">退款申请创建后进入等待审批，审批通过后才由后台执行实际退款。</p>
        </div>
        <div className="inline-links">
          <button className="refresh" onClick={reload}>刷新</button>
          <Link className="button primary" to="/refunds/new">＋ 申请退款</Link>
        </div>
      </header>
      {error ? (
        <LoadError message={error} reload={reload} />
      ) : !data ? (
        <p className="panel empty muted" role="status">正在加载退款单…</p>
      ) : (
        <section className="panel" aria-label="退款列表" data-testid="refund-list">
          {data.length > 0 ? (
            <div className="table-scroll">
              <table>
                <thead>
                  <tr>
                    <th scope="col">退款单</th>
                    <th scope="col">关联订单</th>
                    <th scope="col">金额</th>
                    <th scope="col">状态</th>
                    <th scope="col">审批单</th>
                    <th scope="col">申请时间</th>
                  </tr>
                </thead>
                <tbody>
                  {data.map((refund) => (
                    <tr key={refund.id} data-testid={`refund-row-${refund.id}`}>
                      <td>
                        <Link className="ticket-link mono" to={`/refunds/${refund.id}`}>
                          {refund.id}
                        </Link>
                      </td>
                      <td>
                        <Link className="ticket-link" to={`/orders/${refund.order_id}`}>
                          查看订单
                        </Link>
                      </td>
                      <td>{formatAmount(refund.amount, refund.currency)}</td>
                      <td>
                        <StatusChip
                          label={refundStatuses[refund.status] ?? refund.status}
                          tone={refundStatusTone[refund.status] ?? 'neutral'}
                        />
                        {refund.status === 'awaiting_approval' && (
                          <span className="field-hint"> 尚未实际退款</span>
                        )}
                      </td>
                      <td>
                        {refund.approval_id ? (
                          <Link
                            className="ticket-link"
                            to={`/approvals?approval_id=${encodeURIComponent(refund.approval_id)}`}
                          >
                            查看审批
                          </Link>
                        ) : (
                          <span className="muted">—</span>
                        )}
                      </td>
                      <td className="muted">{formatDateTime(refund.created_at)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <p className="empty muted" data-testid="refund-empty">暂无退款单。</p>
          )}
          <footer className="pagination">
            <span>每页 {PAGE_SIZE} 条</span>
            <div>
              <button disabled={page <= 1} onClick={() => setPage(page - 1)} data-testid="refund-prev">
                上一页
              </button>
              <span>第 {page} 页</span>
              <button
                disabled={data.length < PAGE_SIZE}
                onClick={() => setPage(page + 1)}
                data-testid="refund-next"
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

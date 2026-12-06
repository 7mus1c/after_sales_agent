import { useCallback } from 'react'
import { Link, useParams } from 'react-router'
import { useSession } from '../auth/session'
import { LoadError } from '../../shared/LoadError'
import { useApiData } from '../../shared/useApiData'
import { formatDateTime } from '../../shared/formatDate'
import { formatAmount } from '../../shared/money'
import { getRefund } from './api'
import { refundStatusNotes, refundStatusTone, refundStatuses } from './types'
import { StatusChip } from '../afterSales/StatusChip'
import '../afterSales/afterSales.css'

export function RefundDetailPage() {
  const { api } = useSession()
  const refundId = useParams().refundId ?? ''
  const load = useCallback(
    (signal: AbortSignal) => getRefund(api, refundId, signal),
    [api, refundId],
  )
  const { data: refund, error, reload } = useApiData(load)

  return (
    <>
      <Link className="back" to="/refunds">← 退款列表</Link>
      {error ? (
        <LoadError message={error} reload={reload} />
      ) : !refund ? (
        <p className="panel empty muted" role="status">正在加载退款单…</p>
      ) : (
        <>
          <header className="page-heading">
            <div>
              <h1>退款单</h1>
              <p className="muted mono">{refund.id}</p>
            </div>
            <StatusChip
              label={refundStatuses[refund.status] ?? refund.status}
              tone={refundStatusTone[refund.status] ?? 'neutral'}
              testId="refund-status"
            />
          </header>

          <article className="panel detail-panel" data-testid="refund-detail">
            <p
              className={refund.status === 'failed' ? 'notice notice-error' : 'notice notice-warn'}
              data-testid="refund-status-note"
            >
              {refundStatusNotes[refund.status] ?? '状态以服务端记录为准。'}
            </p>

            <dl className="detail-meta">
              <div><dt>退款金额</dt><dd>{formatAmount(refund.amount, refund.currency)}</dd></div>
              <div><dt>币种</dt><dd>{refund.currency}</dd></div>
              <div><dt>业务版本</dt><dd>{refund.version}</dd></div>
              <div>
                <dt>关联订单</dt>
                <dd><Link to={`/orders/${refund.order_id}`}>查看订单</Link></dd>
              </div>
              <div>
                <dt>关联审批</dt>
                <dd>
                  {refund.approval_id ? (
                    <Link to={`/approvals?approval_id=${encodeURIComponent(refund.approval_id)}`}>
                      查看审批单
                    </Link>
                  ) : '—'}
                </dd>
              </div>
              <div><dt>外部操作 ID</dt><dd className="mono">{refund.external_operation_id ?? '—'}</dd></div>
              <div><dt>退款完成时间</dt><dd>{formatDateTime(refund.refunded_at)}</dd></div>
              <div><dt>创建时间</dt><dd>{formatDateTime(refund.created_at)}</dd></div>
              <div><dt>更新时间</dt><dd>{formatDateTime(refund.updated_at)}</dd></div>
            </dl>

            {(refund.failure_code || refund.last_error) && (
              <section className="detail-block" data-testid="refund-failure">
                <h2>失败信息</h2>
                {refund.failure_code && (
                  <p>失败代码：<span className="mono">{refund.failure_code}</span></p>
                )}
                {refund.last_error && <p className="prewrap">{refund.last_error}</p>}
              </section>
            )}

            <section className="detail-block">
              <h2>退款原因</h2>
              <p className="prewrap">{refund.reason}</p>
            </section>

            <div className="actions">
              <button onClick={reload}>刷新状态</button>
            </div>
          </article>
        </>
      )}
    </>
  )
}

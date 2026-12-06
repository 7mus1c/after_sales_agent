import { useCallback } from 'react'
import { Link, useParams } from 'react-router'
import { useSession } from '../auth/session'
import { LoadError } from '../../shared/LoadError'
import { useApiData } from '../../shared/useApiData'
import { formatDateTime } from '../../shared/formatDate'
import { getExchange } from './api'
import { exchangeStatusNotes, exchangeStatusTone, exchangeStatuses } from './types'
import { StatusChip } from '../afterSales/StatusChip'
import '../afterSales/afterSales.css'

export function ExchangeDetailPage() {
  const { api } = useSession()
  const exchangeId = useParams().exchangeId ?? ''
  const load = useCallback(
    (signal: AbortSignal) => getExchange(api, exchangeId, signal),
    [api, exchangeId],
  )
  const { data: exchange, error, reload } = useApiData(load)

  return (
    <>
      <Link className="back" to="/exchanges">← 换货管理</Link>
      {error ? (
        <LoadError message={error} reload={reload} />
      ) : !exchange ? (
        <p className="panel empty muted" role="status">正在加载换货单…</p>
      ) : (
        <>
          <header className="page-heading">
            <div>
              <h1>换货单</h1>
              <p className="muted mono">{exchange.id}</p>
            </div>
            <StatusChip
              label={exchangeStatuses[exchange.status] ?? exchange.status}
              tone={exchangeStatusTone[exchange.status] ?? 'neutral'}
              testId="exchange-status"
            />
          </header>

          <article className="panel detail-panel" data-testid="exchange-detail">
            <p className="notice notice-warn" data-testid="exchange-status-note">
              {exchangeStatusNotes[exchange.status] ?? '状态以服务端记录为准。'}
            </p>

            <dl className="detail-meta">
              <div><dt>原商品编号</dt><dd className="mono">{exchange.original_product_id}</dd></div>
              <div><dt>原商品 SKU</dt><dd className="mono">{exchange.original_sku}</dd></div>
              <div><dt>目标商品编号</dt><dd className="mono">{exchange.target_product_id}</dd></div>
              <div><dt>目标商品 SKU</dt><dd className="mono">{exchange.target_sku}</dd></div>
              <div><dt>换货数量</dt><dd>{exchange.quantity}</dd></div>
              <div><dt>业务版本</dt><dd>{exchange.version}</dd></div>
              <div>
                <dt>关联订单</dt>
                <dd><Link to={`/orders/${exchange.order_id}`}>查看订单</Link></dd>
              </div>
              <div>
                <dt>关联审批</dt>
                <dd>
                  {exchange.approval_id ? (
                    <Link to={`/approvals?approval_id=${encodeURIComponent(exchange.approval_id)}`}>
                      查看审批单
                    </Link>
                  ) : '—'}
                </dd>
              </div>
              <div>
                <dt>库存预留状态</dt>
                <dd>
                  <StatusChip
                    label={exchange.inventory_reservation_id ? '已预留' : '未预留'}
                    tone={exchange.inventory_reservation_id ? 'success' : 'warning'}
                    testId="exchange-inventory"
                  />
                </dd>
              </div>
              <div>
                <dt>库存预留 ID</dt>
                <dd className="mono">{exchange.inventory_reservation_id ?? '—'}</dd>
              </div>
              <div><dt>创建时间</dt><dd>{formatDateTime(exchange.created_at)}</dd></div>
              <div><dt>更新时间</dt><dd>{formatDateTime(exchange.updated_at)}</dd></div>
            </dl>

            {exchange.last_error && (
              <section className="detail-block" data-testid="exchange-error-info">
                <h2>错误信息</h2>
                <p className="prewrap">{exchange.last_error}</p>
              </section>
            )}

            <div className="actions">
              <button onClick={reload}>刷新状态</button>
            </div>
          </article>
        </>
      )}
    </>
  )
}

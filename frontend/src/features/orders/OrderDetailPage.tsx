import { useCallback } from 'react'
import { Link, useParams } from 'react-router'
import { useSession } from '../auth/session'
import { LoadError } from '../../shared/LoadError'
import { useApiData } from '../../shared/useApiData'
import { formatDateTime } from '../../shared/formatDate'
import { formatAmount } from '../../shared/money'
import { getOrder, getOrderLogistics } from './api'
import { logisticsStatuses, orderStatuses } from './types'
import { StatusChip } from '../afterSales/StatusChip'
import type { StatusTone } from '../afterSales/StatusChip'
import '../afterSales/afterSales.css'

const ORDER_STATUS_TONE: Record<string, StatusTone> = {
  paid: 'info',
  shipped: 'info',
  delivered: 'success',
  completed: 'success',
  cancelled: 'neutral',
}

const LOGISTICS_STATUS_TONE: Record<string, StatusTone> = {
  created: 'neutral',
  picked_up: 'info',
  in_transit: 'info',
  out_for_delivery: 'info',
  delivered: 'success',
  exception: 'danger',
  returned: 'warning',
  unknown: 'warning',
}

export function OrderDetailPage() {
  const { api } = useSession()
  const orderId = useParams().orderId ?? ''

  const loadOrder = useCallback(
    (signal: AbortSignal) => getOrder(api, orderId, signal),
    [api, orderId],
  )
  const loadLogistics = useCallback(
    (signal: AbortSignal) => getOrderLogistics(api, orderId, signal),
    [api, orderId],
  )
  const { data: order, error, reload } = useApiData(loadOrder)
  const {
    data: logistics,
    error: logisticsError,
    reload: reloadLogistics,
  } = useApiData(loadLogistics)

  return (
    <>
      <Link className="back" to="/orders">← 订单列表</Link>
      {error ? (
        <LoadError message={error} reload={reload} />
      ) : !order ? (
        <p className="panel empty muted" role="status">正在加载订单…</p>
      ) : (
        <>
          <header className="page-heading">
            <h1>{order.order_no}</h1>
            <StatusChip
              label={orderStatuses[order.status] ?? order.status}
              tone={ORDER_STATUS_TONE[order.status] ?? 'neutral'}
              testId="order-status"
            />
          </header>

          <article className="panel detail-panel" data-testid="order-detail">
            <dl className="detail-meta">
              <div><dt>订单金额</dt><dd>{formatAmount(order.total_amount, order.currency)}</dd></div>
              <div><dt>已退款金额</dt><dd>{formatAmount(order.refunded_amount, order.currency)}</dd></div>
              <div><dt>币种</dt><dd>{order.currency}</dd></div>
              <div><dt>支付时间</dt><dd>{formatDateTime(order.paid_at)}</dd></div>
              <div><dt>创建时间</dt><dd>{formatDateTime(order.created_at)}</dd></div>
              <div><dt>订单编号</dt><dd className="mono">{order.id}</dd></div>
            </dl>

            <section className="detail-block">
              <h2>商品明细</h2>
              {order.items.length > 0 ? (
                <div className="table-scroll">
                  <table>
                    <thead>
                      <tr>
                        <th scope="col">商品</th>
                        <th scope="col">SKU</th>
                        <th scope="col">数量</th>
                        <th scope="col">单价</th>
                      </tr>
                    </thead>
                    <tbody>
                      {order.items.map((item) => (
                        <tr key={item.id}>
                          <td>{item.name}</td>
                          <td className="mono">{item.sku}</td>
                          <td>{item.quantity}</td>
                          <td>{formatAmount(item.unit_price, order.currency)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : (
                <p className="muted">该订单没有商品明细。</p>
              )}
            </section>

            <section className="detail-block">
              <h2>售后申请</h2>
              <div className="inline-links">
                <Link
                  className="button"
                  to={`/refunds/new?order_id=${encodeURIComponent(order.id)}`}
                >
                  申请退款
                </Link>
                <Link
                  className="button"
                  to={`/exchanges/new?order_id=${encodeURIComponent(order.id)}`}
                >
                  申请换货
                </Link>
                <Link
                  className="button"
                  to={`/complaints/new?order_id=${encodeURIComponent(order.id)}`}
                >
                  发起投诉
                </Link>
              </div>
            </section>

            <section className="detail-block" aria-label="物流信息">
              <h2>物流信息</h2>
              {logisticsError ? (
                <div className="notice notice-error" data-testid="logistics-error">
                  <p role="alert">物流信息加载失败：{logisticsError}</p>
                  <button onClick={reloadLogistics}>重试</button>
                </div>
              ) : !logistics ? (
                <p className="muted" role="status">正在加载物流信息…</p>
              ) : (
                <div data-testid="logistics-detail">
                  <dl className="detail-meta">
                    <div><dt>承运商</dt><dd>{logistics.carrier || '—'}</dd></div>
                    <div><dt>运单号</dt><dd className="mono">{logistics.tracking_no ?? '—'}</dd></div>
                    <div>
                      <dt>当前物流状态</dt>
                      <dd>
                        <StatusChip
                          label={logisticsStatuses[logistics.status] ?? logistics.status}
                          tone={LOGISTICS_STATUS_TONE[logistics.status] ?? 'neutral'}
                          testId="logistics-status"
                        />
                      </dd>
                    </div>
                    <div>
                      <dt>原始物流状态</dt>
                      <dd className="mono">{logistics.raw_status ?? '—'}</dd>
                    </div>
                    <div>
                      <dt>状态是否识别</dt>
                      <dd>
                        <StatusChip
                          label={logistics.status_recognized ? '已识别' : '未识别'}
                          tone={logistics.status_recognized ? 'success' : 'warning'}
                          testId="logistics-recognized"
                        />
                      </dd>
                    </div>
                  </dl>
                  <h2>物流轨迹</h2>
                  {logistics.events.length > 0 ? (
                    <ol className="timeline" data-testid="logistics-events">
                      {logistics.events.map((event, index) => (
                        <li key={`${event.at ?? 'event'}-${index}`}>
                          <strong>
                            {logisticsStatuses[event.status ?? ''] ?? event.status ?? '状态更新'}
                          </strong>
                          <span className="timeline-time">{formatDateTime(event.at)}</span>
                        </li>
                      ))}
                    </ol>
                  ) : (
                    <p className="muted" data-testid="logistics-empty">暂无物流轨迹。</p>
                  )}
                </div>
              )}
            </section>
          </article>
        </>
      )}
    </>
  )
}

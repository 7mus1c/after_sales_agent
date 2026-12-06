import { useCallback, useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router'
import { useSession } from '../auth/session'
import { ApiError, errorMessage } from '../../shared/http'
import { LoadError } from '../../shared/LoadError'
import { useApiData } from '../../shared/useApiData'
import { formatAmount, isPositiveAmountInput } from '../../shared/money'
import { newIdempotencyKey } from '../../shared/idempotency'
import { listOrders } from '../orders/api'
import { createRefund } from './api'
import '../afterSales/afterSales.css'

const ORDER_OPTIONS_PAGE_SIZE = 100

export function NewRefundPage() {
  const { api } = useSession()
  const navigate = useNavigate()
  const [searchParams] = useSearchParams()
  const [orderId, setOrderId] = useState(searchParams.get('order_id') ?? '')
  const [amount, setAmount] = useState('')
  const [reason, setReason] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  // 同一表单复用同一个幂等键：网络超时后重试不会重复创建退款单。
  const [idempotencyKey] = useState(() => newIdempotencyKey())
  const submission = useRef<AbortController | null>(null)
  useEffect(() => () => submission.current?.abort(), [])

  const loadOrders = useCallback(
    (signal: AbortSignal) =>
      listOrders(api, { page: 1, pageSize: ORDER_OPTIONS_PAGE_SIZE }, signal),
    [api],
  )
  const { data: orders, error: ordersError, reload } = useApiData(loadOrders)
  const selectedOrder = orders?.items.find((order) => order.id === orderId)

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    // 提交互斥：请求进行中直接忽略后续点击。
    if (submission.current) return
    if (!orderId) {
      setError('请选择要退款的订单。')
      return
    }
    const trimmedAmount = amount.trim()
    if (!isPositiveAmountInput(trimmedAmount)) {
      setError('请输入大于 0 且最多两位小数的退款金额。')
      return
    }
    const trimmedReason = reason.trim()
    if (!trimmedReason) {
      setError('请填写退款原因。')
      return
    }

    const controller = new AbortController()
    submission.current = controller
    setError('')
    setBusy(true)
    try {
      const refund = await createRefund(
        api,
        { order_id: orderId, amount: trimmedAmount, reason: trimmedReason },
        idempotencyKey,
        controller.signal,
      )
      if (!controller.signal.aborted) {
        navigate(`/refunds/${refund.id}`, { replace: true })
      }
    } catch (caught) {
      if (!controller.signal.aborted) {
        setError(
          caught instanceof ApiError && caught.status === 409
            ? '该请求与已有退款单冲突，未重复创建。请刷新退款列表确认最新状态。'
            : errorMessage(caught),
        )
      }
    } finally {
      submission.current = null
      if (!controller.signal.aborted) setBusy(false)
    }
  }

  return (
    <>
      <Link className="back" to="/refunds">← 退款列表</Link>
      <header className="page-heading">
        <div>
          <h1>申请退款</h1>
          <p className="muted">提交后进入等待审批，审批通过前不会实际退款。</p>
        </div>
      </header>

      {ordersError ? (
        <LoadError message={ordersError} reload={reload} />
      ) : !orders ? (
        <p className="panel empty muted" role="status">正在加载可退款订单…</p>
      ) : orders.items.length === 0 ? (
        <section className="panel empty">
          <p className="muted">暂无可退款的订单。</p>
          <Link className="button" to="/orders">查看订单列表</Link>
        </section>
      ) : (
        <form className="panel form form-panel" onSubmit={submit} data-testid="refund-form">
          <label>
            选择订单
            <select
              name="order_id"
              data-testid="refund-order"
              value={orderId}
              onChange={(event) => setOrderId(event.target.value)}
            >
              <option value="">请选择订单</option>
              {orders.items.map((order) => (
                <option key={order.id} value={order.id}>
                  {order.order_no} · {formatAmount(order.total_amount, order.currency)}
                </option>
              ))}
            </select>
          </label>

          {selectedOrder && (
            <dl className="detail-meta" data-testid="refund-order-summary">
              <div><dt>订单金额</dt><dd>{formatAmount(selectedOrder.total_amount, selectedOrder.currency)}</dd></div>
              <div><dt>已退款金额</dt><dd>{formatAmount(selectedOrder.refunded_amount, selectedOrder.currency)}</dd></div>
              <div><dt>币种</dt><dd>{selectedOrder.currency}</dd></div>
            </dl>
          )}

          <label>
            退款金额
            <input
              name="amount"
              data-testid="refund-amount"
              inputMode="decimal"
              placeholder="例如 99.00"
              value={amount}
              onChange={(event) => setAmount(event.target.value)}
            />
            <span className="field-hint">按 Decimal 字符串提交，最多两位小数；可退金额以服务端校验为准。</span>
          </label>

          <label>
            退款原因
            <textarea
              name="reason"
              data-testid="refund-reason"
              rows={4}
              maxLength={1000}
              value={reason}
              onChange={(event) => setReason(event.target.value)}
            />
          </label>

          {error && (
            <p role="alert" className="alert" data-testid="refund-error">{error}</p>
          )}

          <div className="actions">
            <Link className="button" to="/refunds">取消</Link>
            <button className="primary" disabled={busy} data-testid="refund-submit">
              {busy ? '正在提交…' : '提交退款申请'}
            </button>
          </div>
        </form>
      )}
    </>
  )
}

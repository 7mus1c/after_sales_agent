import { useCallback, useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router'
import { useSession } from '../auth/session'
import { ApiError, errorMessage } from '../../shared/http'
import { LoadError } from '../../shared/LoadError'
import { useApiData } from '../../shared/useApiData'
import { formatAmount } from '../../shared/money'
import { newIdempotencyKey } from '../../shared/idempotency'
import { listOrders } from '../orders/api'
import { createExchange } from './api'
import '../afterSales/afterSales.css'

const ORDER_OPTIONS_PAGE_SIZE = 100

export function NewExchangePage() {
  const { api } = useSession()
  const navigate = useNavigate()
  const [searchParams] = useSearchParams()
  const [orderId, setOrderId] = useState(searchParams.get('order_id') ?? '')
  const [sku, setSku] = useState('')
  const [targetProductId, setTargetProductId] = useState('')
  const [targetSku, setTargetSku] = useState('')
  const [quantity, setQuantity] = useState('1')
  const [reason, setReason] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  // 稳定幂等键：重复提交或网络重试只会生成一张换货单。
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
    if (submission.current) return
    if (!orderId) {
      setError('请选择原订单。')
      return
    }
    if (!sku) {
      setError('请选择原商品 SKU。')
      return
    }
    const trimmedTargetProductId = targetProductId.trim()
    if (!trimmedTargetProductId) {
      setError('请填写目标商品编号。')
      return
    }
    const trimmedTargetSku = targetSku.trim()
    if (!trimmedTargetSku) {
      setError('请填写目标商品 SKU。')
      return
    }
    const quantityValue = Number(quantity)
    if (!/^\d+$/.test(quantity.trim()) || quantityValue < 1 || quantityValue > 100) {
      setError('换货数量必须是 1 到 100 之间的整数。')
      return
    }
    const trimmedReason = reason.trim()
    if (!trimmedReason) {
      setError('请填写换货原因。')
      return
    }

    const controller = new AbortController()
    submission.current = controller
    setError('')
    setBusy(true)
    try {
      const exchange = await createExchange(
        api,
        {
          order_id: orderId,
          sku,
          target_product_id: trimmedTargetProductId,
          target_sku: trimmedTargetSku,
          quantity: quantityValue,
          reason: trimmedReason,
        },
        idempotencyKey,
        controller.signal,
      )
      if (!controller.signal.aborted) {
        navigate(`/exchanges/${exchange.id}`, { replace: true })
      }
    } catch (caught) {
      if (!controller.signal.aborted) {
        setError(
          caught instanceof ApiError && caught.status === 409
            ? '该请求与已有换货单冲突，未重复创建。请按换货单 ID 查询最新状态。'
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
      <Link className="back" to="/exchanges">← 换货管理</Link>
      <header className="page-heading">
        <div>
          <h1>申请换货</h1>
          <p className="muted">提交后进入等待审批，审批通过后才会预留库存并继续处理。</p>
        </div>
      </header>

      {ordersError ? (
        <LoadError message={ordersError} reload={reload} />
      ) : !orders ? (
        <p className="panel empty muted" role="status">正在加载订单…</p>
      ) : orders.items.length === 0 ? (
        <section className="panel empty">
          <p className="muted">暂无可换货的订单。</p>
          <Link className="button" to="/orders">查看订单列表</Link>
        </section>
      ) : (
        <form className="panel form form-panel" onSubmit={submit} data-testid="exchange-form">
          <label>
            原订单
            <select
              data-testid="exchange-order"
              value={orderId}
              onChange={(event) => {
                setOrderId(event.target.value)
                setSku('')
              }}
            >
              <option value="">请选择原订单</option>
              {orders.items.map((order) => (
                <option key={order.id} value={order.id}>
                  {order.order_no} · {formatAmount(order.total_amount, order.currency)}
                </option>
              ))}
            </select>
          </label>

          {selectedOrder && (
            <label>
              原商品 SKU
              <select
                data-testid="exchange-sku"
                value={sku}
                onChange={(event) => setSku(event.target.value)}
              >
                <option value="">请选择原商品</option>
                {selectedOrder.items.map((item) => (
                  <option key={item.id} value={item.sku}>
                    {item.name}（{item.sku}）× {item.quantity}
                  </option>
                ))}
              </select>
            </label>
          )}

          <label>
            目标商品编号
            <input
              data-testid="exchange-target-product"
              maxLength={64}
              value={targetProductId}
              onChange={(event) => setTargetProductId(event.target.value)}
            />
          </label>

          <label>
            目标商品 SKU
            <input
              data-testid="exchange-target-sku"
              maxLength={64}
              value={targetSku}
              onChange={(event) => setTargetSku(event.target.value)}
            />
          </label>

          <label>
            换货数量
            <input
              data-testid="exchange-quantity"
              inputMode="numeric"
              value={quantity}
              onChange={(event) => setQuantity(event.target.value)}
            />
            <span className="field-hint">1 到 100 之间的整数。</span>
          </label>

          <label>
            换货原因
            <textarea
              data-testid="exchange-reason"
              rows={4}
              maxLength={1000}
              value={reason}
              onChange={(event) => setReason(event.target.value)}
            />
          </label>

          {error && (
            <p role="alert" className="alert" data-testid="exchange-error">{error}</p>
          )}

          <div className="actions">
            <Link className="button" to="/exchanges">取消</Link>
            <button className="primary" disabled={busy} data-testid="exchange-submit">
              {busy ? '正在提交…' : '提交换货申请'}
            </button>
          </div>
        </form>
      )}
    </>
  )
}

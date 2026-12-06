import { useState } from 'react'
import type { FormEvent } from 'react'
import { Link, useNavigate } from 'react-router'
import '../afterSales/afterSales.css'

/**
 * 换货入口页。
 * 后端只提供创建与详情接口，没有换货列表接口，因此这里不伪造列表，
 * 只提供「发起换货」与「按换货单 ID 查询详情」两个真实入口。
 */
export function ExchangeHubPage() {
  const navigate = useNavigate()
  const [exchangeId, setExchangeId] = useState('')
  const [error, setError] = useState('')

  function openDetail(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const trimmed = exchangeId.trim()
    if (!trimmed) {
      setError('请输入换货单 ID。')
      return
    }
    setError('')
    navigate(`/exchanges/${encodeURIComponent(trimmed)}`)
  }

  return (
    <>
      <header className="page-heading">
        <div>
          <h1>换货管理</h1>
          <p className="muted">发起换货申请，或按换货单 ID 查看处理进度。</p>
        </div>
        <Link className="button primary" to="/exchanges/new">＋ 申请换货</Link>
      </header>

      <section className="panel form form-panel" data-testid="exchange-hub">
        <p className="muted">
          后端未提供换货列表接口，因此这里不展示换货列表。你可以从订单详情页发起换货，
          或在下方输入换货单 ID 直接查看详情。
        </p>
        <form className="form" onSubmit={openDetail}>
          <label>
            换货单 ID
            <input
              data-testid="exchange-lookup-id"
              placeholder="输入换货单 UUID"
              value={exchangeId}
              onChange={(event) => setExchangeId(event.target.value)}
            />
          </label>
          {error && <p role="alert" className="alert" data-testid="exchange-lookup-error">{error}</p>}
          <div className="actions">
            <Link className="button" to="/orders">从订单列表进入</Link>
            <button className="primary" data-testid="exchange-lookup-submit">查看换货详情</button>
          </div>
        </form>
      </section>
    </>
  )
}

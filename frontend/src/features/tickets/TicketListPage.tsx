import { useCallback } from 'react'
import { Link, useSearchParams } from 'react-router'
import { useSession } from '../auth/session'
import { LoadError } from '../../shared/LoadError'
import { useApiData } from '../../shared/useApiData'
import { listTickets } from './api'
import { priorities, statuses } from './types'
import { formatTicketDate } from './formatTicketDate'
import './tickets.css'

export function TicketListPage() {
  const { api } = useSession()
  const [searchParams, setSearchParams] = useSearchParams()
  const statusParam = searchParams.get('status') ?? ''
  const priorityParam = searchParams.get('priority') ?? ''
  const status = Object.hasOwn(statuses, statusParam) ? statusParam : ''
  const priority = Object.hasOwn(priorities, priorityParam) ? priorityParam : ''
  const requestedPage = Number(searchParams.get('page'))
  const page = Number.isSafeInteger(requestedPage) && requestedPage > 0 ? requestedPage : 1
  const load = useCallback(
    (signal: AbortSignal) => listTickets(api, { page, status, priority }, signal),
    [api, page, status, priority],
  )
  const { data, error, reload } = useApiData(load)

  function setFilter(name: 'status' | 'priority', value: string) {
    const next = new URLSearchParams(searchParams)
    next.delete('page')
    if (value) next.set(name, value)
    else next.delete(name)
    setSearchParams(next)
  }

  function setPage(nextPage: number) {
    const next = new URLSearchParams(searchParams)
    if (nextPage === 1) next.delete('page')
    else next.set('page', String(nextPage))
    setSearchParams(next)
  }

  const lastPage = data ? Math.max(1, Math.ceil(data.total / data.page_size)) : 1

  return <>
    <header className="page-heading">
      <div><h1>工单管理</h1><p className="muted">查看和管理你有权访问的售后工单。</p></div>
      <Link className="button primary" to="/tickets/new">＋ 新建工单</Link>
    </header>
    <div className="toolbar">
      <label>状态<select value={status} onChange={(event) => setFilter('status', event.target.value)}>
        <option value="">全部状态</option>
        {Object.entries(statuses).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select></label>
      <label>优先级<select value={priority} onChange={(event) => setFilter('priority', event.target.value)}>
        <option value="">全部优先级</option>
        {Object.entries(priorities).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select></label>
      <button className="refresh" onClick={reload}>刷新</button>
    </div>
    {error ? <LoadError message={error} reload={reload} /> : !data
      ? <p className="panel empty muted" role="status">正在加载工单…</p>
      : <section className="panel" aria-label="工单列表">
        {data.items.length > 0 ? <div className="table-scroll"><table>
          <thead><tr><th scope="col">工单标题</th><th scope="col">状态</th><th scope="col">优先级</th><th scope="col">创建时间</th></tr></thead>
          <tbody>{data.items.map((ticket) => <tr key={ticket.id}>
            <td><Link className="ticket-link" to={`/tickets/${ticket.id}`}>{ticket.title}</Link></td>
            <td><span className={`status ${ticket.status}`}>{statuses[ticket.status] ?? ticket.status}</span></td>
            <td>{priorities[ticket.priority] ?? ticket.priority}</td>
            <td className="muted">{formatTicketDate(ticket.created_at)}</td>
          </tr>)}</tbody>
        </table></div> : <p className="empty muted">{status || priority ? '没有符合筛选条件的工单。' : '暂无工单。'}</p>}
        <footer className="pagination">
          <span>共 {data.total} 条</span>
          <div><button disabled={page <= 1} onClick={() => setPage(page - 1)}>上一页</button>
            <span>第 {page} / {lastPage} 页</span>
            <button disabled={page >= lastPage} onClick={() => setPage(page + 1)}>下一页</button></div>
        </footer>
      </section>}
  </>
}

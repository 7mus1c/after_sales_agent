import { useCallback } from 'react'
import { Link, useParams } from 'react-router'
import { useSession } from '../auth/session'
import { LoadError } from '../../shared/LoadError'
import { useApiData } from '../../shared/useApiData'
import { getTicket } from './api'
import { priorities, statuses } from './types'
import { formatTicketDate } from './formatTicketDate'
import './tickets.css'

export function TicketDetailPage() {
  const { api } = useSession()
  const id = useParams().ticketId ?? ''
  const load = useCallback((signal: AbortSignal) => getTicket(api, id, signal), [api, id])
  const { data: ticket, error, reload } = useApiData(load)
  return <>
    <Link className="back" to="/tickets">← 工单列表</Link>
    {error ? <LoadError message={error} reload={reload} /> : ticket ? <>
      <header className="page-heading"><h1>{ticket.title}</h1>
        <span className={`status ${ticket.status}`}>{statuses[ticket.status] ?? ticket.status}</span></header>
      <article className="panel ticket-detail">
        <dl className="ticket-meta">
          <div><dt>优先级</dt><dd>{priorities[ticket.priority] ?? ticket.priority}</dd></div>
          <div><dt>创建时间</dt><dd>{formatTicketDate(ticket.created_at)}</dd></div>
          <div><dt>更新时间</dt><dd>{formatTicketDate(ticket.updated_at)}</dd></div>
        </dl>
        <h2>问题描述</h2><p className="prewrap">{ticket.description}</p>
        <p className="ticket-id muted">工单编号 {ticket.id}</p>
      </article>
    </> : <p className="panel empty muted" role="status">正在加载工单…</p>}
  </>
}

import { useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { Link, useNavigate } from 'react-router'
import { useSession } from '../auth/session'
import { errorMessage } from '../../shared/http'
import { createTicket } from './api'
import { priorities } from './types'
import type { Priority } from './types'
import './tickets.css'

export function NewTicketPage() {
  const { api } = useSession()
  const navigate = useNavigate()
  const submission = useRef<AbortController | null>(null)
  useEffect(() => () => submission.current?.abort(), [])
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (submission.current) return
    const form = new FormData(event.currentTarget)
    const controller = new AbortController()
    submission.current = controller
    setError('')
    setBusy(true)
    try {
      const ticket = await createTicket(api, {
        title: String(form.get('title')).trim(),
        description: String(form.get('description')).trim(),
        priority: form.get('priority') as Priority,
      }, controller.signal)
      if (!controller.signal.aborted) navigate(`/tickets/${ticket.id}`, { replace: true })
    } catch (error) {
      if (!controller.signal.aborted) setError(errorMessage(error))
    } finally {
      submission.current = null
      if (!controller.signal.aborted) setBusy(false)
    }
  }

  return <>
    <Link className="back" to="/tickets">← 工单列表</Link>
    <header className="page-heading"><h1>新建工单</h1></header>
    <form className="panel form ticket-form" onSubmit={submit}>
      <label>标题<input name="title" required maxLength={200} /></label>
      <label>问题描述<textarea name="description" required maxLength={5000} rows={6} /></label>
      <label>优先级<select name="priority" defaultValue="medium">
        {Object.entries(priorities).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select></label>
      {error && <p role="alert" className="alert">{error}</p>}
      <div className="actions"><Link className="button" to="/tickets">取消</Link>
        <button className="primary" disabled={busy}>{busy ? '正在创建…' : '创建工单'}</button></div>
    </form>
  </>
}

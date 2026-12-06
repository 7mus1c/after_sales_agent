import { useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router'
import { useSession } from '../auth/session'
import { errorMessage } from '../../shared/http'
import { createComplaint } from './api'
import { complaintLevels } from './types'
import type { ComplaintLevel } from './types'
import '../afterSales/afterSales.css'

const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

export function NewComplaintPage() {
  const { api } = useSession()
  const navigate = useNavigate()
  const [searchParams] = useSearchParams()
  const [title, setTitle] = useState('')
  const [description, setDescription] = useState('')
  const [level, setLevel] = useState<ComplaintLevel>('medium')
  const [orderId, setOrderId] = useState(searchParams.get('order_id') ?? '')
  const [ticketId, setTicketId] = useState(searchParams.get('ticket_id') ?? '')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const submission = useRef<AbortController | null>(null)
  useEffect(() => () => submission.current?.abort(), [])

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (submission.current) return
    const trimmedTitle = title.trim()
    if (!trimmedTitle) {
      setError('请填写投诉标题。')
      return
    }
    const trimmedDescription = description.trim()
    if (!trimmedDescription) {
      setError('请填写投诉描述。')
      return
    }
    const trimmedOrderId = orderId.trim()
    if (trimmedOrderId && !UUID_PATTERN.test(trimmedOrderId)) {
      setError('关联订单 ID 必须是合法的 UUID。')
      return
    }
    const trimmedTicketId = ticketId.trim()
    if (trimmedTicketId && !UUID_PATTERN.test(trimmedTicketId)) {
      setError('关联工单 ID 必须是合法的 UUID。')
      return
    }

    const controller = new AbortController()
    submission.current = controller
    setError('')
    setBusy(true)
    try {
      const complaint = await createComplaint(
        api,
        {
          title: trimmedTitle,
          description: trimmedDescription,
          level,
          ...(trimmedOrderId ? { order_id: trimmedOrderId } : {}),
          ...(trimmedTicketId ? { ticket_id: trimmedTicketId } : {}),
        },
        controller.signal,
      )
      if (!controller.signal.aborted) {
        navigate(`/complaints/${complaint.id}`, { replace: true })
      }
    } catch (caught) {
      if (!controller.signal.aborted) setError(errorMessage(caught))
    } finally {
      submission.current = null
      if (!controller.signal.aborted) setBusy(false)
    }
  }

  return (
    <>
      <Link className="back" to="/complaints">← 投诉列表</Link>
      <header className="page-heading">
        <div>
          <h1>新建投诉</h1>
          <p className="muted">投诉可关联订单或工单；提交后可在详情页继续升级等级。</p>
        </div>
      </header>

      <form className="panel form form-panel" onSubmit={submit} data-testid="complaint-form">
        <label>
          投诉标题
          <input
            data-testid="complaint-title"
            maxLength={200}
            value={title}
            onChange={(event) => setTitle(event.target.value)}
          />
        </label>

        <label>
          投诉描述
          <textarea
            data-testid="complaint-description"
            rows={6}
            maxLength={5000}
            value={description}
            onChange={(event) => setDescription(event.target.value)}
          />
        </label>

        <label>
          投诉等级
          <select
            data-testid="complaint-level"
            value={level}
            onChange={(event) => setLevel(event.target.value as ComplaintLevel)}
          >
            {Object.entries(complaintLevels).map(([value, label]) => (
              <option key={value} value={value}>{label}</option>
            ))}
          </select>
        </label>

        <label>
          关联订单 ID（可选）
          <input
            data-testid="complaint-order"
            value={orderId}
            onChange={(event) => setOrderId(event.target.value)}
          />
        </label>

        <label>
          关联工单 ID（可选）
          <input
            data-testid="complaint-ticket"
            value={ticketId}
            onChange={(event) => setTicketId(event.target.value)}
          />
        </label>

        {error && (
          <p role="alert" className="alert" data-testid="complaint-error">{error}</p>
        )}

        <div className="actions">
          <Link className="button" to="/complaints">取消</Link>
          <button className="primary" disabled={busy} data-testid="complaint-submit">
            {busy ? '正在创建…' : '创建投诉'}
          </button>
        </div>
      </form>
    </>
  )
}

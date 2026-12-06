import { useCallback, useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { Link, useParams } from 'react-router'
import { useSession } from '../auth/session'
import { ApiError, errorMessage } from '../../shared/http'
import { LoadError } from '../../shared/LoadError'
import { useApiData } from '../../shared/useApiData'
import { formatDateTime } from '../../shared/formatDate'
import { escalateComplaint, getComplaint, listComplaintActions } from './api'
import {
  complaintActionTypes,
  complaintLevelOrder,
  complaintLevelTone,
  complaintLevels,
  complaintStatusTone,
  complaintStatuses,
} from './types'
import type { ComplaintLevel } from './types'
import { StatusChip } from '../afterSales/StatusChip'
import '../afterSales/afterSales.css'

export function ComplaintDetailPage() {
  const { api } = useSession()
  const complaintId = useParams().complaintId ?? ''

  const loadComplaint = useCallback(
    (signal: AbortSignal) => getComplaint(api, complaintId, signal),
    [api, complaintId],
  )
  const loadActions = useCallback(
    (signal: AbortSignal) => listComplaintActions(api, complaintId, signal),
    [api, complaintId],
  )
  const { data: complaint, error, reload } = useApiData(loadComplaint)
  const { data: actions, error: actionsError, reload: reloadActions } = useApiData(loadActions)

  const [newLevel, setNewLevel] = useState<ComplaintLevel | ''>('')
  const [reason, setReason] = useState('')
  const [busy, setBusy] = useState(false)
  const [actionError, setActionError] = useState('')
  const [notice, setNotice] = useState('')
  const escalation = useRef<AbortController | null>(null)
  useEffect(() => () => escalation.current?.abort(), [])

  const currentRank = complaint ? complaintLevelOrder[complaint.level] ?? -1 : -1
  const upgradeOptions = (Object.keys(complaintLevels) as ComplaintLevel[]).filter(
    (value) => (complaintLevelOrder[value] ?? 0) > currentRank,
  )

  async function submitEscalation(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy || escalation.current || !complaint) return
    if (!newLevel) {
      setActionError('请选择要升级到的等级。')
      return
    }
    const trimmedReason = reason.trim()
    if (!trimmedReason) {
      setActionError('请填写升级原因。')
      return
    }
    const controller = new AbortController()
    escalation.current = controller
    setBusy(true)
    setActionError('')
    setNotice('')
    try {
      await escalateComplaint(
        api,
        complaint.id,
        { reason: trimmedReason, new_level: newLevel },
        controller.signal,
      )
      if (controller.signal.aborted) return
      setNotice('投诉已升级，正在重新加载服务端数据…')
      setReason('')
      setNewLevel('')
      // 等级与审计必须以服务端为准：重新拉取详情和操作记录，不做本地改写。
      reload()
      reloadActions()
    } catch (caught) {
      if (controller.signal.aborted) return
      if (caught instanceof ApiError && caught.status === 409) {
        setActionError('投诉状态或等级已发生变化，已刷新为服务端最新数据。')
        reload()
        reloadActions()
      } else {
        setActionError(errorMessage(caught))
      }
    } finally {
      escalation.current = null
      if (!controller.signal.aborted) setBusy(false)
    }
  }

  return (
    <>
      <Link className="back" to="/complaints">← 投诉列表</Link>
      {error ? (
        <LoadError message={error} reload={reload} />
      ) : !complaint ? (
        <p className="panel empty muted" role="status">正在加载投诉…</p>
      ) : (
        <>
          <header className="page-heading">
            <div>
              <h1>{complaint.title}</h1>
              <p className="muted mono">{complaint.id}</p>
            </div>
            <div className="inline-links">
              <StatusChip
                label={complaintLevels[complaint.level] ?? complaint.level}
                tone={complaintLevelTone[complaint.level] ?? 'neutral'}
                testId="complaint-level"
              />
              <StatusChip
                label={complaintStatuses[complaint.status] ?? complaint.status}
                tone={complaintStatusTone[complaint.status] ?? 'neutral'}
                testId="complaint-status"
              />
            </div>
          </header>

          <article className="panel detail-panel" data-testid="complaint-detail">
            <dl className="detail-meta">
              <div><dt>投诉等级</dt><dd>{complaintLevels[complaint.level] ?? complaint.level}</dd></div>
              <div><dt>处理状态</dt><dd>{complaintStatuses[complaint.status] ?? complaint.status}</dd></div>
              <div>
                <dt>关联订单</dt>
                <dd>
                  {complaint.order_id
                    ? <Link to={`/orders/${complaint.order_id}`}>查看订单</Link>
                    : '—'}
                </dd>
              </div>
              <div>
                <dt>关联工单</dt>
                <dd>
                  {complaint.ticket_id
                    ? <Link to={`/tickets/${complaint.ticket_id}`}>查看工单</Link>
                    : '—'}
                </dd>
              </div>
              <div><dt>创建人</dt><dd className="mono">{complaint.created_by}</dd></div>
              <div><dt>处理人</dt><dd className="mono">{complaint.assignee_id ?? '—'}</dd></div>
              <div><dt>创建时间</dt><dd>{formatDateTime(complaint.created_at)}</dd></div>
              <div><dt>更新时间</dt><dd>{formatDateTime(complaint.updated_at)}</dd></div>
            </dl>

            {complaint.escalation_reason && (
              <section className="detail-block" data-testid="complaint-escalation-reason">
                <h2>最近一次升级原因</h2>
                <p className="prewrap">{complaint.escalation_reason}</p>
              </section>
            )}

            <section className="detail-block">
              <h2>投诉描述</h2>
              <p className="prewrap">{complaint.description}</p>
            </section>

            <section className="detail-block" aria-label="升级投诉">
              <h2>升级投诉</h2>
              {upgradeOptions.length === 0 ? (
                <p className="muted" data-testid="complaint-escalate-none">
                  当前已是最高等级（{complaintLevels[complaint.level] ?? complaint.level}），无法继续升级。
                </p>
              ) : (
                <form className="form" onSubmit={submitEscalation} data-testid="complaint-escalate-form">
                  <label>
                    升级到
                    <select
                      data-testid="complaint-escalate-level"
                      value={newLevel}
                      onChange={(event) => setNewLevel(event.target.value as ComplaintLevel | '')}
                    >
                      <option value="">请选择新等级</option>
                      {upgradeOptions.map((value) => (
                        <option key={value} value={value}>{complaintLevels[value]}</option>
                      ))}
                    </select>
                  </label>
                  <label>
                    升级原因
                    <textarea
                      data-testid="complaint-escalate-reason"
                      rows={3}
                      maxLength={500}
                      value={reason}
                      onChange={(event) => setReason(event.target.value)}
                    />
                  </label>
                  {actionError && (
                    <p role="alert" className="alert" data-testid="complaint-escalate-error">
                      {actionError}
                    </p>
                  )}
                  {notice && (
                    <p className="notice notice-ok" role="status" data-testid="complaint-notice">
                      {notice}
                    </p>
                  )}
                  <div className="actions">
                    <button className="primary" disabled={busy} data-testid="complaint-escalate-submit">
                      {busy ? '正在提交…' : '提交升级'}
                    </button>
                  </div>
                </form>
              )}
            </section>

            <section className="detail-block" aria-label="操作审计">
              <h2>操作审计</h2>
              {actionsError ? (
                <div className="notice notice-error" data-testid="complaint-actions-error">
                  <p role="alert">{actionsError}</p>
                  <button onClick={reloadActions}>重新加载</button>
                </div>
              ) : !actions ? (
                <p className="muted" role="status">正在加载操作记录…</p>
              ) : actions.length === 0 ? (
                <p className="muted" data-testid="complaint-actions-empty">暂无操作记录。</p>
              ) : (
                <ol className="timeline" data-testid="complaint-actions">
                  {actions.map((action) => (
                    <li key={action.id} data-action-type={action.action_type}>
                      <strong>{complaintActionTypes[action.action_type] ?? action.action_type}</strong>
                      <span className="timeline-time">{formatDateTime(action.created_at)}</span>
                      {action.from_level && action.to_level && (
                        <span className="timeline-reason">
                          等级：{complaintLevels[action.from_level] ?? action.from_level}
                          {' → '}
                          {complaintLevels[action.to_level] ?? action.to_level}
                        </span>
                      )}
                      {action.reason && <span className="timeline-reason">原因：{action.reason}</span>}
                      <span className="timeline-reason mono">操作人 {action.actor_id}</span>
                    </li>
                  ))}
                </ol>
              )}
            </section>
          </article>
        </>
      )}
    </>
  )
}

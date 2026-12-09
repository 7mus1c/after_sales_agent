import { useEffect, useMemo, useState } from 'react'
import type { FormEvent } from 'react'
import { Link } from 'react-router'
import { ApiError, errorMessage } from '../../shared/http'
import { LoadError } from '../../shared/LoadError'
import { formatDateTime } from '../../shared/formatDate'
import { StatusChip } from '../afterSales/StatusChip'
import { useSession } from '../auth/session'
import { listAuditLogs } from './api'
import type { AuditLogPage as AuditPageData } from './types'
import {
  auditActionLabels,
  auditResourceLabels,
  auditResourceTypes,
  auditResultLabels,
  auditResultTone,
} from './types'
import '../afterSales/afterSales.css'
import './audit.css'

const PAGE_SIZE = 20

type FilterForm = {
  action: string
  actorId: string
  resourceType: string
  resourceId: string
  runId: string
  start: string
  end: string
}

const EMPTY_FORM: FilterForm = {
  action: '',
  actorId: '',
  resourceType: '',
  resourceId: '',
  runId: '',
  start: '',
  end: '',
}

/** datetime-local 是本地时间，转成 ISO 再交给后端；非法值直接忽略。 */
function toIso(value: string): string | undefined {
  if (!value) return undefined
  const parsed = new Date(value)
  return Number.isNaN(parsed.getTime()) ? undefined : parsed.toISOString()
}

function shortId(value: string | null): string {
  return value ? value.slice(0, 8) : '—'
}

export function AuditLogPage() {
  const { api } = useSession()
  const [form, setForm] = useState<FilterForm>(EMPTY_FORM)
  // query 是「已提交」的筛选条件，输入框变化不会触发请求。
  const [query, setQuery] = useState<FilterForm>(EMPTY_FORM)
  const [page, setPage] = useState(1)
  const [revision, setRevision] = useState(0)

  const request = useMemo(
    () => ({
      ...query,
      startTime: toIso(query.start),
      endTime: toIso(query.end),
    }),
    [query],
  )

  // 用请求指纹标记结果归属：筛选条件一变，旧结果自动视为「加载中」，
  // 不需要在 effect 里同步 setState，也不会把旧数据当成新条件的结果。
  const requestKey = useMemo(
    () => JSON.stringify({ page, revision, request }),
    [page, revision, request],
  )
  const [state, setState] = useState<{
    key: string
    data?: AuditPageData
    error?: string
    forbidden?: boolean
  }>()
  const current = state?.key === requestKey ? state : undefined

  useEffect(() => {
    const controller = new AbortController()
    listAuditLogs(
      api,
      {
        page,
        pageSize: PAGE_SIZE,
        action: request.action.trim() || undefined,
        actorId: request.actorId.trim() || undefined,
        resourceType: request.resourceType || undefined,
        resourceId: request.resourceId.trim() || undefined,
        runId: request.runId.trim() || undefined,
        startTime: request.startTime,
        endTime: request.endTime,
      },
      controller.signal,
    )
      .then((data) => {
        if (!controller.signal.aborted) setState({ key: requestKey, data })
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted) return
        // 403 是权限不足，单独给出明确提示，不混进网络错误。
        if (error instanceof ApiError && error.status === 403) {
          setState({ key: requestKey, forbidden: true })
          return
        }
        setState({ key: requestKey, error: errorMessage(error) })
      })
    return () => controller.abort()
  }, [api, page, request, requestKey])

  function updateField(field: keyof FilterForm, value: string) {
    setForm((previous) => ({ ...previous, [field]: value }))
  }

  function applyFilters(event: FormEvent) {
    event.preventDefault()
    setPage(1)
    setQuery(form)
  }

  function resetFilters() {
    setForm(EMPTY_FORM)
    setQuery(EMPTY_FORM)
    setPage(1)
  }

  const totalPages = current?.data
    ? Math.max(1, Math.ceil(current.data.total / current.data.page_size))
    : 1

  return (
    <>
      <header className="page-heading">
        <div>
          <h1>审计日志</h1>
          <p className="muted">
            查看退款、审批、工单与工具执行的统一审计记录，按租户隔离且只读。
          </p>
        </div>
        <div className="inline-links">
          <button className="refresh" onClick={() => setRevision((value) => value + 1)}>
            刷新
          </button>
        </div>
      </header>

      <form className="panel audit-filters" onSubmit={applyFilters} aria-label="审计筛选">
        <label>
          操作类型
          <input
            value={form.action}
            onChange={(event) => updateField('action', event.target.value)}
            placeholder="如 refund.created"
            data-testid="audit-filter-action"
          />
        </label>
        <label>
          操作者 ID
          <input
            value={form.actorId}
            onChange={(event) => updateField('actorId', event.target.value)}
            placeholder="用户 UUID"
            data-testid="audit-filter-actor"
          />
        </label>
        <label>
          业务对象类型
          <select
            value={form.resourceType}
            onChange={(event) => updateField('resourceType', event.target.value)}
            data-testid="audit-filter-resource-type"
          >
            <option value="">全部</option>
            {auditResourceTypes.map((type) => (
              <option key={type} value={type}>
                {auditResourceLabels[type] ?? type}
              </option>
            ))}
          </select>
        </label>
        <label>
          业务对象 ID
          <input
            value={form.resourceId}
            onChange={(event) => updateField('resourceId', event.target.value)}
            placeholder="对象 UUID"
            data-testid="audit-filter-resource-id"
          />
        </label>
        <label>
          Run ID
          <input
            value={form.runId}
            onChange={(event) => updateField('runId', event.target.value)}
            placeholder="Agent Run UUID"
            data-testid="audit-filter-run"
          />
        </label>
        <label>
          开始时间
          <input
            type="datetime-local"
            value={form.start}
            onChange={(event) => updateField('start', event.target.value)}
            data-testid="audit-filter-start"
          />
        </label>
        <label>
          结束时间
          <input
            type="datetime-local"
            value={form.end}
            onChange={(event) => updateField('end', event.target.value)}
            data-testid="audit-filter-end"
          />
        </label>
        <div className="actions">
          <button className="button primary" type="submit" data-testid="audit-search">
            查询
          </button>
          <button type="button" onClick={resetFilters}>
            重置
          </button>
        </div>
      </form>

      {current?.forbidden ? (
        <section className="panel empty" data-testid="audit-forbidden">
          <h2>没有审计查看权限</h2>
          <p className="muted">当前账号未被授予 audit:read，无法查看审计记录。</p>
        </section>
      ) : current?.error ? (
        <LoadError message={current.error} reload={() => setRevision((value) => value + 1)} />
      ) : !current?.data ? (
        <p className="panel empty muted" role="status">
          正在加载审计记录…
        </p>
      ) : (
        <section className="panel" aria-label="审计日志列表" data-testid="audit-list">
          <p className="muted" data-testid="audit-total">
            共 {current.data.total} 条
          </p>
          {current.data.items.length > 0 ? (
            <div className="table-scroll">
              <table>
                <thead>
                  <tr>
                    <th scope="col">时间</th>
                    <th scope="col">操作者</th>
                    <th scope="col">操作</th>
                    <th scope="col">业务对象</th>
                    <th scope="col">结果</th>
                    <th scope="col">关联 Run</th>
                  </tr>
                </thead>
                <tbody>
                  {current.data.items.map((item) => (
                    <tr key={item.id} data-testid={`audit-row-${item.id}`}>
                      <td className="muted">{formatDateTime(item.created_at)}</td>
                      <td className="mono">{item.actor_id ? shortId(item.actor_id) : '系统'}</td>
                      <td>{auditActionLabels[item.action] ?? item.action}</td>
                      <td>
                        {auditResourceLabels[item.resource_type] ?? item.resource_type}
                        <span className="muted mono"> · {shortId(item.resource_id)}</span>
                      </td>
                      <td>
                        <StatusChip
                          label={auditResultLabels[item.result] ?? item.result}
                          tone={auditResultTone[item.result] ?? 'neutral'}
                        />
                      </td>
                      <td>
                        {item.run_id ? (
                          <Link className="ticket-link" to={`/agent/runs/${item.run_id}`}>
                            {shortId(item.run_id)}
                          </Link>
                        ) : (
                          <span className="muted">—</span>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <p className="empty muted" data-testid="audit-empty">
              暂无审计记录。
            </p>
          )}
          <footer className="pagination">
            <span>每页 {PAGE_SIZE} 条</span>
            <div>
              <button
                disabled={page <= 1}
                onClick={() => setPage(page - 1)}
                data-testid="audit-prev"
              >
                上一页
              </button>
              <span>
                第 {page} / {totalPages} 页
              </span>
              <button
                disabled={page >= totalPages}
                onClick={() => setPage(page + 1)}
                data-testid="audit-next"
              >
                下一页
              </button>
            </div>
          </footer>
        </section>
      )}
    </>
  )
}

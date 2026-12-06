import { useEffect, useRef, useState } from 'react'
import { useSearchParams } from 'react-router'
import { ApiError, errorMessage } from '../../shared/http'
import { useSession } from '../auth/session'
import {
  approveApproval,
  cancelApproval,
  getApproval,
  listApprovals,
  rejectApproval,
} from './api'
import type { ApprovalResponse, ApprovalStatus } from './api'
import { ApprovalDetail } from './ApprovalDetail'
import type { ApprovalAction } from './ApprovalDetail'
import {
  APPROVAL_STATUS_FILTERS,
  APPROVAL_STATUS_LABEL,
  approvalErrorKind,
  businessTypeLabel,
  formatApprovalTime,
  isAgentRunApproval,
  parseApprovalStatusFilter,
} from './approvalView'
import './approval.css'

const PAGE_SIZE = 20

/** Agent Run 工具审批的决策提示：Run 恢复由后台异步执行。 */
const AGENT_DECISION_NOTICE: Record<ApprovalAction, string> = {
  approve: '已批准该审批单。Run 恢复由后台异步执行，最终状态以 Run 事件或详情为准。',
  reject: '已拒绝该审批单。Run 将走拒绝分支，最终状态以 Run 事件或详情为准。',
  cancel: '已撤销该审批单，等待中的 Run 由后端取消流程同步更新。',
}

/** 独立业务审批的决策提示：不涉及 Run，状态以关联业务单据为准。 */
const BUSINESS_DECISION_NOTICE: Record<ApprovalAction, string> = {
  approve: '业务审批已批准，后续处理状态以退款/换货详情为准。',
  reject: '业务审批已拒绝，请查看关联业务单据。',
  cancel: '业务审批已撤销，业务单据状态以服务端为准。',
}

/** 列表结果与请求键绑定：键不一致即视为加载中，避免在 effect 内同步 setState。 */
interface ListResult {
  key: string
  items?: ApprovalResponse[]
  error?: unknown
}

/** 详情结果同样与请求键绑定。 */
interface DetailResult {
  key: string
  approval?: ApprovalResponse
  error?: unknown
}

export function ApprovalPage() {
  const { api } = useSession()
  const [searchParams, setSearchParams] = useSearchParams()
  const filter = parseApprovalStatusFilter(searchParams.get('status'))
  const queryStatus: ApprovalStatus | undefined = filter === 'all' ? undefined : filter
  const requestedPage = Number(searchParams.get('page'))
  const page =
    Number.isSafeInteger(requestedPage) && requestedPage > 0 ? requestedPage : 1
  const selectedId = searchParams.get('approval_id')

  const [listResult, setListResult] = useState<ListResult | null>(null)
  const [listRevision, setListRevision] = useState(0)
  const [detailResult, setDetailResult] = useState<DetailResult | null>(null)
  const [detailRevision, setDetailRevision] = useState(0)
  const [activeAction, setActiveAction] = useState<ApprovalAction | null>(null)
  const [reason, setReason] = useState('')
  const [notice, setNotice] = useState<string | null>(null)
  const [actionError, setActionError] = useState<string | null>(null)
  // 决策请求互斥的权威标记：state 只用于按钮展示。
  const inFlight = useRef(false)

  const listKey = `${page}|${queryStatus ?? 'all'}|${listRevision}`
  const detailKey = selectedId ? `${selectedId}|${detailRevision}` : null

  useEffect(() => {
    const controller = new AbortController()
    listApprovals(
      api,
      { page, pageSize: PAGE_SIZE, status: queryStatus ?? null },
      controller.signal,
    )
      .then((items) => {
        if (!controller.signal.aborted) setListResult({ key: listKey, items })
      })
      .catch((error: unknown) => {
        if (!controller.signal.aborted) setListResult({ key: listKey, error })
      })
    return () => controller.abort()
  }, [api, page, queryStatus, listKey])

  useEffect(() => {
    if (!selectedId || detailKey === null) return
    const controller = new AbortController()
    getApproval(api, selectedId, controller.signal)
      .then((approval) => {
        if (!controller.signal.aborted) setDetailResult({ key: detailKey, approval })
      })
      .catch((error: unknown) => {
        if (!controller.signal.aborted) setDetailResult({ key: detailKey, error })
      })
    return () => controller.abort()
  }, [api, selectedId, detailKey])

  const currentList = listResult !== null && listResult.key === listKey ? listResult : null
  const listLoading = currentList === null
  const listError = currentList !== null && currentList.error !== undefined ? currentList.error : null
  const listItems =
    currentList !== null && currentList.error === undefined ? currentList.items ?? [] : null

  const currentDetail =
    selectedId !== null && detailResult !== null && detailResult.key === detailKey
      ? detailResult
      : null
  const detailLoading = selectedId !== null && currentDetail === null
  const detailError =
    currentDetail !== null && currentDetail.error !== undefined ? currentDetail.error : null
  const detail =
    currentDetail !== null && currentDetail.error === undefined
      ? currentDetail.approval ?? null
      : null

  function updateParams(mutate: (next: URLSearchParams) => void) {
    const next = new URLSearchParams(searchParams)
    mutate(next)
    setSearchParams(next)
  }

  function selectApproval(approvalId: string) {
    setNotice(null)
    setActionError(null)
    setReason('')
    updateParams((next) => next.set('approval_id', approvalId))
  }

  function setFilter(value: string) {
    updateParams((next) => {
      next.delete('page')
      next.set('status', value)
    })
  }

  function setPage(nextPage: number) {
    updateParams((next) => {
      if (nextPage === 1) next.delete('page')
      else next.set('page', String(nextPage))
    })
  }

  async function decide(action: ApprovalAction) {
    const target = detail
    // 双重互斥：同一时刻只允许一个决策请求，非 PENDING 也不允许再决策。
    if (!target || inFlight.current || target.status !== 'pending') return
    inFlight.current = true
    setActiveAction(action)
    setActionError(null)
    setNotice(null)
    try {
      let updated: ApprovalResponse
      if (action === 'approve') {
        updated = await approveApproval(api, target.approval_id)
      } else if (action === 'reject') {
        updated = await rejectApproval(api, target.approval_id, reason.trim() || undefined)
      } else {
        updated = await cancelApproval(api, target.approval_id)
      }
      // 只采用服务端返回的审批单，绝不据此推断 Run 的最终状态。
      if (detailKey !== null) setDetailResult({ key: detailKey, approval: updated })
      setReason('')
      // 提示语义按审批种类区分：业务审批没有 Run，不能展示 Run 恢复/拒绝分支文案。
      const decisionNotice = isAgentRunApproval(target)
        ? AGENT_DECISION_NOTICE
        : BUSINESS_DECISION_NOTICE
      setNotice(decisionNotice[action])
      setListRevision((value) => value + 1)
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        // 状态冲突时以服务端为准：重新拉取详情和列表，不根据文案猜测最终状态。
        setActionError('审批状态已发生变化，已刷新为服务端最新状态。')
        setDetailRevision((value) => value + 1)
        setListRevision((value) => value + 1)
      } else if (approvalErrorKind(error) === 'forbidden') {
        setActionError('当前用户没有审批权限。')
      } else if (approvalErrorKind(error) === 'notfound') {
        setActionError('审批不存在或无权访问。')
      } else {
        setActionError(errorMessage(error))
      }
    } finally {
      inFlight.current = false
      setActiveAction(null)
    }
  }

  const reload = () => setListRevision((value) => value + 1)
  const forbidden = listError !== null && approvalErrorKind(listError) === 'forbidden'

  return (
    <>
      <header className="page-heading">
        <div>
          <h1>审批中心</h1>
          <p className="muted">处理 Agent 工具调用与退款、换货等售后业务提交的人工审批。</p>
        </div>
        <button className="refresh" onClick={reload}>刷新</button>
      </header>

      {forbidden ? (
        <section className="panel empty" data-testid="approval-forbidden">
          <h2>无审批权限</h2>
          <p className="muted">当前账号没有审批权限（agent:approve），请联系管理员开通后重试。</p>
          <button onClick={reload}>重新加载</button>
        </section>
      ) : (
        <>
          <div className="toolbar">
            <label>
              状态
              <select
                data-testid="approval-status-filter"
                value={filter}
                onChange={(event) => setFilter(event.target.value)}
              >
                {APPROVAL_STATUS_FILTERS.map((option) => (
                  <option key={option.value} value={option.value}>{option.label}</option>
                ))}
              </select>
            </label>
          </div>

          <div className="approval-layout">
            <section className="panel approval-list" aria-label="审批列表" data-testid="approval-list">
              {listLoading && <p className="empty muted" role="status">正在加载审批单…</p>}
              {!listLoading && listError !== null && (
                <div className="empty" data-testid="approval-list-error">
                  <p role="alert">{errorMessage(listError)}</p>
                  <button onClick={reload}>重新加载</button>
                </div>
              )}
              {listItems !== null && listItems.length === 0 && (
                <p className="empty muted" data-testid="approval-empty">没有符合条件的审批单。</p>
              )}
              {listItems !== null && listItems.length > 0 && (
                <ul className="approval-items">
                  {listItems.map((item) => (
                    <li key={item.approval_id}>
                      <button
                        type="button"
                        className="approval-item"
                        data-testid={`approval-row-${item.approval_id}`}
                        aria-current={item.approval_id === selectedId ? 'true' : undefined}
                        onClick={() => selectApproval(item.approval_id)}
                      >
                        <span className="approval-item-head">
                          <span className="approval-item-title">{item.title}</span>
                          <span className={`approval-status approval-${item.status}`}>
                            {APPROVAL_STATUS_LABEL[item.status]}
                          </span>
                        </span>
                        {/* 业务审批没有 Run：只展示业务类型与业务 ID，不能拼接 null。 */}
                        {isAgentRunApproval(item) ? (
                          <>
                            <span className="approval-item-meta">
                              <span>工具 {item.tool_name}</span>
                              {item.attempt !== null && <span>第 {item.attempt} 次尝试</span>}
                            </span>
                            <span className="approval-item-meta">
                              <span className="approval-mono">Run {item.run_id}</span>
                            </span>
                          </>
                        ) : (
                          <span className="approval-item-meta" data-testid={`approval-business-${item.approval_id}`}>
                            <span>业务审批 · {businessTypeLabel(item.business_type)}</span>
                            <span className="approval-mono">{item.business_id ?? '—'}</span>
                          </span>
                        )}
                        <span className="approval-item-meta">
                          <span>申请 {formatApprovalTime(item.created_at)}</span>
                          <span>过期 {formatApprovalTime(item.expires_at)}</span>
                        </span>
                      </button>
                    </li>
                  ))}
                </ul>
              )}
              {listItems !== null && (
                <footer className="pagination">
                  <span>第 {page} 页</span>
                  <div>
                    <button disabled={page <= 1} onClick={() => setPage(page - 1)} data-testid="approval-prev">
                      上一页
                    </button>
                    <button
                      disabled={listItems.length < PAGE_SIZE}
                      onClick={() => setPage(page + 1)}
                      data-testid="approval-next"
                    >
                      下一页
                    </button>
                  </div>
                </footer>
              )}
            </section>

            <section className="approval-detail-slot" aria-label="审批详情">
              {selectedId === null && (
                <p className="panel empty muted" data-testid="approval-detail-idle">
                  从左侧选择一条审批单查看详情与决策操作。
                </p>
              )}
              {detailLoading && (
                <p className="panel empty muted" role="status">正在加载审批详情…</p>
              )}
              {detailError !== null && (
                <div className="panel empty" data-testid="approval-detail-error">
                  <p role="alert">
                    {approvalErrorKind(detailError) === 'forbidden'
                      ? '当前用户没有审批权限。'
                      : approvalErrorKind(detailError) === 'notfound'
                        ? '审批不存在或无权访问。'
                        : errorMessage(detailError)}
                  </p>
                  <button onClick={() => setDetailRevision((value) => value + 1)}>重试</button>
                </div>
              )}
              {detail !== null && (
                <ApprovalDetail
                  approval={detail}
                  activeAction={activeAction}
                  reason={reason}
                  onReasonChange={setReason}
                  onDecide={decide}
                  notice={notice}
                  error={actionError}
                />
              )}
            </section>
          </div>
        </>
      )}
    </>
  )
}

import { useEffect, useMemo, useRef, useState } from 'react'
import { Link, useParams } from 'react-router'
import { ApiError, errorMessage } from '../../../shared/http'
import { useSession } from '../../auth/session'
import { RUN_STATUS_LABEL } from '../RunStatusPanel'
import { RunEventTimeline } from '../RunEventTimeline'
import {
  toTimelineEventFromHistory,
  type TimelineState,
} from '../runTimeline'
import {
  getAttemptCheckpoint,
  getAttemptKnowledge,
  getRunTrace,
  listAttemptApprovals,
  listAttemptCheckpoints,
  listAttemptEvents,
  listAttemptModelCalls,
  listAttemptTools,
  type AttemptSummary,
  type CheckpointDetail,
  type CheckpointPage,
  type KnowledgeTrace,
  type ModelCallList,
  type RunApprovalDetail,
  type RunEventPage,
  type ToolCallDetail,
  type ToolCallPage,
  type TraceOverview,
} from './api'
import {
  APPROVAL_STATUS_LABEL,
  CHECKPOINT_SOURCE_LABEL,
  CHECKPOINT_STATE_LABEL,
  KNOWLEDGE_STATUS_LABEL,
  TOOL_STATUS_LABEL,
  attemptTitle,
  formatAggregate,
  formatDateTime,
  formatTokenDetail,
  formatTokens,
  formatWindow,
  previewJson,
} from './traceView'
import './trace.css'

type LoadState = 'idle' | 'loading' | 'loaded' | 'error' | 'forbidden' | 'notfound'

interface AttemptData {
  attempt: number
  events: RunEventPage
  tools: ToolCallPage
  knowledge: KnowledgeTrace
  approvals: RunApprovalDetail[]
  modelCalls: ModelCallList
  checkpoints: CheckpointPage | null
  checkpointDenied: boolean
}

interface AttemptResult {
  attempt: number
  state: LoadState
  data: AttemptData | null
}

function stateForError(error: unknown): LoadState {
  if (error instanceof ApiError) {
    if (error.status === 403) return 'forbidden'
    if (error.status === 404) return 'notfound'
  }
  return 'error'
}

const EMPTY_ATTEMPTS: AttemptSummary[] = []

const STATE_TEXT: Record<LoadState, string> = {
  idle: '',
  loading: '正在加载执行轨迹…',
  loaded: '',
  error: '执行轨迹加载失败',
  forbidden: '没有查看该 Run 执行轨迹的权限',
  notfound: 'Run 或 Attempt 不存在',
}

function statusLabel(status: string | null): string {
  if (!status) return '状态未知'
  return RUN_STATUS_LABEL[status as keyof typeof RUN_STATUS_LABEL] ?? status
}

function ToolPanel({ tool, index }: { tool: ToolCallDetail; index: number }) {
  return <div className="trace-card" data-testid={`trace-tool-${index}`}>
    <div className="trace-card-head">
      <span className="trace-tool-name">{tool.tool_name}</span>
      <span className={`trace-tool-status tool-status-${tool.status}`} data-testid={`trace-tool-status-${index}`}>
        {TOOL_STATUS_LABEL[tool.status]}
      </span>
      <span className="trace-muted" data-testid={`trace-tool-duration-${index}`}>
        耗时 {formatWindow(tool.duration)}
      </span>
      <span className="trace-muted">Tool Call {tool.tool_call_id ?? '—'}</span>
    </div>
    <div className="trace-kv">
      <span>Tool ID</span><code>{tool.tool_id ?? '—'}</code>
      <span>开始</span><span>{formatDateTime(tool.started_at)}</span>
      <span>结束</span><span>{formatDateTime(tool.finished_at)}</span>
    </div>
    {tool.snapshot_available ? <>
      <div className="trace-col">
        <span className="trace-label">输入摘要</span>
        <pre className="trace-pre" data-testid={`trace-tool-input-${index}`}>{previewJson(tool.input_summary)}</pre>
      </div>
      <div className="trace-col">
        <span className="trace-label">输出摘要</span>
        <pre className="trace-pre" data-testid={`trace-tool-output-${index}`}>{previewJson(tool.output_summary)}</pre>
      </div>
    </> : <div className="notice notice-muted" data-testid={`trace-tool-unavailable-${index}`}>
      该工具没有持久化执行快照（只读工具通常不写入 ToolExecution），不展示伪造的输入输出。
    </div>}
    {tool.redacted_fields > 0 && (
      <div className="notice notice-warn" data-testid={`trace-tool-redacted-${index}`}>
        已脱敏 {tool.redacted_fields} 个敏感字段
      </div>
    )}
    {tool.hidden_fields > 0 && (
      <div className="notice notice-muted" data-testid={`trace-tool-hidden-${index}`}>
        {tool.hidden_fields} 个字段不在展示白名单内，已隐藏
      </div>
    )}
    {tool.truncated && (
      <div className="notice notice-warn" data-testid={`trace-tool-truncated-${index}`}>
        快照内容过长，已截断展示
      </div>
    )}
    {(tool.error || tool.error_type) && (
      <div className="notice notice-error" data-testid={`trace-tool-error-${index}`}>
        {tool.error_type && <span className="notice-label">{tool.error_type}</span>}
        <span className="prewrap">{tool.error}</span>
      </div>
    )}
  </div>
}

export function TraceConsolePage() {
  const { runId = '' } = useParams()
  const session = useSession()
  const api = session.api

  const [overview, setOverview] = useState<TraceOverview | null>(null)
  const [overviewState, setOverviewState] = useState<LoadState>('loading')
  const [selectedAttempt, setSelectedAttempt] = useState<number | null>(null)
  const [attemptResult, setAttemptResult] = useState<AttemptResult | null>(null)
  const [reloadToken, setReloadToken] = useState(0)

  const [expandedTools, setExpandedTools] = useState<Set<string>>(new Set())
  const [focusToolId, setFocusToolId] = useState<string | null>(null)
  const [focusKnowledgeId, setFocusKnowledgeId] = useState<string | null>(null)

  const [checkpointDetail, setCheckpointDetail] = useState<CheckpointDetail | null>(null)
  const [checkpointDetailState, setCheckpointDetailState] = useState<LoadState>('idle')
  const [checkpointDetailError, setCheckpointDetailError] = useState('')
  const attemptRef = useRef<number | null>(null)
  const overviewRequest = useRef(0)
  const attemptRequest = useRef(0)

  // 只展示属于当前 Run 的总览；切换 Run 时旧数据立即视为未加载。
  const currentOverview = overview && overview.run.run_id === runId ? overview : null
  const overviewViewState: LoadState = currentOverview
    ? 'loaded'
    : overviewState === 'loaded'
      ? 'loading'
      : overviewState
  // 详情按 (Attempt) 归属判断：请求未返回前一律视为 loading，
  // 因此切换 Attempt 不会渲染上一次尝试的数据。
  const attemptViewState: LoadState = selectedAttempt === null
    ? 'idle'
    : attemptResult?.attempt === selectedAttempt
      ? attemptResult.state
      : 'loading'
  const attemptData = attemptResult !== null
    && attemptResult.attempt === selectedAttempt
    && attemptResult.state === 'loaded'
    ? attemptResult.data
    : null
  const attemptState = attemptViewState

  useEffect(() => {
    if (!runId) return
    const controller = new AbortController()
    const requestId = overviewRequest.current + 1
    overviewRequest.current = requestId
    getRunTrace(api, runId, controller.signal)
      .then((data) => {
        if (controller.signal.aborted || overviewRequest.current !== requestId) return
        setOverview(data)
        setOverviewState('loaded')
        const latest = data.attempts[data.attempts.length - 1]
        setSelectedAttempt(latest ? latest.attempt : null)
      })
      .catch((error) => {
        if (controller.signal.aborted || overviewRequest.current !== requestId) return
        setOverviewState(stateForError(error))
      })
    return () => controller.abort()
  }, [api, runId, reloadToken])

  const overviewRunId = currentOverview?.run.run_id ?? null

  useEffect(() => {
    attemptRef.current = selectedAttempt
    if (!runId || selectedAttempt === null || overviewRunId !== runId) return
    const controller = new AbortController()
    const requestId = attemptRequest.current + 1
    attemptRequest.current = requestId

    const attempt = selectedAttempt
    const load = async () => {
      const [events, tools, knowledge, approvals, modelCalls] = await Promise.all([
        listAttemptEvents(api, runId, attempt, 1, 100, controller.signal),
        listAttemptTools(api, runId, attempt, 1, 50, controller.signal),
        getAttemptKnowledge(api, runId, attempt, controller.signal),
        listAttemptApprovals(api, runId, attempt, controller.signal),
        listAttemptModelCalls(api, runId, attempt, controller.signal),
      ])
      let checkpoints: CheckpointPage | null = null
      let checkpointDenied = false
      try {
        checkpoints = await listAttemptCheckpoints(
          api, runId, attempt, 1, 20, controller.signal,
        )
      } catch (error) {
        if (error instanceof ApiError && (error.status === 403 || error.status === 404)) {
          checkpointDenied = true
        } else {
          throw error
        }
      }
      if (controller.signal.aborted || attemptRequest.current !== requestId) return
      setAttemptResult({
        attempt,
        state: 'loaded',
        data: {
          attempt,
          events,
          tools,
          knowledge,
          approvals,
          modelCalls,
          checkpoints,
          checkpointDenied,
        },
      })
    }
    load().catch((error) => {
      if (controller.signal.aborted || attemptRequest.current !== requestId) return
      setAttemptResult({ attempt, state: stateForError(error), data: null })
    })
    return () => controller.abort()
  }, [api, runId, selectedAttempt, overviewRunId, reloadToken])

  function selectAttempt(next: number) {
    setSelectedAttempt(next)
    setAttemptResult(null)
    setExpandedTools(new Set())
    setFocusToolId(null)
    setFocusKnowledgeId(null)
    setCheckpointDetail(null)
    setCheckpointDetailState('idle')
    setCheckpointDetailError('')
  }

  const attempts = currentOverview?.attempts ?? EMPTY_ATTEMPTS
  const currentAttempt: AttemptSummary | null = attempts.find(
    (item) => item.attempt === selectedAttempt,
  ) ?? null

  const timeline = useMemo(() => {
    if (!attemptData || !runId) return []
    return attemptData.events.items.map((item) => toTimelineEventFromHistory(item, runId))
  }, [attemptData, runId])

  const timelineState: TimelineState = attemptState === 'loading'
    ? 'loading'
    : attemptState === 'loaded'
      ? 'loaded'
      : attemptState === 'idle'
        ? 'idle'
        : 'error'

  function reload() {
    setReloadToken((value) => value + 1)
  }

  function toggleTool(key: string) {
    setExpandedTools((current) => {
      const next = new Set(current)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      return next
    })
  }

  function openToolFromTimeline(toolId: string | null) {
    if (!toolId) return
    setFocusToolId(toolId)
    setExpandedTools((current) => new Set(current).add(toolId))
  }

  async function openCheckpoint(checkpointId: string) {
    if (!runId || selectedAttempt === null) return
    const attempt = selectedAttempt
    setCheckpointDetailState('loading')
    setCheckpointDetailError('')
    try {
      const detail = await getAttemptCheckpoint(api, runId, attempt, checkpointId)
      if (attemptRef.current !== attempt) return
      setCheckpointDetail(detail)
      setCheckpointDetailState('loaded')
    } catch (error) {
      if (attemptRef.current !== attempt) return
      setCheckpointDetail(null)
      setCheckpointDetailState(stateForError(error))
      setCheckpointDetailError(errorMessage(error))
    }
  }

  if (!currentOverview) {
    return <>
      <header className="page-heading">
        <div><h1>执行轨迹</h1><p className="muted">Run {runId}</p></div>
        <Link className="button" to="/agent">返回 Agent</Link>
      </header>
      <section className="panel trace-page">
        <div className={`trace-status trace-${overviewState}`} data-testid="trace-overview-state">
          {STATE_TEXT[overviewViewState] || '正在加载…'}
          {overviewViewState !== 'loading' && overviewViewState !== 'idle' && (
            <button type="button" onClick={reload} data-testid="trace-reload">重新加载</button>
          )}
        </div>
      </section>
    </>
  }

  const run = currentOverview.run
  const totals = currentOverview.totals

  return <>
    <header className="page-heading">
      <div>
        <h1>执行轨迹</h1>
        <p className="muted">只读回放：事件、工具、引用、审批、Token 与 Checkpoint，均来自后端持久化数据。</p>
      </div>
      <div className="trace-head-actions">
        <button type="button" onClick={reload} data-testid="trace-reload">刷新</button>
        <Link className="button" to="/agent">返回 Agent</Link>
      </div>
    </header>

    <section className="panel trace-page" aria-label="Run 基本信息">
      <div className="trace-run-head">
        <span className={`run-badge run-${run.status}`} data-testid="trace-run-status">
          {statusLabel(run.status)}
        </span>
        <span className="trace-muted" data-testid="trace-run-attempt">当前尝试 {run.attempt}</span>
        <span className="trace-muted">Run {run.run_id}</span>
        {run.ticket_id && (
          <Link to={`/tickets/${run.ticket_id}`} data-testid="trace-ticket-link">关联工单</Link>
        )}
      </div>
      <div className="bubble user-bubble prewrap" data-testid="trace-run-message">{run.message}</div>
      <div className="trace-kv">
        <span>创建</span><span>{formatDateTime(run.created_at)}</span>
        <span>开始</span><span>{formatDateTime(run.started_at)}</span>
        <span>结束</span><span>{formatDateTime(run.finished_at)}</span>
        <span>线程</span><code>{run.thread_id}</code>
        <span>结果</span><span>{run.result_available ? '已生成回答' : '暂无回答'}</span>
      </div>
      {run.error && (
        <div className="notice notice-error" data-testid="trace-run-error">
          <span className="notice-label">失败原因</span>
          <span className="prewrap">{run.error}</span>
        </div>
      )}
    </section>

    <section className="panel trace-page" aria-label="Token 与耗时统计">
      <h2>Token 与耗时</h2>
      <div className="trace-stats">
        <div className="trace-stat">
          <span className="trace-label">Run 总耗时</span>
          <strong data-testid="trace-run-duration">{formatWindow(totals.run_duration)}</strong>
        </div>
        <div className="trace-stat">
          <span className="trace-label">Token（输入 / 输出 / 总计）</span>
          <strong data-testid="trace-tokens">{formatTokens(totals.tokens)}</strong>
          <span className="trace-muted">{formatTokenDetail(totals.tokens)}</span>
        </div>
        <div className="trace-stat">
          <span className="trace-label">模型调用</span>
          <strong data-testid="trace-model-calls">{totals.model_calls} 次</strong>
          <span className="trace-muted" data-testid="trace-total-model-duration">
            耗时 {formatAggregate(totals.model_duration)}
          </span>
        </div>
        <div className="trace-stat">
          <span className="trace-label">Tool 调用</span>
          <strong data-testid="trace-tool-count">{totals.tool_calls} 次</strong>
          <span className="trace-muted">耗时 {formatAggregate(totals.tool_duration)}</span>
        </div>
        <div className="trace-stat">
          <span className="trace-label">知识检索</span>
          <strong data-testid="trace-knowledge-count">{totals.knowledge_searches} 次</strong>
          <span className="trace-muted">耗时 {formatAggregate(totals.knowledge_duration)}</span>
        </div>
        <div className="trace-stat">
          <span className="trace-label">节点 / 审批 / 引用</span>
          <strong data-testid="trace-other-counts">
            {totals.steps} / {totals.approvals} / {totals.citations}
          </strong>
          <span className="trace-muted">节点 / 审批 / 引用</span>
        </div>
      </div>
    </section>

    <section className="panel trace-page" aria-label="Attempt 历史">
      <h2>执行尝试</h2>
      {attempts.length === 0 && (
        <div className="trace-status" data-testid="trace-attempts-empty">
          该 Run 还没有开始执行，暂无 Attempt。
        </div>
      )}
      <div className="trace-attempts">
        {attempts.map((attempt) => (
          <button
            key={attempt.attempt}
            type="button"
            className={`trace-attempt${attempt.attempt === selectedAttempt ? ' active' : ''}`}
            data-testid={`trace-attempt-${attempt.attempt}`}
            aria-pressed={attempt.attempt === selectedAttempt}
            onClick={() => selectAttempt(attempt.attempt)}
          >
            <span>{attemptTitle(attempt)}</span>
            <span className="trace-muted">{statusLabel(attempt.status)}</span>
          </button>
        ))}
      </div>
    </section>

    {attemptState !== 'loaded' && (
      <section className="panel trace-page">
        <div className={`trace-status trace-${attemptState}`} data-testid="trace-attempt-state">
          {STATE_TEXT[attemptState] || '正在加载…'}
          {(attemptState === 'error' || attemptState === 'forbidden') && (
            <button type="button" onClick={reload}>重新加载</button>
          )}
        </div>
      </section>
    )}

    {currentAttempt && (
      <section className="panel trace-page" aria-label="当前 Attempt 统计">
        <h2>第 {currentAttempt.attempt} 次尝试</h2>
        <div className="trace-stats">
          <div className="trace-stat">
            <span className="trace-label">状态</span>
            <strong data-testid="trace-attempt-status">{statusLabel(currentAttempt.status)}</strong>
          </div>
          <div className="trace-stat">
            <span className="trace-label">Attempt 耗时</span>
            <strong data-testid="trace-attempt-duration">{formatWindow(currentAttempt.duration)}</strong>
          </div>
          <div className="trace-stat">
            <span className="trace-label">Token</span>
            <strong data-testid="trace-attempt-tokens">{formatTokens(currentAttempt.tokens)}</strong>
          </div>
          <div className="trace-stat">
            <span className="trace-label">模型 / Tool / 检索耗时</span>
            <strong data-testid="trace-attempt-durations">
              {formatAggregate(currentAttempt.model_duration)} · {formatAggregate(currentAttempt.tool_duration)} · {formatAggregate(currentAttempt.knowledge_duration)}
            </strong>
          </div>
        </div>
        {currentAttempt.error && (
          <div className="notice notice-error">
            <span className="notice-label">该次尝试失败原因（不会被后续尝试覆盖）</span>
            <span className="prewrap">{currentAttempt.error}</span>
          </div>
        )}
      </section>
    )}

    {attemptData && attemptState === 'loaded' && (
      <div className="trace-detail" data-testid="trace-attempt-detail" data-attempt={attemptData.attempt}>
        <section className="panel trace-page" aria-label="执行时间线">
          <h2>执行时间线</h2>
          <RunEventTimeline
            timeline={timeline}
            state={timelineState}
            conflicts={[]}
            rejectedRunIds={[]}
            hasRunId
            onReload={reload}
            testId="trace-timeline"
            onSelectTool={openToolFromTimeline}
            onSelectKnowledge={(searchId) => setFocusKnowledgeId(searchId)}
          />
          {attemptData.events.total > attemptData.events.items.length && (
            <div className="trace-muted" data-testid="trace-events-truncated">
              仅展示前 {attemptData.events.items.length} / {attemptData.events.total} 条事件。
            </div>
          )}
        </section>

        <section className="panel trace-page" aria-label="Tool 调用详情">
          <h2>Tool 调用（{attemptData.tools.total}）</h2>
          {attemptData.tools.items.length === 0 && (
            <div className="trace-status" data-testid="trace-tools-empty">该次尝试没有 Tool 调用。</div>
          )}
          {attemptData.tools.items.map((tool, index) => {
            const key = tool.tool_id ?? `index-${index}`
            const expanded = expandedTools.has(key)
            return <div
              key={key}
              className={`trace-item${focusToolId && focusToolId === tool.tool_id ? ' focused' : ''}`}
            >
              <button
                type="button"
                className="trace-item-toggle"
                data-testid={`trace-tool-toggle-${index}`}
                aria-expanded={expanded}
                onClick={() => toggleTool(key)}
              >
                {expanded ? '收起' : '展开'} · {tool.tool_name}
              </button>
              {expanded && <ToolPanel tool={tool} index={index} />}
            </div>
          })}
        </section>

        <section className="panel trace-page" aria-label="RAG 检索与引用">
          <h2>RAG 检索（{attemptData.knowledge.searches.length}）</h2>
          {attemptData.knowledge.searches.length === 0 && (
            <div className="trace-status" data-testid="trace-knowledge-empty">
              该次尝试没有知识库检索。
            </div>
          )}
          {attemptData.knowledge.searches.map((search, index) => (
            <div
              key={search.knowledge_search_id}
              className={`trace-card${focusKnowledgeId === search.knowledge_search_id ? ' focused' : ''}`}
              data-testid={`trace-knowledge-search-${index}`}
            >
              <div className="trace-card-head">
                <span className="trace-tool-name">{KNOWLEDGE_STATUS_LABEL[search.status] ?? search.status}</span>
                <span className="trace-muted" data-testid={`trace-knowledge-hits-${index}`}>
                  命中 {search.hit_count ?? '—'} 条
                </span>
                <span className="trace-muted" data-testid={`trace-knowledge-duration-${index}`}>
                  耗时 {formatWindow(search.duration)}
                </span>
              </div>
              <div className="trace-kv">
                <span>检索 ID</span><code>{search.knowledge_search_id}</code>
                <span>开始</span><span>{formatDateTime(search.started_at)}</span>
                <span>结束</span><span>{formatDateTime(search.finished_at)}</span>
              </div>
              {search.error && <div className="notice notice-error">{search.error}</div>}
            </div>
          ))}

          <h3>引用来源（{attemptData.knowledge.citations.length}）</h3>
          {attemptData.knowledge.citations.length === 0 && (
            <div className="trace-status" data-testid="trace-citations-empty">
              该次尝试没有产生知识库引用。
            </div>
          )}
          <ul className="trace-citations">
            {attemptData.knowledge.citations.map((citation, index) => (
              <li key={citation.citation_id} data-testid={`trace-citation-${index}`}>
                {citation.accessible ? <>
                  <div className="trace-card-head">
                    <strong>{citation.document_title}</strong>
                    <span className="trace-muted">
                      页码 {citation.page_number ?? '—'} · 章节 {citation.section_title ?? '—'}
                    </span>
                  </div>
                  <div className="trace-kv">
                    <span>文档</span><code>{citation.document_id}</code>
                    <span>版本</span><code>{citation.document_version_id}</code>
                    <span>Chunk</span><code>{citation.chunk_id}</code>
                  </div>
                  <blockquote className="trace-excerpt">{citation.excerpt}</blockquote>
                </> : (
                  <div className="notice notice-warn" data-testid={`trace-citation-denied-${index}`}>
                    该引用对应的文档或版本已无权访问，已隐藏详细内容。
                  </div>
                )}
              </li>
            ))}
          </ul>
        </section>

        <section className="panel trace-page" aria-label="审批详情">
          <h2>审批（{attemptData.approvals.length}）</h2>
          {attemptData.approvals.length === 0 && (
            <div className="trace-status" data-testid="trace-approvals-empty">
              该次尝试没有关联审批。独立业务审批不会出现在 Agent Run 轨迹中。
            </div>
          )}
          {attemptData.approvals.map((approval, index) => (
            <div className="trace-card" key={approval.approval_id} data-testid={`trace-approval-${index}`}>
              <div className="trace-card-head">
                <strong>{approval.title}</strong>
                <span className="trace-tool-status" data-testid={`trace-approval-status-${index}`}>
                  {APPROVAL_STATUS_LABEL[approval.status] ?? approval.status}
                </span>
                <Link to={`/approvals?approval_id=${encodeURIComponent(approval.approval_id)}`}>
                  查看审批单
                </Link>
              </div>
              <div className="trace-kv">
                <span>审批 ID</span><code>{approval.approval_id}</code>
                <span>类型</span><span>{approval.approval_type}</span>
                <span>工具</span><span>{approval.tool_name}</span>
                <span>Tool Call</span><code>{approval.tool_call_id ?? '—'}</code>
                <span>申请人</span><code>{approval.requested_by}</code>
                <span>申请时间</span><span>{formatDateTime(approval.created_at)}</span>
                <span>决策人</span><code>{approval.decided_by ?? '—'}</code>
                <span>决策时间</span><span>{formatDateTime(approval.decided_at)}</span>
              </div>
              {approval.description && <p className="prewrap">{approval.description}</p>}
              {approval.rejection_reason && (
                <div className="notice notice-warn">
                  <span className="notice-label">拒绝原因</span>
                  <span className="prewrap">{approval.rejection_reason}</span>
                </div>
              )}
              <div className="trace-col">
                <span className="trace-label">参数快照摘要</span>
                <pre className="trace-pre" data-testid={`trace-approval-payload-${index}`}>
                  {previewJson(approval.payload_summary)}
                </pre>
              </div>
              {approval.redacted_fields > 0 && (
                <div className="notice notice-warn">已脱敏 {approval.redacted_fields} 个敏感字段</div>
              )}
              {approval.hidden_fields > 0 && (
                <div className="notice notice-muted" data-testid={`trace-approval-hidden-${index}`}>
                  {approval.hidden_fields} 个字段不在展示白名单内，已隐藏
                </div>
              )}
              {approval.truncated && (
                <div className="notice notice-warn" data-testid={`trace-approval-truncated-${index}`}>
                  审批文本过长，已截断展示
                </div>
              )}
            </div>
          ))}
        </section>

        <section className="panel trace-page" aria-label="模型调用与 Token">
          <h2>模型调用（{attemptData.modelCalls.items.length}）</h2>
          <div className="trace-kv">
            <span>Token</span>
            <span data-testid="trace-model-tokens">{formatTokenDetail(attemptData.modelCalls.tokens)}</span>
            <span>调用耗时</span>
            <span data-testid="trace-model-duration">{formatAggregate(attemptData.modelCalls.duration)}</span>
          </div>
          {attemptData.modelCalls.items.length === 0 && (
            <div className="trace-status" data-testid="trace-model-calls-empty">
              该次尝试没有可用的模型调用统计。
            </div>
          )}
          {attemptData.modelCalls.items.map((call, index) => (
            <div className="trace-card" key={call.call_id} data-testid={`trace-model-call-${index}`}>
              <div className="trace-card-head">
                <span className="trace-tool-name">{call.model_name ?? '模型未知'}</span>
                <span className="trace-muted">{call.node_name ?? '节点未知'}</span>
                <span className="trace-muted">{call.status}</span>
                <span className="trace-muted">耗时 {formatWindow(call.duration)}</span>
              </div>
              <div className="trace-kv">
                <span>调用 ID</span><code>{call.call_id}</code>
                <span>Token（输入 / 输出 / 总计）</span>
                <span data-testid={`trace-model-call-tokens-${index}`}>{formatTokens(call.tokens)}</span>
                <span>开始</span><span>{formatDateTime(call.started_at)}</span>
                <span>结束</span><span>{formatDateTime(call.finished_at)}</span>
              </div>
              {call.error_type && <div className="notice notice-error">{call.error_type}</div>}
            </div>
          ))}
        </section>

        <section className="panel trace-page" aria-label="Checkpoint 只读查看">
          <h2>Checkpoint 状态</h2>
          {attemptData.checkpointDenied ? (
            <div className="notice notice-warn" data-testid="trace-checkpoint-denied">
              没有查看 Checkpoint 原始状态摘要的权限（需要独立的 Checkpoint 查看权限）。
            </div>
          ) : null}
          {attemptData.checkpoints && attemptData.checkpoints.items.length === 0 && (
            <div className="trace-status" data-testid="trace-checkpoints-empty">
              该次尝试没有 Checkpoint。
            </div>
          )}
          {attemptData.checkpoints && attemptData.checkpoints.items.map((checkpoint, index) => (
            <div className="trace-card" key={checkpoint.checkpoint_id} data-testid={`trace-checkpoint-${index}`}>
              <div className="trace-card-head">
                <code>{checkpoint.checkpoint_id}</code>
                <span className="trace-muted">步骤 {checkpoint.step ?? '—'}</span>
                <span className="trace-muted">
                  {checkpoint.source ? (CHECKPOINT_SOURCE_LABEL[checkpoint.source] ?? checkpoint.source) : '来源未知'}
                </span>
                <span className="trace-muted">{formatDateTime(checkpoint.created_at)}</span>
                <button
                  type="button"
                  data-testid={`trace-checkpoint-open-${index}`}
                  onClick={() => openCheckpoint(checkpoint.checkpoint_id)}
                >
                  查看安全摘要
                </button>
              </div>
              <div className="trace-kv">
                <span>父 Checkpoint</span><code>{checkpoint.parent_checkpoint_id ?? '—'}</code>
                <span>Namespace</span><code>{checkpoint.checkpoint_ns}</code>
              </div>
            </div>
          ))}
          {attemptData.checkpoints && attemptData.checkpoints.total > attemptData.checkpoints.items.length && (
            <div className="trace-muted">
              仅展示最新 {attemptData.checkpoints.items.length} / {attemptData.checkpoints.total} 个 Checkpoint。
            </div>
          )}

          {checkpointDetailState !== 'idle' && (
            <div className="trace-checkpoint-detail" data-testid="trace-checkpoint-detail">
              {checkpointDetailState === 'loading' && <div className="trace-status">正在加载 Checkpoint 摘要…</div>}
              {checkpointDetailState === 'forbidden' && (
                <div className="notice notice-warn" data-testid="trace-checkpoint-detail-denied">
                  没有查看该 Checkpoint 的权限。
                </div>
              )}
              {checkpointDetailState === 'notfound' && (
                <div className="notice notice-warn">Checkpoint 不存在或不属于当前尝试。</div>
              )}
              {checkpointDetailState === 'error' && (
                <div className="notice notice-error">
                  Checkpoint 加载失败：{checkpointDetailError || '请稍后重试'}
                </div>
              )}
              {checkpointDetailState === 'loaded' && checkpointDetail && <>
                <h3>安全状态摘要</h3>
                <div className="trace-kv">
                  <span>Checkpoint</span><code>{checkpointDetail.checkpoint_id}</code>
                  <span>线程</span><code>{checkpointDetail.thread_id}</code>
                  <span>步骤</span><span>{checkpointDetail.step ?? '—'}</span>
                  <span>来源</span><span>{checkpointDetail.source ?? '—'}</span>
                  <span>创建时间</span><span>{formatDateTime(checkpointDetail.created_at)}</span>
                  <span>消息通道</span>
                  <span data-testid="trace-checkpoint-messages">
                    {checkpointDetail.has_messages
                      ? `存在（${checkpointDetail.message_count ?? '数量不可用'}）`
                      : '不存在'}
                  </span>
                </div>
                <div className="trace-col">
                  <span className="trace-label">白名单状态字段</span>
                  <pre className="trace-pre" data-testid="trace-checkpoint-state">
                    {previewJson(
                      Object.fromEntries(
                        Object.entries(checkpointDetail.state).map(([key, value]) => [
                          CHECKPOINT_STATE_LABEL[key] ?? key,
                          value,
                        ]),
                      ),
                    )}
                  </pre>
                </div>
                <div className="trace-col">
                  <span className="trace-label">本次更新通道</span>
                  <span className="trace-muted" data-testid="trace-checkpoint-channels">
                    {checkpointDetail.updated_channels.join('、') || '—'}
                  </span>
                </div>
                <div className="notice notice-muted">
                  原始消息、系统 Prompt 与业务数据不在此展示；本页面不提供恢复、编辑或删除 Checkpoint 的操作。
                </div>
              </>}
            </div>
          )}
        </section>
      </div>
    )}
  </>
}

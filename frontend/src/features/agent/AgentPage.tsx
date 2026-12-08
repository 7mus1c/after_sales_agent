import type { FormEvent } from 'react'
import { Link } from 'react-router'
import { CitationList } from '../knowledge/CitationList'
import { useAgentChat } from './chat'
import { RunEventTimeline } from './RunEventTimeline'
import {
  PHASE_CAPTION,
  connectionChip,
  showConnectionChip,
  canCancel,
  canResend,
  canRetry,
  collectNotices,
  entryBody,
  phaseIndicator,
  runBadge,
} from './RunStatusPanel'
import './agent.css'

export function AgentPage() {
  const { entries, busy, draft, setDraft, send, retry, resend, cancel, activeOps, reloadTimeline } = useAgentChat()

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const message = draft.trim()
    if (message && send(message)) setDraft('')
  }

  return <>
    <header className="page-heading">
      <div><h1>Agent 助手</h1><p className="muted">每条消息独立处理，请在消息中提供所需的工单信息。</p></div>
      <Link className="button" to="/tickets">查看工单</Link>
    </header>
    <section className="panel chat-panel" aria-label="Agent 对话">
      <div className="chat-history" role="log" aria-label="消息记录">
        {entries.length === 0 && <div className="empty">
          <h2>你想处理什么工单？</h2>
          <button onClick={() => setDraft('查询我的工单')}>查询我的工单</button>
        </div>}
        {entries.map((entry) => {
          const badge = runBadge(entry)
          const nodes = phaseIndicator(entry.runStatus)
          const body = entryBody(entry)
          const notices = collectNotices(entry)
          const op = activeOps[entry.id]
          return <div key={entry.id} className="chat-turn" data-entry-id={entry.id}>
            <div className="run-meta">
              <span className={`run-badge ${badge.kind}`} data-testid={`run-badge-${entry.id}`}>{badge.text}</span>
              {/* SSE 连接状态仅在 Run 已创建（或仍处于提交在途）时展示；
                  创建失败/结果未知/本地停止的条目不渲染，避免误导为订阅异常。 */}
              {showConnectionChip(entry) && (
                <span
                  className={`conn-chip conn-${entry.connection}`}
                  data-testid={`conn-chip-${entry.id}`}
                  title={connectionChip(entry).hint}
                >
                  {connectionChip(entry).text}
                </span>
              )}
              {entry.attempt !== undefined && (
                <span className="run-attempt" data-testid={`attempt-${entry.id}`}>第 {entry.attempt} 次尝试</span>
              )}
              {entry.runId && (
                <Link
                  className="run-trace-link"
                  to={`/agent/runs/${encodeURIComponent(entry.runId)}`}
                  data-testid={`trace-link-${entry.id}`}
                >
                  查看执行轨迹
                </Link>
              )}
            </div>
            {nodes && <div className="phase-indicator" aria-label="运行阶段指示">
              {nodes.map((node, index) => (
                <span key={node.label + index} className="phase-wrap">
                  {index > 0 && <span className="phase-arrow" aria-hidden="true">→</span>}
                  <span className={`phase-node phase-${node.state}`}>{node.label}</span>
                </span>
              ))}
              <span className="phase-caption">{PHASE_CAPTION}</span>
            </div>}
            <div className="bubble user-bubble prewrap">{entry.message}</div>
            <div className={`bubble prewrap${entry.failed ? ' failed' : ''}`}>
              <span className="message-label">{entry.failed ? '请求未完成' : 'Agent'}</span>
              {body && (
                <span
                  className={body.kind === 'body' ? 'prewrap' : `entry-${body.kind}`}
                  data-testid={`body-${entry.id}`}
                >
                  {body.text}
                </span>
              )}
            </div>
            {!entry.failed && entry.citations && entry.citations.length > 0 && (
              <CitationList citations={entry.citations} />
            )}
            <RunEventTimeline
              timeline={entry.timeline}
              state={entry.timelineState}
              conflicts={entry.timelineConflicts}
              rejectedRunIds={entry.timelineRejectedRunIds}
              hasRunId={Boolean(entry.runId)}
              onReload={() => reloadTimeline(entry.id)}
              testId={`timeline-${entry.id}`}
            />
            {notices.length > 0 && <div className="entry-notices" data-testid={`notices-${entry.id}`}>
              {notices.map((notice) => (
                <div key={notice.label} className={`notice notice-${notice.kind}`}>
                  <span className="notice-label">{notice.label}</span>
                  <span className="prewrap">{notice.text}</span>
                </div>
              ))}
            </div>}
            {(canRetry(entry) || canCancel(entry) || canResend(entry)) && (
              <div className="entry-actions" data-testid={`actions-${entry.id}`}>
                {canRetry(entry) && <button
                  data-testid={`retry-${entry.id}`}
                  disabled={op !== undefined}
                  onClick={() => retry(entry.id)}
                >
                  {op === 'retry' ? '重试中…' : '重试'}
                </button>}
                {canCancel(entry) && <button
                  data-testid={`cancel-${entry.id}`}
                  disabled={op !== undefined}
                  onClick={() => cancel(entry.id)}
                >
                  {op === 'cancel' ? '取消中…' : '取消'}
                </button>}
                {canResend(entry) && <button
                  data-testid={`resend-${entry.id}`}
                  disabled={op !== undefined}
                  onClick={() => resend(entry.id)}
                >
                  {op === 'resend' ? '确认中…' : '确认创建结果'}
                </button>}
              </div>
            )}
          </div>
        })}
      </div>
      <form className="composer" onSubmit={submit}>
        <label htmlFor="agent-message">发送消息</label>
        <textarea id="agent-message" value={draft} onChange={(event) => setDraft(event.target.value)}
          placeholder="输入工单查询或创建请求" required maxLength={5000} rows={3} />
        <button className="primary" disabled={busy || !draft.trim()}>{busy ? '处理中…' : '发送'}</button>
      </form>
    </section>
  </>
}

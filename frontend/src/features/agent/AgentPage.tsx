import type { FormEvent } from 'react'
import { Link } from 'react-router'
import { useAgentChat } from './chat'
import './agent.css'

export function AgentPage() {
  const { entries, busy, draft, setDraft, send } = useAgentChat()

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
        {entries.map((entry) => <div key={entry.id} className="chat-turn">
          <div className="bubble user-bubble prewrap">{entry.message}</div>
          <div className={`bubble prewrap${entry.failed ? ' failed' : ''}`}>
            <span className="message-label">{entry.failed ? '请求未完成' : 'Agent'}</span>
            {entry.reply ?? '正在处理…'}
          </div>
        </div>)}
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

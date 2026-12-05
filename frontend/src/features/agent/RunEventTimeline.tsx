import { useState } from 'react'
import { RUN_STATUS_LABEL } from './RunStatusPanel'
import type { RunTimelineEvent, TimelineState } from './runTimeline'

interface RunEventTimelineProps {
  timeline: RunTimelineEvent[]
  state: TimelineState
  conflicts: number[]
  rejectedRunIds: string[]
  hasRunId: boolean
  onReload: () => void
  testId?: string
}

/** Run 历史事件时间线：展示真实数据库事件（history + SSE 合并），默认折叠。 */
export function RunEventTimeline({
  timeline,
  state,
  conflicts,
  rejectedRunIds,
  hasRunId,
  onReload,
  testId,
}: RunEventTimelineProps) {
  const [open, setOpen] = useState(false)

  return (
    <div className="run-timeline" data-testid={testId}>
      <button
        type="button"
        className="timeline-toggle"
        data-testid={testId ? `${testId}-toggle` : undefined}
        onClick={() => setOpen((value) => !value)}
      >
        事件时间线（{timeline.length}）{open ? '▲ 收起' : '▼ 展开'}
      </button>
      {open && <div className="timeline-body">
        {conflicts.length > 0 && (
          <div className="notice notice-warn" data-testid="timeline-conflicts">
            当前 Run 事件数据不一致：{conflicts.map((seq) => `#${seq}`).join('、')}
          </div>
        )}
        {rejectedRunIds.length > 0 && (
          <div className="notice notice-warn" data-testid="timeline-rejected">
            收到其他 Run 的事件，已拒绝：{rejectedRunIds.join('、')}
          </div>
        )}
        {state === 'loading' && (
          <div className="timeline-status" data-testid="timeline-loading">正在加载历史事件…</div>
        )}
        {state === 'error' && (
          <div className="timeline-status timeline-error" data-testid="timeline-error">
            历史事件加载失败
            <button type="button" onClick={onReload}>重新加载</button>
          </div>
        )}
        {state === 'idle' && hasRunId && (
          <div className="timeline-status" data-testid="timeline-idle">
            <button type="button" onClick={onReload}>加载历史事件</button>
          </div>
        )}
        {state === 'loaded' && timeline.length === 0 && (
          <div className="timeline-status">暂无历史事件</div>
        )}
        <ol className="timeline-list">
          {timeline.map((event) => (
            <li key={event.seq} className={`timeline-item timeline-${event.status}`}>
              <span className={`timeline-status-badge status-${event.status}`}>
                {RUN_STATUS_LABEL[event.status]}
              </span>
              <span className="timeline-seq">#{event.seq}</span>
              <span className="timeline-attempt">尝试 {event.attempt}</span>
              <span className="timeline-time">
                {new Date(event.createdAt).toLocaleString()}
              </span>
              {event.error && <span className="timeline-error-text prewrap">{event.error}</span>}
            </li>
          ))}
        </ol>
      </div>}
    </div>
  )
}

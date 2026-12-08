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
  /** 轨迹控制台：点击 Tool 事件打开对应详情；不传则不渲染入口。 */
  onSelectTool?: (toolId: string | null) => void
  /** 轨迹控制台：点击知识检索事件打开对应详情。 */
  onSelectKnowledge?: (searchId: string | null) => void
}

const STEP_LABEL: Record<string, string> = {
  step_started: '节点开始',
  step_completed: '节点完成',
  step_failed: '节点失败',
}

/** 审批事件与 Run 状态独立：这里只是事件历史，不推断 Run 的最终状态。 */
const APPROVAL_LABEL: Record<string, string> = {
  approval_requested: '等待人工审批',
  approval_resolved: '审批已完成',
  approval_expired: '审批已过期',
  approval_cancelled: '审批已撤销',
}

/** 知识检索事件文案：只展示命中数量，不展示检索原文或内部异常。 */
function knowledgeStateLabel(event: RunTimelineEvent): string {
  if (event.eventType === 'knowledge_search_started') return '正在检索知识库'
  if (event.eventType === 'knowledge_search_completed') {
    return `检索完成，命中 ${event.hitCount ?? 0} 条`
  }
  return '检索失败，本次回答不引用知识库'
}

/**
 * Tool 事件的状态文案：明确区分「执行异常」与「执行完成但业务结果」三种情况。
 * TOOL_COMPLETED + success=null 表示业务结果未知，不等同于失败。
 */
function toolStateLabel(event: RunTimelineEvent): string {
  if (event.eventType === 'tool_started') return '执行中'
  if (event.eventType === 'tool_failed') return '执行异常'
  if (event.success === true) return '业务成功'
  if (event.success === false) return '业务失败'
  return '业务结果未知'
}

function toolStateClass(event: RunTimelineEvent): string {
  if (event.eventType === 'tool_failed') return 'tool-failed'
  if (event.eventType === 'tool_started') return 'tool-started'
  if (event.success === true) return 'tool-success'
  if (event.success === false) return 'tool-business-failed'
  return 'tool-unknown'
}

function itemClass(event: RunTimelineEvent): string {
  if (event.eventType === 'status_changed') return `timeline-item timeline-${event.status ?? 'unknown'}`
  return `timeline-item timeline-${event.eventType.replace(/_/g, '-')}`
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
  onSelectTool,
  onSelectKnowledge,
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
            <li
              key={event.seq}
              className={itemClass(event)}
              data-event-type={event.eventType}
              data-tool-id={event.toolId ?? undefined}
              data-step-id={event.stepId ?? undefined}
              data-approval-id={event.approvalId ?? undefined}
              data-knowledge-search-id={event.knowledgeSearchId ?? undefined}
            >
              {event.eventType === 'status_changed' && (
                <span className={`timeline-status-badge status-${event.status}`}>
                  {event.status ? RUN_STATUS_LABEL[event.status] : '状态未知'}
                </span>
              )}
              {event.eventType.startsWith('step_') && (
                <>
                  <span className="timeline-step-badge">
                    {STEP_LABEL[event.eventType]}
                  </span>
                  <span className="timeline-step-name">{event.stepName}</span>
                </>
              )}
              {event.eventType.startsWith('tool_') && (
                <>
                  <span className="timeline-tool-badge">工具</span>
                  <span className="timeline-tool-name">{event.toolName}</span>
                  <span className={`timeline-tool-state ${toolStateClass(event)}`}>
                    {toolStateLabel(event)}
                  </span>
                  {event.errorType && (
                    <span className="timeline-tool-error-type">{event.errorType}</span>
                  )}
                  {onSelectTool && (
                    <button
                      type="button"
                      className="timeline-detail-link"
                      data-testid={`timeline-tool-detail-${event.seq}`}
                      onClick={() => onSelectTool(event.toolId)}
                    >
                      查看工具详情
                    </button>
                  )}
                </>
              )}
              {event.eventType.startsWith('approval_') && (
                <>
                  <span className="timeline-approval-badge">审批</span>
                  <span className="timeline-approval-state">
                    {APPROVAL_LABEL[event.eventType] ?? event.eventType}
                  </span>
                  {event.approvalId && (
                    <>
                      <span className="timeline-approval-id">审批单 {event.approvalId}</span>
                      <a
                        className="timeline-approval-link"
                        href={`/approvals?approval_id=${encodeURIComponent(event.approvalId)}`}
                      >
                        查看审批
                      </a>
                    </>
                  )}
                </>
              )}
              {event.eventType.startsWith('knowledge_search_') && (
                <>
                  <span className="timeline-knowledge-badge">知识库</span>
                  <span className={`timeline-knowledge-state ${event.eventType}`}>
                    {knowledgeStateLabel(event)}
                  </span>
                  {onSelectKnowledge && (
                    <button
                      type="button"
                      className="timeline-detail-link"
                      data-testid={`timeline-knowledge-detail-${event.seq}`}
                      onClick={() => onSelectKnowledge(event.knowledgeSearchId ?? null)}
                    >
                      查看检索详情
                    </button>
                  )}
                </>
              )}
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

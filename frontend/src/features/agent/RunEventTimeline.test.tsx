// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

afterEach(() => cleanup())
import { RunEventTimeline } from './RunEventTimeline'
import type { RunTimelineEvent } from './runTimeline'

function timelineEvent(seq: number, status: RunTimelineEvent['status'], overrides: Partial<RunTimelineEvent> = {}): RunTimelineEvent {
  const base: RunTimelineEvent = {
    runId: 'run-1',
    seq,
    eventType: 'status_changed',
    status,
    attempt: 1,
    error: null,
    stepId: null,
    stepName: null,
    toolId: null,
    toolName: null,
    success: null,
    errorType: null,
    approvalId: null,
    createdAt: '2026-12-05T10:00:00.123456Z',
    source: 'sse',
  }
  return Object.assign(base, overrides)
}

function renderTimeline(overrides: Partial<Parameters<typeof RunEventTimeline>[0]> = {}) {
  const onReload = vi.fn()
  render(
    <RunEventTimeline
      timeline={[]}
      state="idle"
      conflicts={[]}
      rejectedRunIds={[]}
      hasRunId={false}
      onReload={onReload}
      testId="timeline"
      {...overrides}
    />,
  )
  return onReload
}

function expand() {
  fireEvent.click(screen.getByTestId('timeline-toggle'))
}

describe('RunEventTimeline', () => {
  it('默认折叠，不渲染事件列表', () => {
    renderTimeline({ timeline: [timelineEvent(1, 'queued')], state: 'loaded' })
    expect(screen.getByTestId('timeline-toggle').textContent).toContain('事件时间线（1）')
    expect(screen.queryByRole('list')).toBeNull()
  })

  it('展开后按 seq 升序显示状态、attempt、时间', () => {
    renderTimeline({
      timeline: [
        timelineEvent(1, 'queued'),
        timelineEvent(2, 'running', { attempt: 2, createdAt: '2026-12-05T10:05:00.000Z' }),
      ],
      state: 'loaded',
    })
    expand()
    const items = screen.getAllByRole('listitem')
    expect(items).toHaveLength(2)
    expect(items[0].textContent).toContain('排队中')
    expect(items[0].textContent).toContain('#1')
    expect(items[1].textContent).toContain('执行中')
    expect(items[1].textContent).toContain('尝试 2')
    expect(items[1].textContent).not.toContain('10:00:00')
  })

  it('failed 事件显示 error 详情', () => {
    renderTimeline({
      timeline: [timelineEvent(1, 'failed', { error: '模型不可用' })],
      state: 'loaded',
    })
    expand()
    expect(screen.getByText('模型不可用')).toBeDefined()
  })

  it('终态与运行中状态使用不同视觉类名', () => {
    renderTimeline({
      timeline: [timelineEvent(1, 'completed'), timelineEvent(2, 'failed')],
      state: 'loaded',
    })
    expand()
    expect(screen.getByText('已完成').className).not.toBe(screen.getByText('执行失败').className)
  })

  it('loading 状态显示加载提示且已有事件仍然可见', () => {
    renderTimeline({ timeline: [timelineEvent(1, 'running')], state: 'loading' })
    expand()
    expect(screen.getByTestId('timeline-loading').textContent).toContain('正在加载历史事件…')
    expect(screen.getAllByRole('listitem')).toHaveLength(1)
  })

  it('loaded 且无事件显示暂无历史事件', () => {
    renderTimeline({ state: 'loaded' })
    expand()
    expect(screen.getByText('暂无历史事件')).toBeDefined()
  })

  it('error 状态显示重新加载按钮并触发回调', () => {
    const onReload = renderTimeline({ state: 'error', hasRunId: true })
    expand()
    fireEvent.click(screen.getByText('重新加载'))
    expect(onReload).toHaveBeenCalledTimes(1)
  })

  it('idle 且有 runId 时显示加载历史事件入口', () => {
    const onReload = renderTimeline({ state: 'idle', hasRunId: true })
    expand()
    fireEvent.click(screen.getByText('加载历史事件'))
    expect(onReload).toHaveBeenCalledTimes(1)
  })

  it('idle 且无 runId 时不显示加载入口', () => {
    renderTimeline({ state: 'idle', hasRunId: false })
    expand()
    expect(screen.queryByText('加载历史事件')).toBeNull()
  })

  it('展示内容冲突提示', () => {
    renderTimeline({ state: 'loaded', conflicts: [3, 7] })
    expand()
    expect(screen.getByTestId('timeline-conflicts').textContent).toBe('当前 Run 事件数据不一致：#3、#7')
  })

  it('展示跨 Run 拒绝提示', () => {
    renderTimeline({ state: 'loaded', rejectedRunIds: ['run-x'] })
    expand()
    expect(screen.getByTestId('timeline-rejected').textContent).toBe('收到其他 Run 的事件，已拒绝：run-x')
  })
})

function toolEvent(
  seq: number,
  eventType: 'tool_started' | 'tool_completed' | 'tool_failed',
  overrides: Partial<RunTimelineEvent> = {},
): RunTimelineEvent {
  const base: RunTimelineEvent = {
    runId: 'run-1',
    seq,
    eventType,
    status: null,
    attempt: 1,
    error: null,
    stepId: null,
    stepName: null,
    toolId: 'tool-1',
    toolName: 'get_ticket_tool',
    success: null,
    errorType: null,
    approvalId: null,
    createdAt: '2026-12-05T10:00:00.123456Z',
    source: 'sse',
  }
  return Object.assign(base, overrides)
}

describe('RunEventTimeline 审批事件', () => {
  const APPROVAL_ID = '33333333-3333-3333-3333-333333333333'

  function approvalEvent(
    seq: number,
    eventType: 'approval_requested' | 'approval_resolved' | 'approval_expired' | 'approval_cancelled',
    overrides: Partial<RunTimelineEvent> = {},
  ): RunTimelineEvent {
    return timelineEvent(seq, null, { eventType, approvalId: APPROVAL_ID, ...overrides })
  }

  it('approval_requested 展示等待人工审批与审批单入口', () => {
    renderTimeline({ timeline: [approvalEvent(2, 'approval_requested')], state: 'loaded' })
    expand()
    const item = screen.getAllByRole('listitem')[0]
    expect(item.textContent).toContain('等待人工审批')
    expect(item.textContent).toContain(APPROVAL_ID)
    expect(item.textContent).toContain('尝试 1')
    expect(item.getAttribute('data-approval-id')).toBe(APPROVAL_ID)
    expect(item.getAttribute('data-event-type')).toBe('approval_requested')
    const link = screen.getByText('查看审批').closest('a')
    expect(link?.getAttribute('href')).toBe(`/approvals?approval_id=${APPROVAL_ID}`)
  })

  it('approval_resolved 展示审批已完成', () => {
    renderTimeline({ timeline: [approvalEvent(3, 'approval_resolved')], state: 'loaded' })
    expand()
    expect(screen.getAllByRole('listitem')[0].textContent).toContain('审批已完成')
  })

  it('approval_expired 展示审批已过期', () => {
    renderTimeline({ timeline: [approvalEvent(4, 'approval_expired')], state: 'loaded' })
    expand()
    expect(screen.getAllByRole('listitem')[0].textContent).toContain('审批已过期')
  })

  it('approval_cancelled 展示审批已撤销', () => {
    renderTimeline({ timeline: [approvalEvent(5, 'approval_cancelled')], state: 'loaded' })
    expand()
    expect(screen.getAllByRole('listitem')[0].textContent).toContain('审批已撤销')
  })

  it('审批事件使用独立样式，不显示成 Tool 或 Step 事件', () => {
    renderTimeline({ timeline: [approvalEvent(2, 'approval_requested')], state: 'loaded' })
    expand()
    const item = screen.getAllByRole('listitem')[0]
    expect(item.className).toContain('timeline-approval-requested')
    expect(item.textContent).not.toContain('工具')
    expect(item.textContent).not.toContain('节点开始')
  })

  it('没有 approval_id 时正常展示事件但不渲染无效入口', () => {
    renderTimeline({
      timeline: [timelineEvent(6, null, { eventType: 'approval_cancelled', approvalId: null })],
      state: 'loaded',
    })
    expand()
    const item = screen.getAllByRole('listitem')[0]
    expect(item.textContent).toContain('审批已撤销')
    expect(screen.queryByText('查看审批')).toBeNull()
  })
})

describe('RunEventTimeline Tool 事件', () => {
  it('展示工具名称与开始状态', () => {
    renderTimeline({ timeline: [toolEvent(1, 'tool_started')], state: 'loaded' })
    expand()
    const item = screen.getAllByRole('listitem')[0]
    expect(item.textContent).toContain('工具')
    expect(item.textContent).toContain('get_ticket_tool')
    expect(item.textContent).toContain('执行中')
  })

  it('TOOL_COMPLETED + success=true 显示业务成功', () => {
    renderTimeline({
      timeline: [toolEvent(1, 'tool_completed', { success: true })],
      state: 'loaded',
    })
    expand()
    expect(screen.getAllByRole('listitem')[0].textContent).toContain('业务成功')
  })

  it('TOOL_COMPLETED + success=false 显示业务失败', () => {
    renderTimeline({
      timeline: [toolEvent(1, 'tool_completed', { success: false })],
      state: 'loaded',
    })
    expand()
    const item = screen.getAllByRole('listitem')[0]
    expect(item.textContent).toContain('业务失败')
    expect(item.textContent).not.toContain('执行异常')
  })

  it('TOOL_COMPLETED + success=null 显示业务结果未知', () => {
    renderTimeline({
      timeline: [toolEvent(1, 'tool_completed', { success: null })],
      state: 'loaded',
    })
    expand()
    const item = screen.getAllByRole('listitem')[0]
    expect(item.textContent).toContain('业务结果未知')
    expect(item.textContent).not.toContain('业务失败')
  })

  it('TOOL_FAILED 显示执行异常与错误类型', () => {
    renderTimeline({
      timeline: [
        toolEvent(1, 'tool_failed', {
          errorType: 'RuntimeError',
          error: '工具执行异常，本次工具调用已中止。（RuntimeError）',
        }),
      ],
      state: 'loaded',
    })
    expand()
    const item = screen.getAllByRole('listitem')[0]
    expect(item.textContent).toContain('执行异常')
    expect(item.textContent).toContain('RuntimeError')
    expect(item.textContent).toContain('工具执行异常')
  })

  it('同名 Tool 的不同 tool_id 不被合并', () => {
    renderTimeline({
      timeline: [
        toolEvent(1, 'tool_started', { toolId: 'tool-a' }),
        toolEvent(2, 'tool_started', { toolId: 'tool-b' }),
        toolEvent(3, 'tool_completed', { toolId: 'tool-a', success: true }),
        toolEvent(4, 'tool_completed', { toolId: 'tool-b', success: false }),
      ],
      state: 'loaded',
    })
    expand()
    const items = screen.getAllByRole('listitem')
    expect(items).toHaveLength(4)
    expect(items.map((item) => item.getAttribute('data-tool-id'))).toEqual([
      'tool-a',
      'tool-b',
      'tool-a',
      'tool-b',
    ])
    expect(items[2].textContent).toContain('业务成功')
    expect(items[3].textContent).toContain('业务失败')
  })

  it('Step 事件展示节点名称与终态', () => {
    renderTimeline({
      timeline: [
        Object.assign(toolEvent(1, 'tool_started'), {
          eventType: 'step_started' as const,
          toolId: null,
          toolName: null,
          stepId: 'step-1',
          stepName: 'agent',
        }),
      ],
      state: 'loaded',
    })
    expand()
    const item = screen.getAllByRole('listitem')[0]
    expect(item.textContent).toContain('节点开始')
    expect(item.textContent).toContain('agent')
  })
})

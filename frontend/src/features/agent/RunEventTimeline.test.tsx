// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

afterEach(() => cleanup())
import { RunEventTimeline } from './RunEventTimeline'
import type { RunTimelineEvent } from './runTimeline'

function timelineEvent(seq: number, status: RunTimelineEvent['status'], overrides: Partial<RunTimelineEvent> = {}): RunTimelineEvent {
  return {
    runId: 'run-1',
    seq,
    eventType: 'status_changed',
    status,
    attempt: 1,
    error: null,
    createdAt: '2026-12-05T10:00:00.123456Z',
    source: 'sse',
    ...overrides,
  }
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

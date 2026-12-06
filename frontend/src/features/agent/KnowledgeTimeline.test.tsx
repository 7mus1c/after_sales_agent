// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { RunEventTimeline } from './RunEventTimeline'
import type { RunTimelineEvent } from './runTimeline'

function event(
  seq: number,
  eventType: RunTimelineEvent['eventType'],
  overrides: Partial<RunTimelineEvent> = {},
): RunTimelineEvent {
  return {
    runId: 'run-1',
    seq,
    eventType,
    status: null,
    attempt: 1,
    error: null,
    stepId: null,
    stepName: null,
    toolId: null,
    toolName: null,
    success: null,
    errorType: null,
    approvalId: null,
    knowledgeSearchId: 'search-1',
    hitCount: null,
    createdAt: '2026-12-07T10:00:00Z',
    source: 'history',
    ...overrides,
  }
}

function renderTimeline(timeline: RunTimelineEvent[]) {
  return render(
    <RunEventTimeline
      timeline={timeline}
      state="loaded"
      conflicts={[]}
      rejectedRunIds={[]}
      hasRunId
      onReload={vi.fn()}
      testId="timeline"
    />,
  )
}

afterEach(cleanup)

describe('RunEventTimeline 知识检索事件', () => {
  it('展示开始与完成事件及命中数量', () => {
    renderTimeline([
      event(1, 'knowledge_search_started'),
      event(2, 'knowledge_search_completed', { hitCount: 3 }),
    ])
    fireEvent.click(screen.getByTestId('timeline-toggle'))

    expect(screen.getByText('正在检索知识库')).toBeTruthy()
    expect(screen.getByText('检索完成，命中 3 条')).toBeTruthy()
    expect(screen.getByText('#1').closest('li')?.getAttribute('data-knowledge-search-id'))
      .toBe('search-1')
  })

  it('失败事件给出安全文案，不展示原始错误堆栈', () => {
    renderTimeline([
      event(1, 'knowledge_search_failed', { error: '知识库检索失败。' }),
    ])
    fireEvent.click(screen.getByTestId('timeline-toggle'))

    expect(screen.getByText('检索失败，本次回答不引用知识库')).toBeTruthy()
    expect(screen.getByText('知识库检索失败。')).toBeTruthy()
  })
})

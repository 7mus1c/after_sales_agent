import { describe, expect, it } from 'vitest'
import type { AttemptSummary, DurationWindow, TokenUsage } from './api'
import {
  TOOL_STATUS_LABEL,
  attemptTitle,
  formatAggregate,
  formatTokens,
  formatWindow,
  previewJson,
} from './traceView'

function window_(overrides: Partial<DurationWindow> = {}): DurationWindow {
  return {
    started_at: '2026-12-08T09:00:00Z',
    finished_at: '2026-12-08T09:00:01Z',
    duration_ms: 5,
    complete: true,
    ...overrides,
  }
}

function usage(overrides: Partial<TokenUsage> = {}): TokenUsage {
  return {
    available: true,
    input_tokens: 10,
    output_tokens: 4,
    total_tokens: 14,
    calls: 1,
    calls_without_usage: 0,
    ...overrides,
  }
}

describe('traceView', () => {
  it('缺少结束事件时耗时显示 incomplete，不伪装成 0ms', () => {
    expect(formatWindow(window_({ duration_ms: null, complete: false }))).toBe('incomplete')
    expect(formatWindow(window_())).toBe('5 ms')
  })

  it('聚合耗时包含未完成记录时明确标注数量', () => {
    expect(formatAggregate({
      total_ms: 12,
      item_count: 2,
      incomplete_count: 1,
      complete: false,
    })).toBe('incomplete（1/2 条缺少结束事件）')
    expect(formatAggregate({
      total_ms: null,
      item_count: 0,
      incomplete_count: 0,
      complete: false,
    })).toBe('—')
  })

  it('没有 Provider 用量时显示 unavailable，不显示 0', () => {
    expect(formatTokens(usage({
      available: false,
      input_tokens: null,
      output_tokens: null,
      total_tokens: null,
      calls_without_usage: 1,
    }))).toBe('unavailable')
    expect(formatTokens(usage())).toBe('10 / 4 / 14')
  })

  it('预览 JSON 只输出文本，不做 HTML 注入', () => {
    expect(previewJson({ title: '<script>alert(1)</script>' })).toContain('<script>')
    expect(previewJson(undefined)).toBe('—')
  })

  it('Attempt 标题标注重试、恢复与审批等待', () => {
    const attempt = {
      attempt: 1,
      retried: true,
      superseded_by: 2,
      recovered: true,
      has_approval_wait: true,
    } as AttemptSummary
    expect(attemptTitle(attempt)).toContain('已被第 2 次重试')
    expect(attemptTitle(attempt)).toContain('崩溃恢复')
    expect(attemptTitle(attempt)).toContain('审批等待')
  })

  it('Tool 状态文案区分执行异常与业务结果未知', () => {
    expect(TOOL_STATUS_LABEL.failed).toContain('执行异常')
    expect(TOOL_STATUS_LABEL.unknown_result).toContain('业务结果未知')
    expect(TOOL_STATUS_LABEL.business_failed).toContain('业务失败')
  })
})

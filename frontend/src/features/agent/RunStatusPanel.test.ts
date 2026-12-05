import { describe, expect, it } from 'vitest'
import { ApiError } from '../../shared/http'
import {
  canCancel,
  canResend,
  canRetry,
  classifyCreationFailure,
  connectionChip,
  entryBody,
  phaseIndicator,
  runBadge,
  showConnectionChip,
} from './RunStatusPanel'
import type { ChatEntry } from './chat'
import type { RunEventStatus } from './sse/types'

const RUN = '11111111-1111-1111-1111-111111111111'

function entryOf(overrides: Partial<ChatEntry> = {}): ChatEntry {
  return {
    id: 0,
    message: '查询我的工单',
    lastSeq: 0,
    connection: 'idle',
    idempotencyKey: 'key-1',
    creationState: 'confirmed',
    timeline: [],
    timelineState: 'idle',
    timelineConflicts: [],
    timelineRejectedRunIds: [],
    ...overrides,
  }
}

describe('classifyCreationFailure', () => {
  it('明确被拒的 4xx 归为 failed', () => {
    expect(classifyCreationFailure(new ApiError('冲突', 409))).toBe('failed')
    expect(classifyCreationFailure(new ApiError('未授权', 401))).toBe('failed')
    expect(classifyCreationFailure(new ApiError('参数错误', 422))).toBe('failed')
  })

  it('429/408/5xx/网络异常保守归为 unknown', () => {
    expect(classifyCreationFailure(new ApiError('限流', 429))).toBe('unknown')
    expect(classifyCreationFailure(new ApiError('超时', 408))).toBe('unknown')
    expect(classifyCreationFailure(new ApiError('网关', 502))).toBe('unknown')
    expect(classifyCreationFailure(new ApiError('服务不可用', 503))).toBe('unknown')
    expect(classifyCreationFailure(new Error('无法连接服务'))).toBe('unknown')
  })
})

describe('phaseIndicator', () => {
  it('未确认创建时不渲染指示器', () => {
    expect(phaseIndicator(undefined)).toBeNull()
  })

  it('queued 时只有排队中是当前阶段', () => {
    const nodes = phaseIndicator('queued')
    expect(nodes?.map((node) => node.state)).toEqual(['current', 'expected', 'expected'])
  })

  it('running 时排队中为已达成', () => {
    const nodes = phaseIndicator('running')
    expect(nodes?.map((node) => node.state)).toEqual(['reached', 'current', 'expected'])
  })

  it('completed 时执行中可断言已达成', () => {
    const nodes = phaseIndicator('completed')
    expect(nodes?.map((node) => node.state)).toEqual(['reached', 'reached', 'current'])
    expect(nodes?.[2].label).toBe('已完成')
  })

  it('failed/cancelled 不得断言是否经过执行中', () => {
    expect(phaseIndicator('failed')?.[1]).toMatchObject({ label: '执行中', state: 'unconfirmed' })
    expect(phaseIndicator('cancelled')?.[1]).toMatchObject({ label: '执行中', state: 'unconfirmed' })
    expect(phaseIndicator('failed')?.[2]).toMatchObject({ label: '执行失败', state: 'current' })
    expect(phaseIndicator('cancelled')?.[2]).toMatchObject({ label: '已取消', state: 'current' })
  })
})

describe('按钮条件', () => {
  const statuses: RunEventStatus[] = ['queued', 'running', 'completed', 'failed', 'cancelled']

  it('retry 仅允许 failed Run', () => {
    for (const status of statuses) {
      expect(canRetry(entryOf({ runId: RUN, runStatus: status }))).toBe(status === 'failed')
    }
    expect(canRetry(entryOf({ runStatus: 'failed' }))).toBe(false)
  })

  it('终态不显示取消；无 runId 时仅 submitting/unknown 可停止等待', () => {
    for (const status of statuses) {
      expect(canCancel(entryOf({ runId: RUN, runStatus: status }))).toBe(
        status === 'queued' || status === 'running',
      )
    }
    expect(canCancel(entryOf({ creationState: 'submitting' }))).toBe(true)
    expect(canCancel(entryOf({ creationState: 'unknown' }))).toBe(true)
    expect(canCancel(entryOf({ creationState: 'failed' }))).toBe(false)
    expect(canCancel(entryOf({ creationState: 'stopped' }))).toBe(false)
  })

  it('resend 仅用于无 runId 且创建结果未知/失败/本地停止；409 冲突禁止重发', () => {
    for (const status of statuses) {
      expect(canResend(entryOf({ runId: RUN, runStatus: status }))).toBe(false)
    }
    expect(canResend(entryOf({ creationState: 'unknown' }))).toBe(true)
    expect(canResend(entryOf({ creationState: 'stopped' }))).toBe(true)
    expect(canResend(entryOf({ creationState: 'submitting' }))).toBe(false)
    expect(canResend(entryOf({ creationState: 'failed' }))).toBe(true)
    expect(canResend(entryOf({ creationState: 'failed', idempotencyConflict: true }))).toBe(false)
  })
})

describe('connectionChip', () => {
  it('submitting 且 connection 为 connecting 时仍显示「等待创建」', () => {
    const entry = entryOf({
      runId: undefined,
      creationState: 'submitting',
      connection: 'connecting',
    })
    expect(showConnectionChip(entry)).toBe(true)
    expect(connectionChip(entry)).toEqual({
      text: '等待创建',
      hint: '创建请求尚未返回',
    })
  })

  it('有 runId 时按真实连接状态展示', () => {
    const entry = entryOf({ runId: RUN, connection: 'connecting' })
    expect(showConnectionChip(entry)).toBe(true)
    expect(connectionChip(entry).text).toBe('连接恢复中')
    expect(connectionChip(entryOf({ runId: RUN, connection: 'error' })).text).toBe('连接异常')
  })

  it('无 runId 的 failed/unknown/stopped 不展示连接芯片', () => {
    for (const state of ['failed', 'unknown', 'stopped'] as const) {
      expect(showConnectionChip(entryOf({ creationState: state, connection: 'error' }))).toBe(false)
    }
  })
})

describe('runBadge 与 entryBody 唯一展示', () => {
  it('confirmed 使用 runStatus 徽章', () => {
    expect(runBadge(entryOf({ runId: RUN, runStatus: 'running' }))).toEqual({
      text: '执行中',
      kind: 'run-running',
    })
  })

  it('无 runId 时按 creationState 显示徽章', () => {
    expect(runBadge(entryOf({ creationState: 'submitting' })).text).toBe('提交中')
    expect(runBadge(entryOf({ creationState: 'unknown' })).text).toBe('创建结果待确认')
    expect(runBadge(entryOf({ creationState: 'failed' })).text).toBe('创建失败')
    expect(runBadge(entryOf({ creationState: 'stopped' })).text).toBe('已停止等待')
  })

  it('completed 空字符串 result 也是合法结果', () => {
    const body = entryBody(entryOf({
      runId: RUN, runStatus: 'completed', result: '', reply: '正在获取结果…',
    }))
    expect(body).toEqual({ text: '', kind: 'body' })
  })

  it('completed 等待详情时显示正在获取结果', () => {
    const body = entryBody(entryOf({
      runId: RUN, runStatus: 'completed', reply: '正在获取结果…',
    }))
    expect(body).toEqual({ text: '正在获取结果…', kind: 'body' })
  })

  it('completed 详情读取失败时正文不渲染，避免与通知重复', () => {
    const body = entryBody(entryOf({
      runId: RUN,
      runStatus: 'completed',
      reply: '已完成，但结果读取失败',
      detailError: '详情失败',
    }))
    expect(body).toBeNull()
  })

  it('failed 时正文不渲染，错误由通知区唯一展示', () => {
    const body = entryBody(entryOf({
      runId: RUN, runStatus: 'failed', error: '模型不可用', reply: '模型不可用',
    }))
    expect(body).toBeNull()
  })

  it('幂等冲突渲染专门文案，普通失败渲染错误文案', () => {
    expect(entryBody(entryOf({ creationState: 'failed', idempotencyConflict: true }))?.text)
      .toBe('该幂等键已被其他消息占用，无法使用原键重发')
    expect(entryBody(entryOf({ creationState: 'failed', reply: '创建失败' }))?.kind).toBe('error')
    expect(entryBody(entryOf({ creationState: 'unknown' }))?.kind).toBe('warn')
  })
})


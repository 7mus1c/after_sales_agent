import { useEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { ApiError, errorMessage } from '../../shared/http'
import { useSession } from '../auth/session'
import { cancelAgentRun, createAgentRun, getAgentRun, listRunEvents, retryAgentRun } from './api'
import type { AgentRunDetail } from './api'
import { AgentChatContext } from './chat'
import type { ChatEntry, UiOperationKind } from './chat'
import { classifyCreationFailure } from './RunStatusPanel'
import {
  historyResponseCommittable,
  mergeTimelineEvents,
  toTimelineEventFromHistory,
  toTimelineEventFromSse,
  unionConflictSeqs,
  unionRejectedRunIds,
} from './runTimeline'
import type { HistoryRequest } from './runTimeline'
import { subscribeRunEvents } from './sse/runEventStream'
import { TERMINAL_STATUSES } from './sse/types'
import type { RunEventPayload, SseError, Subscription } from './sse/types'

type OperationKind = 'retry' | 'cancel' | 'resend'

export function AgentChatProvider({ children }: { children: ReactNode }) {
  const { api, token, onUnauthorized } = useSession()
  const [entries, setEntries] = useState<ChatEntry[]>([])
  const [busy, setBusy] = useState(false)
  const [draft, setDraft] = useState('')
  /** activeOps Map 的只读 UI 镜像，仅用于按钮展示；互斥权威仍是 activeOps Map。 */
  const [uiActiveOps, setUiActiveOps] = useState<Record<number, UiOperationKind>>({})

  const nextId = useRef(0)
  const mountedRef = useRef(true)
  const creating = useRef(0)

  // 竞态守卫的权威状态，全部放在 ref 中，不依赖 React 闭包。
  const entriesRef = useRef<ChatEntry[]>([])
  const generations = useRef(new Map<number, number>())
  const eventRevisions = useRef(new Map<number, number>())
  const seenSeq = useRef(new Map<string, number>())
  const subscriptions = useRef(new Map<number, Subscription>())
  const controllers = useRef(new Map<number, AbortController>())
  const cancelControllers = useRef(new Map<number, AbortController>())
  const syncControllers = useRef(new Map<number, AbortController>())
  const activeOps = useRef(new Map<number, OperationKind>())
  const historyRequests = useRef(new Map<number, HistoryRequest>())
  const idempotencyKeys = useRef(new Map<number, string>())
  const messages = useRef(new Map<number, string>())

  useEffect(() => {
    const subscriptionMap = subscriptions.current
    const controllerMap = controllers.current
    const cancelMap = cancelControllers.current
    const syncMap = syncControllers.current
    const generationMap = generations.current
    const revisionMap = eventRevisions.current
    const seenMap = seenSeq.current
    const opMap = activeOps.current
    const keyMap = idempotencyKeys.current
    const messageMap = messages.current
    const historyMap = historyRequests.current
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      // 1. 先让所有在途回调失效。
      for (const [id, gen] of generationMap) {
        generationMap.set(id, gen + 1)
      }
      // 2. abort 全部请求 Controller。
      for (const controller of controllerMap.values()) controller.abort()
      for (const controller of cancelMap.values()) controller.abort()
      for (const controller of syncMap.values()) controller.abort()
      for (const request of historyMap.values()) request.controller.abort()
      // 3. 关闭全部订阅。
      for (const subscription of subscriptionMap.values()) subscription.close()
      // 4. 清空全部 Map。
      subscriptionMap.clear()
      controllerMap.clear()
      cancelMap.clear()
      syncMap.clear()
      seenMap.clear()
      revisionMap.clear()
      opMap.clear()
      keyMap.clear()
      messageMap.clear()
      historyMap.clear()
    }
  }, [])

  function isCurrent(id: number, gen: number) {
    return mountedRef.current && generations.current.get(id) === gen
  }

  function deleteIfCurrent<T>(map: Map<number, T>, id: number, expected: T) {
    if (map.get(id) === expected) map.delete(id)
  }

  function updateEntries(updater: (previous: ChatEntry[]) => ChatEntry[]) {
    entriesRef.current = updater(entriesRef.current)
    if (mountedRef.current) setEntries(entriesRef.current)
  }

  function patchEntry(
    id: number,
    runId: string | undefined,
    patch: (entry: ChatEntry) => ChatEntry,
  ) {
    updateEntries((previous) =>
      previous.map((entry) =>
        entry.id === id && (runId === undefined || entry.runId === runId)
          ? patch(entry)
          : entry,
      ),
    )
  }

  function findEntry(id: number) {
    return entriesRef.current.find((entry) => entry.id === id)
  }

  function releaseSubscription(id: number) {
    subscriptions.current.get(id)?.close()
    subscriptions.current.delete(id)
  }

  /** 订阅被永久关闭（终态/错误清理/取消成功）后，让旧回调整体失效。 */
  function invalidateGeneration(id: number) {
    generations.current.set(id, (generations.current.get(id) ?? 0) + 1)
  }

  function abortRunController(id: number) {
    const controller = controllers.current.get(id)
    if (controller) {
      controller.abort()
      deleteIfCurrent(controllers.current, id, controller)
    }
  }

  function acquireOp(id: number, op: OperationKind) {
    if (activeOps.current.has(id)) return false
    activeOps.current.set(id, op)
    setUiActiveOps((previous) => ({ ...previous, [id]: op }))
    return true
  }

  function releaseOp(id: number, op: OperationKind) {
    if (activeOps.current.get(id) === op) {
      activeOps.current.delete(id)
      setUiActiveOps((previous) => {
        if (previous[id] !== op) return previous
        const { [id]: _removed, ...rest } = previous
        return rest
      })
    }
  }

  function makeEventHandlers(
    id: number,
    runId: string,
    controller: AbortController,
    gen: number,
  ) {
    return {
      onEvent: async (event: RunEventPayload) => {
        if (!isCurrent(id, gen) || event.run_id !== runId) return
        const high = seenSeq.current.get(runId) ?? 0
        if (event.seq <= high) return

        let succeeded = false
        // 只有 status_changed 事件代表 Run 生命周期状态；
        // Step/Tool 事件只进入时间线，不修改 runStatus。
        const status = event.event_type === 'status_changed' ? event.status : null
        if (status === null) {
          succeeded = true
        } else if (status === 'completed') {
          patchEntry(id, runId, (entry) => ({
            ...entry,
            runStatus: 'completed',
            attempt: event.attempt,
            connection: 'closed',
            reply: '正在获取结果…',
          }))
          releaseSubscription(id)

          // 事件本体已接收并通过校验；详情读取只是展示补充，其成败与事件提交分离。
          try {
            const detail = await getAgentRun(api, runId, controller.signal)
            if (!isCurrent(id, gen)) return
            patchEntry(id, runId, (entry) => ({
              ...entry,
              result: detail.result ?? '',
              reply: detail.result || '已完成（无回复内容）',
              citations: detail.citations ?? [],
              failed: false,
              detailError: undefined,
            }))
          } catch {
            if (!isCurrent(id, gen)) return
            patchEntry(id, runId, (entry) => ({
              ...entry,
              detailError: '结果读取失败',
              reply: '已完成，但结果读取失败',
              failed: false,
            }))
          }
          // completed SSE 事件本身处理成功：无论详情读取成败都提交时间线并推进高水位。
          succeeded = true
          // 终态后订阅已停，abort 旧 Controller 防止残留请求继续工作。
          controller.abort()
          deleteIfCurrent(controllers.current, id, controller)
        } else if (status === 'failed') {
          patchEntry(id, runId, (entry) => ({
            ...entry,
            runStatus: 'failed',
            attempt: event.attempt,
            error: event.error ?? undefined,
            reply: event.error || 'Run 执行失败',
            failed: true,
            connection: 'closed',
          }))
          releaseSubscription(id)
          controller.abort()
          deleteIfCurrent(controllers.current, id, controller)
          succeeded = true
        } else if (status === 'cancelled') {
          patchEntry(id, runId, (entry) => ({
            ...entry,
            runStatus: 'cancelled',
            attempt: event.attempt,
            reply: '任务已取消',
            failed: false,
            connection: 'closed',
          }))
          releaseSubscription(id)
          controller.abort()
          deleteIfCurrent(controllers.current, id, controller)
          succeeded = true
        } else {
          patchEntry(id, runId, (entry) => ({
            ...entry,
            runStatus: status,
            attempt: event.attempt,
            reply:
              status === 'queued'
                ? '排队中…'
                : status === 'recovering'
                  ? '正在从检查点恢复执行…'
                  : status === 'waiting_approval'
                    ? '等待人工审批…'
                    : '执行中…',
            connection: 'live',
          }))
          succeeded = true
        }

        if (!isCurrent(id, gen) || !succeeded) return
        // 时间线合并：先读最新 entriesRef 状态纯计算，generation 复查通过后单次同步提交。
        const latest = findEntry(id)
        if (!latest || latest.runId !== runId) return
        const merged = mergeTimelineEvents(runId, latest.timeline, [toTimelineEventFromSse(event)])
        if (!isCurrent(id, gen)) return
        updateEntries((previous) => previous.map((entry) => {
          if (entry.id !== id || entry.runId !== runId) return entry
          return {
            ...entry,
            timeline: merged.events,
            timelineConflicts: unionConflicts(entry.timelineConflicts, merged.conflictSeqs),
            timelineRejectedRunIds: unionRejected(entry.timelineRejectedRunIds, merged.rejectedRunIds),
            lastSeq: Math.max(entry.lastSeq, event.seq),
          }
        }))
        eventRevisions.current.set(id, (eventRevisions.current.get(id) ?? 0) + 1)
        seenSeq.current.set(runId, event.seq)
        // 终态后订阅已永久关闭，旧回调不得再处理迟到的重放事件。
        if (status !== null && TERMINAL_STATUSES.has(status)) invalidateGeneration(id)
      },

      // 暂时性错误由 SSE Client 自行退避，这里只更新连接状态。
      onRetry: () => {
        if (!isCurrent(id, gen)) return
        patchEntry(id, runId, (entry) => ({ ...entry, connection: 'connecting' }))
      },

      onError: (error: SseError) => {
        if (!isCurrent(id, gen)) return
        if (!error.retryable || error.code === 'limit') {
          releaseSubscription(id)
          deleteIfCurrent(controllers.current, id, controller)
          patchEntry(id, runId, (entry) => ({ ...entry, connection: 'error' }))
          invalidateGeneration(id)
        }
      },

      onUnauthorized: () => {
        // 会话过期是全局事件，不受 generation 限制，必须通知 Session。
        if (!mountedRef.current) return
        releaseSubscription(id)
        deleteIfCurrent(controllers.current, id, controller)
        patchEntry(id, runId, (entry) => ({ ...entry, connection: 'error' }))
        invalidateGeneration(id)
        onUnauthorized()
      },
    }
  }

  function unionConflicts(current: number[] | undefined, added: number[]) {
    return unionConflictSeqs(current, added)
  }

  function unionRejected(current: string[] | undefined, added: string[]) {
    return unionRejectedRunIds(current, added)
  }

  /**
   * 加载 Run 历史事件时间线。
   * normal：复用同 runId 的有效 pending 请求；跳过已 loaded；替换不同 runId 的旧请求。
   * reload：用户主动触发，明确 abort 旧请求并创建新请求（即使 loading 中）。
   * 不读写 seenSeq/eventRevisions，不修改 runStatus/connection。
   */
  function loadTimeline(id: number, runId: string, mode: 'normal' | 'reload'): Promise<boolean> {
    const entry = findEntry(id)
    if (!entry || entry.runId !== runId) return Promise.resolve(false)

    if (mode === 'normal') {
      if (entry.timelineState === 'loaded') return Promise.resolve(false)
      const existing = historyRequests.current.get(id)
      if (
        existing &&
        historyResponseCommittable(mountedRef.current, historyRequests.current.get(id), existing, findEntry(id), runId)
      ) {
        return existing.promise
      }
    }

    const previous = historyRequests.current.get(id)
    if (previous) {
      previous.controller.abort()
      deleteIfCurrent(historyRequests.current, id, previous)
    }

    const controller = new AbortController()
    patchEntry(id, runId, (prev) => ({ ...prev, timelineState: 'loading' }))
    let resolveRequest!: (loaded: boolean) => void
    const promise = new Promise<boolean>((resolve) => { resolveRequest = resolve })
    const request: HistoryRequest = { runId, controller, promise }
    // 先注册到 Map，其他调用才能复用该 pending 请求（避免 single-flight 初始化竞态）。
    historyRequests.current.set(id, request)

    void (async () => {
      try {
        const items = await listRunEvents(api, runId, controller.signal)
        // 提交前守卫：mounted、Map 身份、未 abort、entry 存在、runId 匹配（与 SSE generation 解耦）。
        if (!historyResponseCommittable(mountedRef.current, historyRequests.current.get(id), request, findEntry(id), runId)) {
          resolveRequest(false)
          return
        }
        const latest = findEntry(id)
        if (!latest || latest.runId !== runId) {
          resolveRequest(false)
          return
        }
        const mapped = items.map((item) => toTimelineEventFromHistory(item, runId))
        const merged = mergeTimelineEvents(runId, latest.timeline, mapped)
        if (!historyResponseCommittable(mountedRef.current, historyRequests.current.get(id), request, findEntry(id), runId)) {
          resolveRequest(false)
          return
        }
        updateEntries((previous) => previous.map((current) => {
          if (current.id !== id || current.runId !== runId) return current
          return {
            ...current,
            timeline: merged.events,
            timelineConflicts: unionConflicts(current.timelineConflicts, merged.conflictSeqs),
            timelineRejectedRunIds: unionRejected(current.timelineRejectedRunIds, merged.rejectedRunIds),
            timelineState: 'loaded',
          }
        }))
        resolveRequest(true)
      } catch {
        if (!historyResponseCommittable(mountedRef.current, historyRequests.current.get(id), request, findEntry(id), runId)) {
          resolveRequest(false)
          return
        }
        patchEntry(id, runId, (prev) => ({ ...prev, timelineState: 'error' }))
        resolveRequest(false)
      } finally {
        // 身份检查删除：被替换的旧请求不会删除新请求的记录。
        deleteIfCurrent(historyRequests.current, id, request)
      }
    })()
    return promise
  }

  /** 手动重新加载历史事件时间线（允许替换 loading 中的请求）。 */
  function reloadTimeline(id: number) {
    const entry = findEntry(id)
    if (!entry?.runId) return
    void loadTimeline(id, entry.runId, 'reload')
  }

  /** 建立订阅：generation 递增，并以 seenSeq 高水位作为恢复起点。 */
  function subscribeToRun(id: number, runId: string, controller: AbortController) {
    const gen = (generations.current.get(id) ?? 0) + 1
    generations.current.set(id, gen)
    const subscription = subscribeRunEvents({
      runId,
      token: token ?? '',
      signal: controller.signal,
      afterSeq: seenSeq.current.get(runId),
      ...makeEventHandlers(id, runId, controller, gen),
    })
    subscriptions.current.set(id, subscription)
    // History 与 SSE 并行：不等待历史完成，失败也不影响订阅。
    void loadTimeline(id, runId, 'normal')
  }

  function startRun(id: number, message: string, key: string, controller: AbortController) {
    creating.current += 1
    setBusy(true)

    void (async () => {
      try {
        const accepted = await createAgentRun(api, message, key, controller.signal)
        if (!mountedRef.current || controllers.current.get(id) !== controller) return

        patchEntry(id, undefined, (entry) => ({
          ...entry,
          runId: accepted.run_id,
          runStatus: accepted.status,
          creationState: 'confirmed',
          idempotencyConflict: undefined,
          connection: 'connecting',
          reply: accepted.status === 'queued' ? '排队中…' : '执行中…',
        }))
        if (!seenSeq.current.has(accepted.run_id)) {
          seenSeq.current.set(accepted.run_id, 0)
        }
        subscribeToRun(id, accepted.run_id, controller)
      } catch (error) {
        if (!mountedRef.current || controller.signal.aborted) return
        // 创建结果不确定（网络/5xx/408/429）归 unknown；明确被拒归 failed。
        const kind = classifyCreationFailure(error)
        patchEntry(id, undefined, (entry) => ({
          ...entry,
          failed: kind === 'failed',
          connection: 'error',
          reply: errorMessage(error),
          creationState: kind,
          idempotencyConflict: kind === 'failed' && error instanceof ApiError && error.status === 409,
        }))
        deleteIfCurrent(controllers.current, id, controller)
      } finally {
        creating.current -= 1
        if (mountedRef.current && creating.current === 0) setBusy(false)
      }
    })()
  }

  function send(message: string) {
    if (!mountedRef.current || !token) return false
    // 创建请求在途期间的同步守卫：creating.current 在 startRun 里同步自增，
    // 因此连点不会产生第二个 ChatEntry、第二个幂等键或第二个创建请求。
    if (creating.current > 0) return false
    const id = nextId.current++
    const key = crypto.randomUUID()
    const controller = new AbortController()

    idempotencyKeys.current.set(id, key)
    messages.current.set(id, message)
    controllers.current.set(id, controller)
    generations.current.set(id, 0)
    eventRevisions.current.set(id, 0)
    updateEntries((previous) => [
      ...previous,
      {
        id,
        message,
        lastSeq: 0,
        connection: 'idle',
        idempotencyKey: key,
        creationState: 'submitting',
        reply: '正在提交…',
        timeline: [],
        timelineState: 'idle',
        timelineConflicts: [],
        timelineRejectedRunIds: [],
      },
    ])
    startRun(id, message, key, controller)
    return true
  }

  /** 创建重发：复用原 Idempotency-Key 确认创建结果，不是业务重试。 */
  function resend(id: number) {
    if (!mountedRef.current || !token) return false
    if (!acquireOp(id, 'resend')) return false

    void (async () => {
      let controller: AbortController | null = null
      try {
        const entry = findEntry(id)
        const key = idempotencyKeys.current.get(id)
        const message = messages.current.get(id)
        if (!key || !message || entry?.runId || entry?.idempotencyConflict) return

        // 固定清理顺序：失效旧回调 → 关旧订阅 → abort 旧 Controller → 身份删除 → 新建。
        invalidateGeneration(id)
        releaseSubscription(id)
        abortRunController(id)
        controller = new AbortController()
        controllers.current.set(id, controller)

        patchEntry(id, undefined, (prev) => ({
          ...prev,
          creationState: 'submitting',
          failed: false,
          connection: 'connecting',
          reply: '正在确认创建结果…',
        }))

        const accepted = await createAgentRun(api, message, key, controller?.signal)
        if (!mountedRef.current || controllers.current.get(id) !== controller) return

        patchEntry(id, undefined, (prev) => ({
          ...prev,
          runId: accepted.run_id,
          runStatus: accepted.status,
          creationState: 'confirmed',
          idempotencyConflict: undefined,
          failed: false,
          error: undefined,
          connection: 'connecting',
          reply: accepted.status === 'queued' ? '排队中…' : '执行中…',
          detailError: undefined,
          cancelError: undefined,
          syncError: undefined,
        }))
        if (!seenSeq.current.has(accepted.run_id)) {
          seenSeq.current.set(accepted.run_id, 0)
        }
        subscribeToRun(id, accepted.run_id, controller)
      } catch (error) {
        if (!mountedRef.current || controller?.signal.aborted) return
        const kind = classifyCreationFailure(error)
        patchEntry(id, undefined, (entry) => ({
          ...entry,
          failed: kind === 'failed',
          connection: 'error',
          reply: errorMessage(error),
          creationState: kind,
          idempotencyConflict: kind === 'failed' && error instanceof ApiError && error.status === 409,
        }))
      } finally {
        releaseOp(id, 'resend')
      }
    })()
    return true
  }

  /** 业务重试：调用后端 retry 接口复用原 Run ID，不走创建请求。 */
  function retry(id: number) {
    if (!mountedRef.current || !token) return false
    if (!acquireOp(id, 'retry')) return false

    void (async () => {
      const entryAtStart = findEntry(id)
      const runId = entryAtStart?.runId
      let controller: AbortController | null = null
      try {
        if (!runId || entryAtStart?.runStatus !== 'failed') return

        // 重试前清理旧订阅与旧 Controller，并使旧回调失效。
        invalidateGeneration(id)
        releaseSubscription(id)
        abortRunController(id)
        controller = new AbortController()
        controllers.current.set(id, controller)

        patchEntry(id, runId, (prev) => ({
          ...prev,
          connection: 'connecting',
          reply: '正在重试…',
          syncError: undefined,
          cancelError: undefined,
        }))

        let attempt = entryAtStart.attempt ?? 0
        if (attempt < 1) {
          const detail = await getAgentRun(api, runId, controller?.signal)
          if (!mountedRef.current || controllers.current.get(id) !== controller) return
          attempt = detail.attempt
        }

        const accepted = await retryAgentRun(api, runId, attempt, controller?.signal)
        if (!mountedRef.current || controllers.current.get(id) !== controller) return

        patchEntry(id, runId, (prev) => ({
          ...prev,
          runStatus: accepted.status,
          failed: false,
          error: undefined,
          detailError: undefined,
          result: undefined,
          citations: undefined,
          connection: 'connecting',
          reply: accepted.status === 'queued' ? '排队中…' : '执行中…',
        }))
        if (controller) subscribeToRun(id, runId, controller)
      } catch (error) {
        if (!mountedRef.current) return
        if (error instanceof ApiError && error.status === 409) {
          // 409 后以 GET Detail 的权威状态协调，不凭错误文案猜测。
          const gen = generations.current.get(id) ?? 0
          const detail = await syncRunDetail(id, runId ?? '', gen)
          if (!isCurrent(id, gen)) return
          if (!detail) {
            // 权威状态同步失败：保留 failed 真实状态，连接标记为 error。
            patchEntry(id, runId ?? '', (entry) => ({
              ...entry,
              connection: 'error',
            }))
            return
          }
          if (TERMINAL_STATUSES.has(detail.status)) {
            releaseSubscription(id)
            abortRunController(id)
            patchEntry(id, runId ?? '', (entry) => ({
              ...entry,
              connection: 'closed',
              reply: terminalReplyFor(entry),
            }))
            invalidateGeneration(id)
            return
          }
          // queued / running：用当前 Controller 恢复订阅（afterSeq 延续高水位）。
          if (controller) subscribeToRun(id, runId ?? '', controller)
          return
        }
        patchEntry(id, runId ?? '', (entry) => ({
          ...entry,
          connection: 'error',
          reply: errorMessage(error),
        }))
      } finally {
        releaseOp(id, 'retry')
      }
    })()
    return true
  }

  function terminalReplyFor(entry: ChatEntry) {
    if (entry.runStatus === 'completed') return entry.result || '已完成'
    if (entry.runStatus === 'cancelled') return '任务已取消'
    if (entry.runStatus === 'failed') return entry.error || 'Run 执行失败'
    return 'Run 已结束'
  }

  /** 409 后刷新权威状态；只有仍有效的请求才能写入 syncError。 */
  function syncRunDetail(
    id: number,
    runId: string,
    gen: number,
  ): Promise<AgentRunDetail | null> {
    const revisionBefore = eventRevisions.current.get(id) ?? 0
    const previous = syncControllers.current.get(id)
    if (previous) {
      // 新请求开始前 abort 旧请求，并身份检查删除。
      previous.abort()
      deleteIfCurrent(syncControllers.current, id, previous)
    }
    const controller = new AbortController()
    syncControllers.current.set(id, controller)

    return (async () => {
      try {
        const detail = await getAgentRun(api, runId, controller.signal)
        // 提交前五重守卫：mounted、generation、revision、请求身份、未被 abort。
        if (!isCurrent(id, gen)) return null
        if (syncControllers.current.get(id) !== controller) return null
        if (controller.signal.aborted) return null
        if ((eventRevisions.current.get(id) ?? 0) !== revisionBefore) return null

        // 过期 attempt 的 Detail 直接丢弃：返回 null，调用方不得据此决策。
        const current = findEntry(id)
        if (!current || detail.attempt < (current.attempt ?? 0)) return null

        patchEntry(id, runId, (entry) => ({
          ...entry,
          runStatus: detail.status,
          attempt: detail.attempt,
          error: detail.status === 'failed' ? detail.error ?? undefined : undefined,
          result:
            detail.status === 'completed' ? detail.result ?? undefined : entry.result,
          // 只有 completed 才展示引用；失败/取消的残留引用不渲染。
          citations: detail.status === 'completed' ? detail.citations ?? [] : entry.citations,
          failed: detail.status === 'failed',
          reply:
            detail.status === 'completed'
              ? detail.result || '已完成'
              : detail.status === 'failed'
                ? detail.error || 'Run 执行失败'
                : detail.status === 'cancelled'
                  ? '任务已取消'
                  : entry.reply,
        }))
        return detail
      } catch (error) {
        // 被替换、已 abort 或 generation 已变化的旧请求，不得写入 syncError。
        if (
          !isCurrent(id, gen) ||
          syncControllers.current.get(id) !== controller ||
          controller.signal.aborted
        ) {
          return null
        }
        patchEntry(id, runId, (entry) => ({
          ...entry,
          syncError: errorMessage(error),
        }))
        return null
      } finally {
        deleteIfCurrent(syncControllers.current, id, controller)
      }
    })()
  }

  /** 取消：两个分支全程持有 activeOps 锁。 */
  function cancel(id: number) {
    if (!mountedRef.current) return
    if (!acquireOp(id, 'cancel')) return
    const gen = generations.current.get(id) ?? 0

    void (async () => {
      try {
        const entry = findEntry(id)
        const runId = entry?.runId

        if (!runId) {
          // 创建结果未知：只停止本地等待，不伪造 runStatus。
          invalidateGeneration(id)
          releaseSubscription(id)
          abortRunController(id)
          patchEntry(id, undefined, (prev) => ({
            ...prev,
            creationState: 'stopped',
            reply: '已停止等待创建结果',
            failed: false,
            connection: 'closed',
          }))
          return
        }

        if (cancelControllers.current.has(id)) return
        const cancelController = new AbortController()
        cancelControllers.current.set(id, cancelController)

        try {
          const detail = await cancelAgentRun(api, runId, cancelController.signal)
          if (!isCurrent(id, gen)) return
          patchEntry(id, runId, (prev) => ({
            ...prev,
            runStatus: detail.status,
            failed: detail.status === 'failed',
            citations: detail.status === 'completed' ? detail.citations ?? [] : prev.citations,
            reply:
              detail.status === 'cancelled'
                ? '任务已取消'
                : detail.status === 'completed'
                  ? detail.result || '已完成'
                  : detail.status === 'failed'
                    ? detail.error || 'Run 执行失败'
                    : 'Run 已结束',
            connection: 'closed',
            cancelError: undefined,
          }))
          releaseSubscription(id)
          abortRunController(id)
          invalidateGeneration(id)
        } catch (error) {
          if (!isCurrent(id, gen) || cancelController.signal.aborted) return
          if (error instanceof ApiError && error.status === 409) {
            // 409 后以 GET Detail 的权威状态协调，不凭错误文案猜测。
            const detail = await syncRunDetail(id, runId, gen)
            if (!detail || !isCurrent(id, gen)) return
            if (TERMINAL_STATUSES.has(detail.status)) {
              releaseSubscription(id)
              abortRunController(id)
              patchEntry(id, runId, (prev) => ({
                ...prev,
                connection: 'closed',
                reply: terminalReplyFor(prev),
              }))
              invalidateGeneration(id)
            }
            return
          }
          patchEntry(id, runId, (prev) => ({
            ...prev,
            cancelError: errorMessage(error),
            reply: `取消失败：${errorMessage(error)}`,
          }))
        } finally {
          deleteIfCurrent(cancelControllers.current, id, cancelController)
        }
      } finally {
        releaseOp(id, 'cancel')
      }
    })()
  }

  return (
    <AgentChatContext.Provider
      value={{ entries, busy, draft, setDraft, send, retry, resend, cancel, activeOps: uiActiveOps, reloadTimeline }}
    >
      {children}
    </AgentChatContext.Provider>
  )
}

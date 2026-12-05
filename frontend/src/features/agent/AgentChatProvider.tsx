import { useEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { errorMessage } from '../../shared/http'
import { useSession } from '../auth/session'
import { createAgentRun, getAgentRun } from './api'
import { AgentChatContext } from './chat'
import type { ChatEntry } from './chat'
import { subscribeRunEvents } from './sse/runEventStream'
import type { RunEventPayload, Subscription } from './sse/types'

export function AgentChatProvider({ children }: { children: ReactNode }) {
  const { api, token, onUnauthorized } = useSession()
  const [entries, setEntries] = useState<ChatEntry[]>([])
  const [busy, setBusy] = useState(false)
  const [draft, setDraft] = useState('')

  const nextId = useRef(0)
  const mountedRef = useRef(true)
  const creating = useRef(0)

  // 去重权威按 run_id 隔离，不依赖 React 闭包里的 entries。
  const seenSeq = useRef(new Map<string, number>())
  const subscriptions = useRef(new Map<number, Subscription>())
  const controllers = useRef(new Map<number, AbortController>())
  const idempotencyKeys = useRef(new Map<number, string>())
  const messages = useRef(new Map<number, string>())

  useEffect(() => {
    const subscriptionMap = subscriptions.current
    const controllerMap = controllers.current
    const seenMap = seenSeq.current
    const keyMap = idempotencyKeys.current
    const messageMap = messages.current
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      for (const subscription of subscriptionMap.values()) subscription.close()
      subscriptionMap.clear()
      for (const controller of controllerMap.values()) controller.abort()
      controllerMap.clear()
      seenMap.clear()
      keyMap.clear()
      messageMap.clear()
    }
  }, [])

  function patchEntry(
    id: number,
    runId: string | undefined,
    patch: (entry: ChatEntry) => ChatEntry,
  ) {
    if (!mountedRef.current) return
    setEntries((previous) =>
      previous.map((entry) =>
        entry.id === id && (runId === undefined || entry.runId === runId)
          ? patch(entry)
          : entry,
      ),
    )
  }

  function releaseSubscription(id: number) {
    subscriptions.current.get(id)?.close()
    subscriptions.current.delete(id)
  }

  function makeEventHandlers(id: number, runId: string, controller: AbortController) {
    return {
      onEvent: async (event: RunEventPayload) => {
        if (!mountedRef.current || event.run_id !== runId) return
        const high = seenSeq.current.get(runId) ?? 0
        if (event.seq <= high) return

        let succeeded = false
        if (event.status === 'completed') {
          patchEntry(id, runId, (entry) => ({
            ...entry,
            runStatus: 'completed',
            attempt: event.attempt,
            connection: 'closed',
            reply: '正在获取结果…',
          }))
          releaseSubscription(id)

          try {
            const detail = await getAgentRun(api, runId, controller.signal)
            if (!mountedRef.current || !controllers.current.has(id)) return
            patchEntry(id, runId, (entry) => ({
              ...entry,
              result: detail.result ?? '',
              reply: detail.result || '已完成（无回复内容）',
              failed: false,
              detailError: undefined,
            }))
            succeeded = true
          } catch (error) {
            if (!mountedRef.current || controller.signal.aborted) return
            patchEntry(id, runId, (entry) => ({
              ...entry,
              detailError: errorMessage(error),
              reply: '已完成，但结果读取失败',
              failed: false,
            }))
            // 详情没有成功读取，不推进本地高水位。
          } finally {
            // completed 的 Controller 必须等详情读取结束才清理。
            if (mountedRef.current) controllers.current.delete(id)
          }
        } else if (event.status === 'failed') {
          const reason = event.error || 'Run 执行失败'
          patchEntry(id, runId, (entry) => ({
            ...entry,
            runStatus: 'failed',
            attempt: event.attempt,
            error: event.error ?? undefined,
            reply: reason,
            failed: true,
            connection: 'closed',
          }))
          releaseSubscription(id)
          controllers.current.delete(id)
          succeeded = true
        } else if (event.status === 'cancelled') {
          patchEntry(id, runId, (entry) => ({
            ...entry,
            runStatus: 'cancelled',
            attempt: event.attempt,
            reply: '任务已取消',
            failed: false,
            connection: 'closed',
          }))
          releaseSubscription(id)
          controllers.current.delete(id)
          succeeded = true
        } else {
          patchEntry(id, runId, (entry) => ({
            ...entry,
            runStatus: event.status,
            attempt: event.attempt,
            reply: event.status === 'queued' ? '排队中…' : '执行中…',
            connection: 'live',
          }))
          succeeded = true
        }

        // 只有事件成功处理后才推进高水位。
        if (!succeeded) return
        seenSeq.current.set(runId, event.seq)
        patchEntry(id, runId, (entry) => ({
          ...entry,
          lastSeq: Math.max(entry.lastSeq, event.seq),
        }))
      },

      // 暂时性错误由 SSE Client 自行退避，这里只更新连接状态。
      onRetry: () => {
        patchEntry(id, runId, (entry) => ({ ...entry, connection: 'connecting' }))
      },

      onError: (error: { retryable: boolean; code: string }) => {
        if (!mountedRef.current) return
        if (!error.retryable || error.code === 'limit') {
          releaseSubscription(id)
          controllers.current.delete(id)
          patchEntry(id, runId, (entry) => ({ ...entry, connection: 'error' }))
        }
      },

      onUnauthorized: () => {
        if (!mountedRef.current) return
        releaseSubscription(id)
        controllers.current.delete(id)
        patchEntry(id, runId, (entry) => ({ ...entry, connection: 'error' }))
        onUnauthorized()
      },
    }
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
          connection: 'connecting',
          reply: accepted.status === 'queued' ? '排队中…' : '执行中…',
        }))
        seenSeq.current.set(accepted.run_id, 0)

        const handlers = makeEventHandlers(id, accepted.run_id, controller)
        const subscription = subscribeRunEvents({
          runId: accepted.run_id,
          token: token ?? '',
          signal: controller.signal,
          ...handlers,
        })
        subscriptions.current.set(id, subscription)
      } catch (error) {
        if (!mountedRef.current || controller.signal.aborted) return
        patchEntry(id, undefined, (entry) => ({
          ...entry,
          failed: true,
          connection: 'error',
          reply: errorMessage(error),
        }))
        controllers.current.delete(id)
      } finally {
        creating.current -= 1
        if (mountedRef.current && creating.current === 0) setBusy(false)
      }
    })()
  }

  function send(message: string) {
    if (!mountedRef.current || !token) return false
    const id = nextId.current++
    const key = crypto.randomUUID()
    const controller = new AbortController()

    idempotencyKeys.current.set(id, key)
    messages.current.set(id, message)
    controllers.current.set(id, controller)
    setEntries((previous) => [
      ...previous,
      {
        id,
        message,
        lastSeq: 0,
        connection: 'idle',
        idempotencyKey: key,
        reply: '正在提交…',
      },
    ])
    startRun(id, message, key, controller)
    return true
  }

  /** 重试用同一条本地消息的原始幂等键，UI 暂未接入。 */
  function retry(id: number) {
    if (!mountedRef.current || !token) return false
    const key = idempotencyKeys.current.get(id)
    const message = messages.current.get(id)
    if (!key || !message) return false

    const controller = new AbortController()
    controllers.current.set(id, controller)
    patchEntry(id, undefined, (entry) => ({
      ...entry,
      failed: false,
      connection: 'idle',
      reply: '正在提交…',
      detailError: undefined,
      error: undefined,
    }))
    startRun(id, message, key, controller)
    return true
  }

  /** 主动取消只终止创建请求或订阅，不写成业务失败。 */
  function cancel(id: number) {
    if (!mountedRef.current) return
    const controller = controllers.current.get(id)
    releaseSubscription(id)
    controllers.current.delete(id)
    controller?.abort()
    patchEntry(id, undefined, (entry) => ({
      ...entry,
      reply: '已取消',
      failed: false,
      connection: 'closed',
    }))
  }

  return (
    <AgentChatContext.Provider value={{ entries, busy, draft, setDraft, send, retry, cancel }}>
      {children}
    </AgentChatContext.Provider>
  )
}

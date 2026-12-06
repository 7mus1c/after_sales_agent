import { afterEach, describe, expect, it, vi } from 'vitest'
import { parseRetryAfter, subscribeRunEvents } from './runEventStream'
import { SseError } from './types'
import type {
  RunEventPayload,
  SseErrorCode,
  SubscribeOptions,
  Subscription,
} from './types'

const RUN_ID = '11111111-1111-1111-1111-111111111111'
const encoder = new TextEncoder()

const active: Subscription[] = []

function subscribe(
  options: Omit<SubscribeOptions, 'runId' | 'token'> &
    Partial<Pick<SubscribeOptions, 'runId' | 'token'>>,
) {
  const subscription = subscribeRunEvents({
    runId: RUN_ID,
    token: 'test-token',
    ...options,
  })
  active.push(subscription)
  return subscription
}

afterEach(() => {
  for (const subscription of active) subscription.close()
  active.length = 0
  vi.useRealTimers()
})

function bodyFrom(chunks: string[]): ReadableStream<Uint8Array> {
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk))
      controller.close()
    },
  })
}

function sseResponse(chunks: string[], headers: Record<string, string> = {}) {
  return new Response(bodyFrom(chunks), {
    status: 200,
    headers: {
      'content-type': 'text/event-stream; charset=utf-8',
      ...headers,
    },
  })
}

function eventFrame(
  seq: number,
  status: string,
  overrides: Record<string, unknown> = {},
) {
  const payload = {
    run_id: RUN_ID,
    seq,
    event_type: 'status_changed',
    status,
    attempt: 1,
    error: null,
    created_at: '2026-12-05T00:00:00Z',
    ...overrides,
  }
  return `id: ${seq}\nevent: run_event\ndata: ${JSON.stringify(payload)}\n\n`
}

function fetchStub(responses: Response[]) {
  const calls: Array<{ url: string; headers: Headers }> = []
  let index = 0
  const impl = async (input: RequestInfo | URL, init?: RequestInit) => {
    calls.push({
      url: String(input),
      headers: new Headers(init?.headers as HeadersInit),
    })
    const response = responses[Math.min(index, responses.length - 1)]
    index += 1
    return response
  }
  return { impl: impl as unknown as typeof fetch, calls }
}

async function waitFor(predicate: () => boolean, timeout = 3000) {
  const started = Date.now()
  while (!predicate()) {
    if (Date.now() - started > timeout) throw new Error('waitFor timeout')
    await new Promise((resolve) => setTimeout(resolve, 10))
  }
}

describe('parseRetryAfter', () => {
  it('解析秒数', () => {
    expect(parseRetryAfter('12', 0)).toBe(12_000)
  })

  it('解析 HTTP 日期', () => {
    expect(parseRetryAfter('Thu, 01 Jan 1970 00:00:03 GMT', 0)).toBe(3000)
  })

  it('无效值返回 null', () => {
    expect(parseRetryAfter('abc', 0)).toBeNull()
  })
})

describe('subscribeRunEvents', () => {
  it('正常接收终态事件并携带 Bearer Token', async () => {
    const { impl, calls } = fetchStub([sseResponse([eventFrame(1, 'completed')])])
    const events: RunEventPayload[] = []
    subscribe({ fetchImpl: impl, onEvent: (event) => { events.push(event) } })

    await waitFor(() => events.length === 1)
    expect(events[0]).toMatchObject({ seq: 1, status: 'completed' })
    expect(calls).toHaveLength(1)
    expect(calls[0].url).toBe(`/api/v1/agent/runs/${RUN_ID}/events/stream`)
    expect(calls[0].headers.get('Authorization')).toBe('Bearer test-token')
    expect(calls[0].headers.get('Accept')).toBe('text/event-stream')
    expect(calls[0].headers.has('Last-Event-ID')).toBe(false)
  })

  it('多个连续事件按序交付', async () => {
    const { impl } = fetchStub([
      sseResponse([eventFrame(1, 'running'), eventFrame(2, 'failed')]),
    ])
    const events: RunEventPayload[] = []
    subscribe({ fetchImpl: impl, onEvent: (event) => { events.push(event) } })

    await waitFor(() => events.length === 2)
    expect(events.map((event) => event.seq)).toEqual([1, 2])
  })

  it('重连携带 Last-Event-ID，优先于 after_seq', async () => {
    const { impl, calls } = fetchStub([
      sseResponse([eventFrame(1, 'running')]),
      sseResponse([eventFrame(2, 'completed')]),
    ])
    subscribe({ fetchImpl: impl, afterSeq: 0, onEvent: () => undefined })

    await waitFor(() => calls.length === 2)
    expect(calls[0].url).toContain('after_seq=0')
    expect(calls[1].headers.get('Last-Event-ID')).toBe('1')
    expect(calls[1].url).not.toContain('after_seq')
  })

  it('401 不重试，并触发 onUnauthorized', async () => {
    const response = new Response(null, { status: 401 })
    const { impl, calls } = fetchStub([response])
    const errors: SseError[] = []
    let unauthorized = 0
    subscribe({
      fetchImpl: impl,
      onError: (error) => errors.push(error),
      onUnauthorized: () => {
        unauthorized += 1
      },
      onEvent: () => undefined,
    })

    await waitFor(() => errors.length === 1)
    await new Promise((resolve) => setTimeout(resolve, 400))
    expect(calls).toHaveLength(1)
    expect(unauthorized).toBe(1)
    expect(errors[0].code).toBe('http')
    expect(errors[0].status).toBe(401)
    expect(errors[0].retryable).toBe(false)
  })

  it('5xx 按退避重试后成功', async () => {
    const { impl, calls } = fetchStub([
      new Response(null, { status: 500 }),
      sseResponse([eventFrame(1, 'completed')]),
    ])
    const retries: Array<{ attempt: number; delay: number }> = []
    const events: RunEventPayload[] = []
    subscribe({
      fetchImpl: impl,
      onRetry: (attempt, delay) => retries.push({ attempt, delay }),
      onEvent: (event) => { events.push(event) },
    })

    await waitFor(() => events.length === 1)
    expect(calls).toHaveLength(2)
    expect(retries).toHaveLength(1)
    expect(retries[0].delay).toBeGreaterThanOrEqual(250)
  })

  it('Retry-After 为 0 时仍遵守最小 250ms 延迟', async () => {
    const throttled = new Response(null, {
      status: 429,
      headers: { 'Retry-After': '0' },
    })
    const { impl } = fetchStub([
      throttled,
      sseResponse([eventFrame(1, 'cancelled')]),
    ])
    const delays: number[] = []
    subscribe({
      fetchImpl: impl,
      onRetry: (_attempt, delay) => delays.push(delay),
      onEvent: () => undefined,
    })

    await waitFor(() => delays.length === 1)
    expect(delays[0]).toBeGreaterThanOrEqual(250)
  })

  it('Retry-After 为 HTTP 日期时按服务端时间退避', async () => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date('2026-12-05T00:00:00Z'))
    const date = new Date(Date.now() + 1000).toUTCString()
    const throttled = new Response(null, {
      status: 429,
      headers: { 'Retry-After': date },
    })
    const { impl } = fetchStub([
      throttled,
      sseResponse([eventFrame(1, 'completed')]),
    ])
    const delays: number[] = []
    subscribe({
      fetchImpl: impl,
      onRetry: (_attempt, delay) => delays.push(delay),
      onEvent: () => undefined,
    })

    await waitFor(() => delays.length === 1)
    expect(delays[0]).toBe(1000)
  })

  it('流读取异常后重试', async () => {
    const broken = new Response(
      new ReadableStream<Uint8Array>({
        start(controller) {
          controller.error(new Error('boom'))
        },
      }),
      { status: 200, headers: { 'content-type': 'text/event-stream' } },
    )
    const { impl, calls } = fetchStub([
      broken,
      sseResponse([eventFrame(1, 'completed')]),
    ])
    const events: RunEventPayload[] = []
    subscribe({ fetchImpl: impl, onEvent: (event) => { events.push(event) } })

    await waitFor(() => events.length === 1)
    expect(calls).toHaveLength(2)
  })

  it('HTTP 200 但 Content-Type 错误时停止', async () => {
    const { impl, calls } = fetchStub([
      new Response(bodyFrom([eventFrame(1, 'completed')]), {
        status: 200,
        headers: { 'content-type': 'application/json' },
      }),
    ])
    const errors: SseError[] = []
    subscribe({ fetchImpl: impl, onError: (error) => errors.push(error), onEvent: () => undefined })

    await waitFor(() => errors.length === 1)
    expect(errors[0].code).toBe('http')
    expect(errors[0].retryable).toBe(false)
    expect(calls).toHaveLength(1)
  })

  it('HTTP 200 但没有 body 时停止', async () => {
    const { impl, calls } = fetchStub([
      new Response(null, {
        status: 200,
        headers: { 'content-type': 'text/event-stream' },
      }),
    ])
    const errors: SseError[] = []
    subscribe({ fetchImpl: impl, onError: (error) => errors.push(error), onEvent: () => undefined })

    await waitFor(() => errors.length === 1)
    expect(errors[0].code).toBe('http')
    expect(errors[0].retryable).toBe(false)
    expect(calls).toHaveLength(1)
  })

  it('非法 JSON 不推进游标，不重试', async () => {
    const { impl, calls } = fetchStub([
      sseResponse(['id: 1\nevent: run_event\ndata: {not json}\n\n']),
      sseResponse([eventFrame(2, 'completed')]),
    ])
    const headers: Array<string | null> = []
    const implWithHeaders = (async (input: RequestInfo | URL, init?: RequestInit) => {
      headers.push(new Headers(init?.headers as HeadersInit).get('Last-Event-ID'))
      return impl(input, init)
    }) as unknown as typeof fetch
    const errors: SseErrorCode[] = []
    subscribe({
      fetchImpl: implWithHeaders,
      onError: (error) => errors.push(error.code),
      onEvent: () => undefined,
    })

    await waitFor(() => errors.length === 1)
    expect(errors[0]).toBe('parse')
    expect(headers[0]).toBeNull()
    expect(calls).toHaveLength(1)
  })

  it('run_id 不匹配时拒绝事件且不推进游标', async () => {
    const { impl } = fetchStub([
      sseResponse([eventFrame(1, 'running', { run_id: 'other-run' })]),
    ])
    const events: RunEventPayload[] = []
    const errors: SseError[] = []
    subscribe({
      fetchImpl: impl,
      onEvent: (event) => { events.push(event) },
      onError: (error) => errors.push(error),
    })

    await waitFor(() => errors.length === 1)
    expect(events).toEqual([])
    expect(errors[0].code).toBe('parse')
  })

  it('重复 seq 原样交付，由业务层去重', async () => {
    const { impl } = fetchStub([
      sseResponse([eventFrame(1, 'running')]),
      sseResponse([eventFrame(1, 'completed')]),
    ])
    const events: RunEventPayload[] = []
    subscribe({ fetchImpl: impl, onEvent: (event) => { events.push(event) } })

    await waitFor(() => events.length === 2)
    expect(events.map((event) => event.seq)).toEqual([1, 1])
  })

  it('流结束时未闭合的帧不交付', async () => {
    const { impl } = fetchStub([
      sseResponse(['id: 1\ndata: {"seq":1']),
      sseResponse([eventFrame(2, 'completed')]),
    ])
    const events: RunEventPayload[] = []
    subscribe({ fetchImpl: impl, onEvent: (event) => { events.push(event) } })

    await waitFor(() => events.length === 1)
    expect(events[0].seq).toBe(2)
  })

  it('主动关闭后立即停止且不重连', async () => {
    let controller: ReadableStreamDefaultController<Uint8Array> | undefined
    const open = new ReadableStream<Uint8Array>({
      start(active) {
        controller = active
        active.enqueue(encoder.encode(eventFrame(1, 'running')))
      },
    })
    const { impl, calls } = fetchStub([
      new Response(open, {
        status: 200,
        headers: { 'content-type': 'text/event-stream' },
      }),
    ])
    let received = 0
    const subscription = subscribe({
      fetchImpl: impl,
      onEvent: () => {
        received += 1
      },
    })
    await waitFor(() => received === 1)
    subscription.close()
    controller?.close()
    await new Promise((resolve) => setTimeout(resolve, 500))
    expect(calls).toHaveLength(1)
  })

  it('外部 signal 中止后不重连', async () => {
    const external = new AbortController()
    const { impl, calls } = fetchStub([
      sseResponse([eventFrame(1, 'running')]),
      sseResponse([eventFrame(2, 'completed')]),
    ])
    subscribe({ fetchImpl: impl, signal: external.signal, onEvent: () => undefined })
    await waitFor(() => calls.length === 1)
    external.abort()
    await new Promise((resolve) => setTimeout(resolve, 500))
    expect(calls).toHaveLength(1)
  })

  it('连续失败达到上限后停止', async () => {
    vi.useFakeTimers()
    const response = new Response(null, { status: 500 })
    const { impl, calls } = fetchStub([response])
    const errors: SseError[] = []
    subscribe({ fetchImpl: impl, onError: (error) => errors.push(error), onEvent: () => undefined })
    await Promise.resolve()
    await vi.advanceTimersByTimeAsync(30_000)

    expect(calls).toHaveLength(5)
    expect(errors[0]?.code).toBe('limit')
  })
})

const TOOL_ID = '22222222-2222-2222-2222-222222222222'

/** 构造任意事件类型的事件帧，公共字段带默认值。 */
function rawFrame(seq: number, payload: Record<string, unknown>) {
  return `id: ${seq}\nevent: run_event\ndata: ${JSON.stringify({
    run_id: RUN_ID,
    seq,
    attempt: 1,
    error: null,
    step_id: null,
    step_name: null,
    tool_id: null,
    tool_name: null,
    success: null,
    error_type: null,
    created_at: '2026-12-05T00:00:00Z',
    ...payload,
  })}\n\n`
}

describe('RunEvent 事件类型与专属字段', () => {
  it('解析三种 Tool 事件并保留 success 三态', async () => {
    const { impl } = fetchStub([
      sseResponse([
        rawFrame(1, {
          event_type: 'tool_started',
          status: null,
          tool_id: TOOL_ID,
          tool_name: 'get_ticket_tool',
        }),
        rawFrame(2, {
          event_type: 'tool_completed',
          status: null,
          tool_id: TOOL_ID,
          tool_name: 'get_ticket_tool',
          success: true,
        }),
        rawFrame(3, {
          event_type: 'tool_completed',
          status: null,
          tool_id: TOOL_ID,
          tool_name: 'get_ticket_tool',
          success: false,
        }),
        rawFrame(4, {
          event_type: 'tool_completed',
          status: null,
          tool_id: TOOL_ID,
          tool_name: 'get_ticket_tool',
          success: null,
        }),
        rawFrame(5, {
          event_type: 'tool_failed',
          status: null,
          tool_id: TOOL_ID,
          tool_name: 'get_ticket_tool',
          error_type: 'RuntimeError',
          error: '工具执行异常，本次工具调用已中止。',
        }),
        eventFrame(6, 'completed'),
      ]),
    ])
    const events: RunEventPayload[] = []
    subscribe({ fetchImpl: impl, onEvent: (event) => { events.push(event) } })

    await waitFor(() => events.length === 6)
    expect(events.map((event) => event.event_type)).toEqual([
      'tool_started',
      'tool_completed',
      'tool_completed',
      'tool_completed',
      'tool_failed',
      'status_changed',
    ])
    expect(events.slice(0, 5).map((event) => event.tool_id)).toEqual(
      Array(5).fill(TOOL_ID),
    )
    expect(events.slice(0, 4).map((event) => event.success)).toEqual([
      null,
      true,
      false,
      null,
    ])
    expect(events[4].error_type).toBe('RuntimeError')
    expect(events[4].success).toBeNull()
    expect(events[0].status).toBeNull()
    expect(events[5].status).toBe('completed')
  })

  it('解析 Step 事件（原有 Step 事件不再断流）', async () => {
    const { impl } = fetchStub([
      sseResponse([
        rawFrame(1, {
          event_type: 'step_started',
          status: null,
          step_id: '33333333-3333-3333-3333-333333333333',
          step_name: 'agent',
        }),
        rawFrame(2, {
          event_type: 'step_failed',
          status: null,
          step_id: '33333333-3333-3333-3333-333333333333',
          step_name: 'agent',
          error: '节点执行异常，Agent 本次执行已中止。',
        }),
        eventFrame(3, 'failed', { error: '失败' }),
      ]),
    ])
    const events: RunEventPayload[] = []
    subscribe({ fetchImpl: impl, onEvent: (event) => { events.push(event) } })

    await waitFor(() => events.length === 3)
    expect(events[0].step_name).toBe('agent')
    expect(events[1].event_type).toBe('step_failed')
    expect(events[1].error).toContain('节点执行异常')
  })

  it('Tool 事件缺少 tool_id 时按协议错误拒绝且不重试', async () => {
    const { impl, calls } = fetchStub([
      sseResponse([
        rawFrame(1, {
          event_type: 'tool_started',
          status: null,
          tool_name: 'get_ticket_tool',
        }),
      ]),
      sseResponse([eventFrame(2, 'completed')]),
    ])
    const errors: SseErrorCode[] = []
    subscribe({
      fetchImpl: impl,
      onEvent: () => undefined,
      onError: (error) => errors.push(error.code),
    })

    await waitFor(() => errors.length === 1)
    expect(errors[0]).toBe('parse')
    expect(calls).toHaveLength(1)
  })

  it('Tool 事件携带 status 时拒绝', async () => {
    const { impl } = fetchStub([
      sseResponse([
        rawFrame(1, {
          event_type: 'tool_started',
          status: 'running',
          tool_id: TOOL_ID,
          tool_name: 'get_ticket_tool',
        }),
      ]),
    ])
    const errors: SseErrorCode[] = []
    subscribe({
      fetchImpl: impl,
      onEvent: () => undefined,
      onError: (error) => errors.push(error.code),
    })

    await waitFor(() => errors.length === 1)
    expect(errors[0]).toBe('parse')
  })

  it('status_changed 缺少 status 时拒绝', async () => {
    const { impl } = fetchStub([
      sseResponse([rawFrame(1, { event_type: 'status_changed', status: null })]),
    ])
    const errors: SseErrorCode[] = []
    subscribe({
      fetchImpl: impl,
      onEvent: () => undefined,
      onError: (error) => errors.push(error.code),
    })

    await waitFor(() => errors.length === 1)
    expect(errors[0]).toBe('parse')
  })

  it('tool_started 携带 error 时拒绝（后端 CHECK 不允许）', async () => {
    const { impl } = fetchStub([
      sseResponse([
        rawFrame(1, {
          event_type: 'tool_started',
          status: null,
          tool_id: TOOL_ID,
          tool_name: 'get_ticket_tool',
          error: '不应该有错误信息',
        }),
      ]),
    ])
    const errors: SseErrorCode[] = []
    subscribe({
      fetchImpl: impl,
      onEvent: () => undefined,
      onError: (error) => errors.push(error.code),
    })

    await waitFor(() => errors.length === 1)
    expect(errors[0]).toBe('parse')
  })

  it('tool_completed 携带 error 时拒绝（后端 CHECK 不允许）', async () => {
    const { impl } = fetchStub([
      sseResponse([
        rawFrame(1, {
          event_type: 'tool_completed',
          status: null,
          tool_id: TOOL_ID,
          tool_name: 'get_ticket_tool',
          success: false,
          error: '不应该有错误信息',
        }),
      ]),
    ])
    const errors: SseErrorCode[] = []
    subscribe({
      fetchImpl: impl,
      onEvent: () => undefined,
      onError: (error) => errors.push(error.code),
    })

    await waitFor(() => errors.length === 1)
    expect(errors[0]).toBe('parse')
  })

  it('tool_failed 允许 error 为 string 或 null', async () => {
    const { impl } = fetchStub([
      sseResponse([
        rawFrame(1, {
          event_type: 'tool_failed',
          status: null,
          tool_id: TOOL_ID,
          tool_name: 'get_ticket_tool',
          error_type: 'RuntimeError',
          error: '工具执行异常，本次工具调用已中止。（RuntimeError）',
        }),
        rawFrame(2, {
          event_type: 'tool_failed',
          status: null,
          tool_id: TOOL_ID,
          tool_name: 'get_ticket_tool',
          error_type: 'RuntimeError',
          error: null,
        }),
        eventFrame(3, 'failed', { error: '失败' }),
      ]),
    ])
    const events: RunEventPayload[] = []
    subscribe({ fetchImpl: impl, onEvent: (event) => { events.push(event) } })

    await waitFor(() => events.length === 3)
    expect(events[0].error).toContain('工具执行异常')
    expect(events[1].error).toBeNull()
    expect(events[1].error_type).toBe('RuntimeError')
  })
})

const APPROVAL_ID = '44444444-4444-4444-4444-444444444444'

const APPROVAL_TYPES = [
  'approval_requested',
  'approval_resolved',
  'approval_expired',
  'approval_cancelled',
] as const

/** 构造一条审批事件帧：默认字段全部合法，overrides 用于制造非法数据。 */
function approvalFrame(seq: number, overrides: Record<string, unknown> = {}) {
  return rawFrame(seq, {
    event_type: 'approval_requested',
    status: null,
    approval_id: APPROVAL_ID,
    ...overrides,
  })
}

describe('审批事件协议校验', () => {
  it('四种审批事件全部交付，approval_id 保留且订阅不中断', async () => {
    const { impl, calls } = fetchStub([
      sseResponse([
        ...APPROVAL_TYPES.map((eventType, index) =>
          approvalFrame(index + 1, { event_type: eventType }),
        ),
        eventFrame(5, 'completed'),
      ]),
    ])
    const events: RunEventPayload[] = []
    const errors: SseErrorCode[] = []
    subscribe({
      fetchImpl: impl,
      onEvent: (event) => { events.push(event) },
      onError: (error) => errors.push(error.code),
    })

    await waitFor(() => events.length === 5)
    expect(errors).toEqual([])
    expect(calls).toHaveLength(1)
    expect(events.map((event) => event.event_type)).toEqual([
      ...APPROVAL_TYPES,
      'status_changed',
    ])
    expect(events.slice(0, 4).map((event) => event.approval_id)).toEqual(
      Array(4).fill(APPROVAL_ID),
    )
    // 审批事件只携带 approval_id，其余专属字段必须为空。
    for (const event of events.slice(0, 4)) {
      expect(event.status).toBeNull()
      expect(event.step_id).toBeNull()
      expect(event.step_name).toBeNull()
      expect(event.tool_id).toBeNull()
      expect(event.tool_name).toBeNull()
      expect(event.success).toBeNull()
      expect(event.error_type).toBeNull()
      expect(event.error).toBeNull()
    }
    // 追加的终态事件正常交付，且没有 approval_id。
    expect(events[4].status).toBe('completed')
    expect(events[4].approval_id).toBeNull()
  })

  const ILLEGAL_APPROVAL_EVENTS: [string, Record<string, unknown>][] = [
    ['缺少 approval_id', { approval_id: undefined }],
    ['approval_id 不是字符串', { approval_id: 123 }],
    ['携带 tool_id', { tool_id: TOOL_ID }],
    ['携带 tool_name', { tool_name: 'get_ticket_tool' }],
    ['携带 step_id', { step_id: '33333333-3333-3333-3333-333333333333' }],
    ['携带 step_name', { step_name: 'agent' }],
    ['携带非 null 的 status', { status: 'running' }],
    ['携带 success', { success: true }],
    ['携带 error', { error: '不应该有错误信息' }],
    ['携带 error_type', { error_type: 'RuntimeError' }],
  ]

  it.each(ILLEGAL_APPROVAL_EVENTS)(
    '审批事件%s时按协议错误拒绝且不重连',
    async (_label, overrides) => {
      const { impl, calls } = fetchStub([
        sseResponse([approvalFrame(1, overrides)]),
        sseResponse([eventFrame(2, 'completed')]),
      ])
      const events: RunEventPayload[] = []
      const errors: SseErrorCode[] = []
      subscribe({
        fetchImpl: impl,
        onEvent: (event) => { events.push(event) },
        onError: (error) => errors.push(error.code),
      })

      await waitFor(() => errors.length === 1)
      expect(errors[0]).toBe('parse')
      expect(events).toEqual([])
      // parse 错误不可重试：只发起过一次连接。
      expect(calls).toHaveLength(1)
    },
  )

  it('非审批事件携带非 null approval_id 时拒绝', async () => {
    const illegalEvents: Record<string, unknown>[] = [
      { event_type: 'status_changed', status: 'running', approval_id: APPROVAL_ID },
      {
        event_type: 'tool_started',
        status: null,
        tool_id: TOOL_ID,
        tool_name: 'get_ticket_tool',
        approval_id: APPROVAL_ID,
      },
      {
        event_type: 'step_started',
        status: null,
        step_id: '33333333-3333-3333-3333-333333333333',
        step_name: 'agent',
        approval_id: APPROVAL_ID,
      },
    ]

    for (const [index, payload] of illegalEvents.entries()) {
      const { impl, calls } = fetchStub([
        sseResponse([rawFrame(index + 1, payload)]),
        sseResponse([eventFrame(index + 2, 'completed')]),
      ])
      const events: RunEventPayload[] = []
      const errors: SseErrorCode[] = []
      subscribe({
        fetchImpl: impl,
        onEvent: (event) => { events.push(event) },
        onError: (error) => errors.push(error.code),
      })

      await waitFor(() => errors.length === 1)
      expect(errors[0]).toBe('parse')
      expect(events).toEqual([])
      expect(calls).toHaveLength(1)
    }
  })

  it('旧的非审批事件缺少 approval_id 字段时按 null 兼容', async () => {
    const { impl } = fetchStub([
      sseResponse([
        rawFrame(1, {
          event_type: 'step_started',
          status: null,
          step_id: '33333333-3333-3333-3333-333333333333',
          step_name: 'agent',
        }),
        rawFrame(2, {
          event_type: 'tool_started',
          status: null,
          tool_id: TOOL_ID,
          tool_name: 'get_ticket_tool',
        }),
        rawFrame(3, { event_type: 'status_changed', status: 'running' }),
        eventFrame(4, 'completed'),
      ]),
    ])
    const events: RunEventPayload[] = []
    const errors: SseErrorCode[] = []
    subscribe({
      fetchImpl: impl,
      onEvent: (event) => { events.push(event) },
      onError: (error) => errors.push(error.code),
    })

    await waitFor(() => events.length === 4)
    expect(errors).toEqual([])
    expect(events.map((event) => event.approval_id)).toEqual([null, null, null, null])
    expect(events.map((event) => event.event_type)).toEqual([
      'step_started',
      'tool_started',
      'status_changed',
      'status_changed',
    ])
  })
})

describe('knowledge_search 事件', () => {
  it('交付开始/完成事件并保留 knowledge_search_id 与 hit_count', async () => {
    const { impl } = fetchStub([
      sseResponse([
        rawFrame(1, {
          event_type: 'knowledge_search_started',
          status: null,
          knowledge_search_id: 'search-1',
        }),
        rawFrame(2, {
          event_type: 'knowledge_search_completed',
          status: null,
          knowledge_search_id: 'search-1',
          hit_count: 3,
        }),
        eventFrame(3, 'completed'),
      ]),
    ])
    const events: RunEventPayload[] = []
    subscribe({ fetchImpl: impl, onEvent: (event) => { events.push(event) } })

    await waitFor(() => events.length === 3)
    expect(events[0]).toMatchObject({
      event_type: 'knowledge_search_started',
      knowledge_search_id: 'search-1',
      hit_count: null,
    })
    expect(events[1]).toMatchObject({
      event_type: 'knowledge_search_completed',
      knowledge_search_id: 'search-1',
      hit_count: 3,
    })
  })

  it('完成事件缺少 hit_count 时按协议错误停止，不交付该帧', async () => {
    const { impl } = fetchStub([
      sseResponse([
        rawFrame(1, {
          event_type: 'knowledge_search_completed',
          status: null,
          knowledge_search_id: 'search-1',
        }),
        eventFrame(2, 'completed'),
      ]),
    ])
    const events: RunEventPayload[] = []
    const errors: SseErrorCode[] = []
    subscribe({
      fetchImpl: impl,
      onEvent: (event) => { events.push(event) },
      onError: (error) => errors.push(error.code),
    })

    await waitFor(() => errors.length === 1)
    expect(errors[0]).toBe('parse')
    expect(events).toEqual([])
  })

  it('失败事件必须携带安全 error，不能携带 hit_count', async () => {
    const { impl } = fetchStub([
      sseResponse([
        rawFrame(1, {
          event_type: 'knowledge_search_failed',
          status: null,
          knowledge_search_id: 'search-1',
          error: '知识库检索失败。',
        }),
        eventFrame(2, 'completed'),
      ]),
    ])
    const events: RunEventPayload[] = []
    subscribe({ fetchImpl: impl, onEvent: (event) => { events.push(event) } })

    await waitFor(() => events.length === 2)
    expect(events[0]).toMatchObject({
      event_type: 'knowledge_search_failed',
      knowledge_search_id: 'search-1',
      hit_count: null,
      error: '知识库检索失败。',
    })
  })
})

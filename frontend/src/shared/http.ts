export class ApiError extends Error {
  constructor(message: string, status: number) {
    super(message)
    this.status = status
  }

  readonly status: number
}

type RequestOptions = {
  token?: string
  method?: 'POST' | 'PATCH'
  body?: object
  headers?: Record<string, string>
  signal?: AbortSignal
}

export type AuthenticatedRequest = <T>(path: string, options?: Omit<RequestOptions, 'token'>) => Promise<T>

export async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  // 先放额外 headers，再用默认值覆盖，保证认证和内容类型不会被调用方改写。
  const headers = new Headers(options.headers)
  headers.set('Accept', 'application/json')
  if (options.token) headers.set('Authorization', `Bearer ${options.token}`)
  if (options.body) headers.set('Content-Type', 'application/json')

  let response: Response
  try {
    response = await fetch(`/api/v1${path}`, {
      method: options.method,
      headers,
      body: options.body ? JSON.stringify(options.body) : undefined,
      signal: options.signal,
    })
  } catch (error) {
    if (options.signal?.aborted) throw error
    throw new Error('无法连接服务，请稍后重试。')
  }

  const data = await response.json().catch(() => null)
  if (!response.ok) {
    const detail = data?.detail
    const message = typeof detail === 'string' && response.status < 500 ? detail
      : response.status === 422 ? '请检查填写内容后重试。'
      : '请求失败，请稍后重试。'
    throw new ApiError(message, response.status)
  }
  if (data === null) throw new Error('服务返回了无法读取的响应。')
  return data as T
}

export function errorMessage(error: unknown) {
  return error instanceof Error ? error.message : '发生错误，请重试。'
}

import { getApiV1Url } from './apiBase'

export class ApiError extends Error {
  constructor(message: string, status: number) {
    super(message)
    this.status = status
  }

  readonly status: number
}

type RequestOptions = {
  token?: string
  method?: 'POST' | 'PATCH' | 'DELETE'
  body?: object
  /** 文件上传使用 FormData；与 body 互斥，由调用方保证只传一个。 */
  formData?: FormData
  headers?: Record<string, string>
  signal?: AbortSignal
}

export type AuthenticatedRequest = <T>(path: string, options?: Omit<RequestOptions, 'token'>) => Promise<T>

function buildBody(options: RequestOptions): BodyInit | undefined {
  if (options.formData) return options.formData
  if (options.body) return JSON.stringify(options.body)
  return undefined
}

export async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  // 先放额外 headers，再用默认值覆盖，保证认证和内容类型不会被调用方改写。
  const headers = new Headers(options.headers)
  headers.set('Accept', 'application/json')
  if (options.token) headers.set('Authorization', `Bearer ${options.token}`)
  // FormData 必须让浏览器自动生成带 boundary 的 Content-Type，不能手动设置。
  if (options.body && !options.formData) headers.set('Content-Type', 'application/json')

  let response: Response
  try {
    response = await fetch(getApiV1Url(path), {
      method: options.method,
      headers,
      body: buildBody(options),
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

/**
 * 下载原始文件。
 * 知识库文件不允许通过静态 URL 访问，必须携带 JWT 走 API；
 * 返回值交给页面创建 Blob URL，错误处理与 JSON 请求保持一致。
 */
export async function requestBlob(
  path: string,
  options: { token?: string; signal?: AbortSignal } = {},
): Promise<Blob> {
  const headers = new Headers()
  if (options.token) headers.set('Authorization', `Bearer ${options.token}`)

  let response: Response
  try {
    response = await fetch(getApiV1Url(path), { headers, signal: options.signal })
  } catch (error) {
    if (options.signal?.aborted) throw error
    throw new Error('无法连接服务，请稍后重试。')
  }

  if (!response.ok) {
    const data = await response.json().catch(() => null)
    const detail = data?.detail
    const message = typeof detail === 'string' && response.status < 500
      ? detail
      : '文件下载失败，请稍后重试。'
    throw new ApiError(message, response.status)
  }
  return response.blob()
}

export function errorMessage(error: unknown) {
  return error instanceof Error ? error.message : '发生错误，请重试。'
}

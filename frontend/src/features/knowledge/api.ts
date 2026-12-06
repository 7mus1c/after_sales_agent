import type { AuthenticatedRequest } from '../../shared/http'
import { requestBlob } from '../../shared/http'
import type {
  KnowledgeCategory,
  KnowledgeDocumentDetail,
  KnowledgeDocumentList,
  KnowledgeDocumentStatus,
  KnowledgeUploadResult,
  KnowledgeVersion,
} from './types'

export interface KnowledgeListFilters {
  page: number
  pageSize: number
  status?: KnowledgeDocumentStatus | null
  category?: KnowledgeCategory | null
  keyword?: string | null
}

/** GET /api/v1/knowledge/documents：分页 + 状态/分类/关键词过滤。 */
export function listKnowledgeDocuments(
  api: AuthenticatedRequest,
  filters: KnowledgeListFilters,
  signal?: AbortSignal,
) {
  const params = new URLSearchParams({
    page: String(filters.page),
    page_size: String(filters.pageSize),
  })
  if (filters.status) params.set('status', filters.status)
  if (filters.category) params.set('category', filters.category)
  if (filters.keyword) params.set('keyword', filters.keyword)
  return api<KnowledgeDocumentList>(`/knowledge/documents?${params}`, { signal })
}

export interface KnowledgeUploadInput {
  file: File
  title?: string
  category: KnowledgeCategory
  description?: string
}

/** POST /api/v1/knowledge/documents：上传只代表已保存并排队。 */
export function uploadKnowledgeDocument(
  api: AuthenticatedRequest,
  input: KnowledgeUploadInput,
  signal?: AbortSignal,
) {
  const form = new FormData()
  form.set('file', input.file)
  if (input.title) form.set('title', input.title)
  form.set('category', input.category)
  if (input.description) form.set('description', input.description)
  return api<KnowledgeUploadResult>('/knowledge/documents', {
    method: 'POST',
    formData: form,
    signal,
  })
}

/** GET /api/v1/knowledge/documents/{id}。 */
export function getKnowledgeDocument(
  api: AuthenticatedRequest,
  documentId: string,
  signal?: AbortSignal,
) {
  return api<KnowledgeDocumentDetail>(
    `/knowledge/documents/${encodeURIComponent(documentId)}`,
    { signal },
  )
}

/** POST /api/v1/knowledge/documents/{id}/versions。 */
export function uploadKnowledgeVersion(
  api: AuthenticatedRequest,
  documentId: string,
  file: File,
  signal?: AbortSignal,
) {
  const form = new FormData()
  form.set('file', file)
  return api<KnowledgeUploadResult>(
    `/knowledge/documents/${encodeURIComponent(documentId)}/versions`,
    { method: 'POST', formData: form, signal },
  )
}

/** POST /api/v1/knowledge/documents/{id}/versions/{version_id}/retry。 */
export function retryKnowledgeVersion(
  api: AuthenticatedRequest,
  documentId: string,
  versionId: string,
  signal?: AbortSignal,
) {
  return api<KnowledgeDocumentDetail>(
    `/knowledge/documents/${encodeURIComponent(documentId)}/versions/${encodeURIComponent(versionId)}/retry`,
    { method: 'POST', signal },
  )
}

/** DELETE /api/v1/knowledge/documents/{id}：归档，立即退出检索。 */
export function archiveKnowledgeDocument(
  api: AuthenticatedRequest,
  documentId: string,
  signal?: AbortSignal,
) {
  return api<null>(`/knowledge/documents/${encodeURIComponent(documentId)}`, {
    method: 'DELETE',
    signal,
  })
}

/**
 * 下载原始文件并触发浏览器保存。
 * 文件必须带 JWT 通过 API 获取，不能拼接静态 URL。
 */
export async function downloadKnowledgeDocument(
  token: string | null,
  documentId: string,
  filename: string,
  signal?: AbortSignal,
): Promise<void> {
  const blob = await requestBlob(
    `/knowledge/documents/${encodeURIComponent(documentId)}/download`,
    { token: token ?? undefined, signal },
  )
  const url = URL.createObjectURL(blob)
  try {
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = filename
    anchor.rel = 'noopener'
    document.body.appendChild(anchor)
    anchor.click()
    anchor.remove()
  } finally {
    URL.revokeObjectURL(url)
  }
}

export type { KnowledgeVersion }

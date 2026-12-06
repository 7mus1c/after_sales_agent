import type { StatusTone } from '../afterSales/StatusChip'

/** 知识库文档状态，与后端 DocumentStatus 一致。 */
export type KnowledgeDocumentStatus =
  | 'pending'
  | 'processing'
  | 'active'
  | 'failed'
  | 'archived'

/** 版本状态，与后端 DocumentVersionStatus 一致。 */
export type KnowledgeVersionStatus =
  | 'pending'
  | 'processing'
  | 'completed'
  | 'failed'
  | 'superseded'

export type KnowledgeCategory = 'policy' | 'faq' | 'manual' | 'other'

/** 后端生成的结构化引用；document_id/chunk_id 均来自真实检索结果。 */
export interface Citation {
  citation_id: string
  document_id: string
  document_version_id: string
  chunk_id: string
  document_title: string
  page_number: number | null
  section_title: string | null
  excerpt: string
}

export interface KnowledgeDocument {
  id: string
  title: string
  filename: string
  mime_type: string
  file_size: number
  category: KnowledgeCategory
  description: string | null
  status: KnowledgeDocumentStatus
  active_version_id: string | null
  active_version_number: number | null
  chunk_count: number
  created_by: string
  created_at: string
  updated_at: string
}

export interface KnowledgeDocumentList {
  items: KnowledgeDocument[]
  total: number
  page: number
  page_size: number
}

export interface KnowledgeVersion {
  id: string
  version_number: number
  status: KnowledgeVersionStatus
  error_message: string | null
  chunk_count: number
  file_hash: string
  embedding_model: string | null
  embedding_dimension: number | null
  created_at: string
  processed_at: string | null
}

export interface KnowledgeChunk {
  id: string
  chunk_index: number
  content: string
  page_number: number | null
  section_title: string | null
  start_offset: number
  end_offset: number
}

export interface KnowledgeDocumentDetail {
  document: KnowledgeDocument
  versions: KnowledgeVersion[]
  active_version: KnowledgeVersion | null
  chunks: KnowledgeChunk[]
}

export interface KnowledgeUploadResult {
  document: KnowledgeDocument
  version: KnowledgeVersion
  message: string
}

export const knowledgeStatusLabels: Record<KnowledgeDocumentStatus, string> = {
  pending: '等待处理',
  processing: '处理中',
  active: '可检索',
  failed: '处理失败',
  archived: '已归档',
}

export const knowledgeVersionLabels: Record<KnowledgeVersionStatus, string> = {
  pending: '等待处理',
  processing: '处理中',
  completed: '已完成',
  failed: '失败',
  superseded: '已被新版本替换',
}

export const knowledgeStatusTone: Record<KnowledgeDocumentStatus, StatusTone> = {
  pending: 'neutral',
  processing: 'warning',
  active: 'success',
  failed: 'danger',
  archived: 'neutral',
}

export const knowledgeCategoryLabels: Record<KnowledgeCategory, string> = {
  policy: '政策制度',
  faq: '常见问题',
  manual: '操作手册',
  other: '其他',
}

/** 处理中的状态需要轮询，直到完成或失败。 */
export function isKnowledgeBusy(status: KnowledgeDocumentStatus): boolean {
  return status === 'pending' || status === 'processing'
}

import { useCallback, useEffect, useState } from 'react'
import { Link, useLocation, useParams } from 'react-router'

import { StatusChip } from '../afterSales/StatusChip'
import type { StatusTone } from '../afterSales/StatusChip'
import { useSession } from '../auth/session'
import { LoadError } from '../../shared/LoadError'
import { formatDateTime } from '../../shared/formatDate'
import { errorMessage } from '../../shared/http'
import { useApiData } from '../../shared/useApiData'
import {
  archiveKnowledgeDocument,
  downloadKnowledgeDocument,
  getKnowledgeDocument,
  retryKnowledgeVersion,
  uploadKnowledgeVersion,
} from './api'
import type { KnowledgeVersionStatus } from './types'
import {
  isKnowledgeBusy,
  knowledgeCategoryLabels,
  knowledgeStatusLabels,
  knowledgeStatusTone,
  knowledgeVersionLabels,
} from './types'
import './knowledge.css'

const versionTone: Record<KnowledgeVersionStatus, StatusTone> = {
  pending: 'neutral',
  processing: 'warning',
  completed: 'success',
  failed: 'danger',
  superseded: 'neutral',
}

function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

/** 文档详情：状态、版本历史、切片预览、下载/归档与重新处理。 */
export function KnowledgeDetailPage() {
  const { documentId = '' } = useParams()
  const { api, token } = useSession()
  const location = useLocation()
  const notice = (location.state as { notice?: string } | null)?.notice

  const [actionError, setActionError] = useState('')
  const [actionNotice, setActionNotice] = useState(notice ?? '')
  const [versionFile, setVersionFile] = useState<File | null>(null)
  const [versionBusy, setVersionBusy] = useState(false)

  const load = useCallback(
    (signal: AbortSignal) => getKnowledgeDocument(api, documentId, signal),
    [api, documentId],
  )
  const { data, error, reload } = useApiData(load)

  const status = data?.document.status
  const updatedAt = data?.document.updated_at

  // 处理中自动轮询；完成/失败后停止，避免一直请求后台。
  useEffect(() => {
    if (!status || !isKnowledgeBusy(status)) return
    const timer = window.setTimeout(reload, 3000)
    return () => window.clearTimeout(timer)
  }, [status, updatedAt, reload])

  // 从 Agent 引用跳转过来时定位到对应切片。
  useEffect(() => {
    if (!data || !location.hash) return
    const target = document.getElementById(location.hash.slice(1))
    target?.scrollIntoView?.({ block: 'start' })
  }, [data, location.hash])

  async function onDownload() {
    if (!data) return
    setActionError('')
    try {
      await downloadKnowledgeDocument(token, data.document.id, data.document.filename)
    } catch (err) {
      setActionError(errorMessage(err))
    }
  }

  async function onArchive() {
    if (!data) return
    if (!window.confirm('归档后文档会立即退出检索，历史版本仍会保留。确定归档吗？')) {
      return
    }
    setActionError('')
    try {
      await archiveKnowledgeDocument(api, data.document.id)
      setActionNotice('文档已归档，不再参与检索。')
      reload()
    } catch (err) {
      setActionError(errorMessage(err))
    }
  }

  async function onRetry(versionId: string) {
    setActionError('')
    try {
      await retryKnowledgeVersion(api, documentId, versionId)
      setActionNotice('已重新排队处理该版本。')
      reload()
    } catch (err) {
      setActionError(errorMessage(err))
    }
  }

  async function onUploadVersion(event: React.FormEvent) {
    event.preventDefault()
    if (!versionFile) {
      setActionError('请选择新版本文件。')
      return
    }
    setActionError('')
    setVersionBusy(true)
    try {
      const result = await uploadKnowledgeVersion(api, documentId, versionFile)
      setVersionFile(null)
      setActionNotice(`新版本 v${result.version.version_number} 已排队，旧版本在新版本完成前继续可检索。`)
      reload()
    } catch (err) {
      setActionError(errorMessage(err))
    } finally {
      setVersionBusy(false)
    }
  }

  if (error) return <LoadError message={error} reload={reload} />
  if (!data) return <p className="knowledge-hint">正在加载文档详情…</p>

  const doc = data.document
  const archived = doc.status === 'archived'

  return (
    <section data-testid="knowledge-detail">
      <div className="knowledge-head">
        <div>
          <h2>{doc.title}</h2>
          <p className="muted">{doc.filename}</p>
        </div>
        <div className="knowledge-actions">
          <StatusChip
            label={knowledgeStatusLabels[doc.status]}
            tone={knowledgeStatusTone[doc.status]}
            testId="knowledge-detail-status"
          />
          <button onClick={onDownload} data-testid="knowledge-download">
            下载原文件
          </button>
          {!archived ? (
            <button onClick={onArchive} data-testid="knowledge-archive">
              归档
            </button>
          ) : null}
          <Link className="button" to="/knowledge">
            返回列表
          </Link>
        </div>
      </div>

      {notice ? <p className="knowledge-hint">{notice}</p> : null}
      {actionNotice ? <p className="knowledge-hint">{actionNotice}</p> : null}
      {actionError ? (
        <p className="knowledge-error" role="alert">
          {actionError}
        </p>
      ) : null}

      <div className="panel">
        <dl className="knowledge-meta">
          <div>
            <dt>分类</dt>
            <dd>{knowledgeCategoryLabels[doc.category]}</dd>
          </div>
          <div>
            <dt>文件大小</dt>
            <dd>{formatSize(doc.file_size)}</dd>
          </div>
          <div>
            <dt>生效版本</dt>
            <dd>
              {doc.active_version_number ? `v${doc.active_version_number}` : '—'}
            </dd>
          </div>
          <div>
            <dt>可检索切片</dt>
            <dd>{doc.chunk_count}</dd>
          </div>
          <div>
            <dt>创建时间</dt>
            <dd>{formatDateTime(doc.created_at)}</dd>
          </div>
          <div>
            <dt>更新时间</dt>
            <dd>{formatDateTime(doc.updated_at)}</dd>
          </div>
        </dl>
        {doc.description ? (
          <p className="knowledge-hint">{doc.description}</p>
        ) : null}
        {isKnowledgeBusy(doc.status) ? (
          <p className="knowledge-hint">
            <span className="knowledge-busy">处理中</span>
            {' '}后台正在解析并生成向量，页面会自动刷新；此时不会显示为已完成。
          </p>
        ) : null}
      </div>

      <div className="panel knowledge-section">
        <header>
          <h3>版本历史</h3>
          {!archived ? (
            <form className="knowledge-actions" onSubmit={onUploadVersion}>
              <input
                type="file"
                accept=".pdf,.docx,.txt,.md,.markdown"
                data-testid="knowledge-version-input"
                onChange={(event) => setVersionFile(event.target.files?.[0] ?? null)}
              />
              <button className="primary" type="submit" disabled={versionBusy || !versionFile}>
                {versionBusy ? '上传中…' : '上传新版本'}
              </button>
            </form>
          ) : null}
        </header>
        <table>
          <thead>
            <tr>
              <th>版本</th>
              <th>状态</th>
              <th>切片数</th>
              <th>模型 / 维度</th>
              <th>创建时间</th>
              <th>处理时间</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {data.versions.map((version) => (
              <tr key={version.id} data-testid={`knowledge-version-${version.id}`}>
                <td>v{version.version_number}</td>
                <td>
                  <StatusChip
                    label={knowledgeVersionLabels[version.status]}
                    tone={versionTone[version.status]}
                  />
                  {version.error_message ? (
                    <small className="knowledge-file-name"> {version.error_message}</small>
                  ) : null}
                </td>
                <td>{version.chunk_count}</td>
                <td>
                  {version.embedding_model ?? '—'}
                  {version.embedding_dimension ? ` / ${version.embedding_dimension}` : ''}
                </td>
                <td>{formatDateTime(version.created_at)}</td>
                <td>{formatDateTime(version.processed_at)}</td>
                <td>
                  {version.status === 'failed' && !archived ? (
                    <button
                      onClick={() => onRetry(version.id)}
                      data-testid={`knowledge-retry-${version.id}`}
                    >
                      重新处理
                    </button>
                  ) : (
                    '—'
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <div className="panel knowledge-section">
        <header>
          <h3>生效版本切片</h3>
          <span className="muted">共 {data.chunks.length} 条（最多展示 500 条）</span>
        </header>
        {data.chunks.length === 0 ? (
          <p className="knowledge-hint" data-testid="knowledge-chunks-empty">
            暂无可展示切片。首个版本处理完成前，旧版本内容不会消失。
          </p>
        ) : (
          <div className="knowledge-chunks">
            {data.chunks.map((chunk) => (
              <article
                className="knowledge-chunk"
                key={chunk.id}
                id={`chunk-${chunk.id}`}
                data-testid={`knowledge-chunk-${chunk.id}`}
              >
                <header>
                  <span>#{chunk.chunk_index + 1}</span>
                  {chunk.section_title ? <span>{chunk.section_title}</span> : null}
                  {chunk.page_number ? <span>第 {chunk.page_number} 页</span> : null}
                  <span>
                    字符 {chunk.start_offset}-{chunk.end_offset}
                  </span>
                </header>
                <p>{chunk.content}</p>
              </article>
            ))}
          </div>
        )}
      </div>
    </section>
  )
}

import { useCallback, useState } from 'react'
import { Link } from 'react-router'

import { StatusChip } from '../afterSales/StatusChip'
import { useSession } from '../auth/session'
import { LoadError } from '../../shared/LoadError'
import { useApiData } from '../../shared/useApiData'
import { formatDateTime } from '../../shared/formatDate'
import { listKnowledgeDocuments } from './api'
import type {
  KnowledgeCategory,
  KnowledgeDocumentStatus,
} from './types'
import {
  knowledgeCategoryLabels,
  knowledgeStatusLabels,
  knowledgeStatusTone,
} from './types'
import './knowledge.css'

const PAGE_SIZE = 20

const statusOptions: Array<{ value: KnowledgeDocumentStatus; label: string }> = [
  { value: 'active', label: '可检索' },
  { value: 'pending', label: '等待处理' },
  { value: 'processing', label: '处理中' },
  { value: 'failed', label: '处理失败' },
  { value: 'archived', label: '已归档' },
]

const categoryOptions: Array<{ value: KnowledgeCategory; label: string }> = [
  { value: 'policy', label: '政策制度' },
  { value: 'faq', label: '常见问题' },
  { value: 'manual', label: '操作手册' },
  { value: 'other', label: '其他' },
]

/** 知识库列表：分页、状态/分类/关键词过滤，处理中不会显示成已完成。 */
export function KnowledgeListPage() {
  const { api } = useSession()
  const [page, setPage] = useState(1)
  const [status, setStatus] = useState<KnowledgeDocumentStatus | ''>('')
  const [category, setCategory] = useState<KnowledgeCategory | ''>('')
  const [keywordInput, setKeywordInput] = useState('')
  const [keyword, setKeyword] = useState('')

  // useApiData 只在 load 引用变化时重新请求；过滤条件必须进入依赖。
  const load = useCallback(
    (signal: AbortSignal) =>
      listKnowledgeDocuments(
        api,
        {
          page,
          pageSize: PAGE_SIZE,
          status: status || null,
          category: category || null,
          keyword: keyword || null,
        },
        signal,
      ),
    [api, page, status, category, keyword],
  )
  const { data, error, reload } = useApiData(load)

  const totalPages = data ? Math.max(1, Math.ceil(data.total / data.page_size)) : 1

  return (
    <section>
      <div className="knowledge-head">
        <h2>知识库</h2>
        <div className="knowledge-actions">
          <Link className="button primary" to="/knowledge/upload">
            上传文档
          </Link>
        </div>
      </div>

      <div className="panel">
        <form
          className="knowledge-toolbar"
          onSubmit={(event) => {
            event.preventDefault()
            // 关键词只在点击查询时生效，避免每输入一个字符就请求。
            setKeyword(keywordInput.trim())
            setPage(1)
          }}
        >
          <label>
            关键词
            <input
              value={keywordInput}
              onChange={(event) => setKeywordInput(event.target.value)}
              placeholder="标题或文件名"
              maxLength={100}
            />
          </label>
          <label>
            状态
            <select
              value={status}
              onChange={(event) => {
                setStatus(event.target.value as KnowledgeDocumentStatus | '')
                setPage(1)
              }}
            >
              <option value="">全部（不含归档）</option>
              {statusOptions.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </label>
          <label>
            分类
            <select
              value={category}
              onChange={(event) => {
                setCategory(event.target.value as KnowledgeCategory | '')
                setPage(1)
              }}
            >
              <option value="">全部分类</option>
              {categoryOptions.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </label>
          <button className="primary" type="submit">
            查询
          </button>
        </form>

        {error ? (
          <LoadError message={error} reload={reload} />
        ) : !data ? (
          <p className="knowledge-hint">正在加载知识库…</p>
        ) : data.items.length === 0 ? (
          <div className="knowledge-empty" data-testid="knowledge-empty">
            <p>还没有知识库文档。</p>
            <p>上传 PDF、DOCX、TXT 或 Markdown 后，后台会自动解析并生成向量。</p>
          </div>
        ) : (
          <table data-testid="knowledge-table">
            <thead>
              <tr>
                <th>文档</th>
                <th>分类</th>
                <th>状态</th>
                <th>生效版本</th>
                <th>切片数</th>
                <th>更新时间</th>
              </tr>
            </thead>
            <tbody>
              {data.items.map((document) => (
                <tr key={document.id} data-testid={`knowledge-row-${document.id}`}>
                  <td>
                    <div className="knowledge-title-cell">
                      <Link to={`/knowledge/${document.id}`}>{document.title}</Link>
                      <small>{document.filename}</small>
                    </div>
                  </td>
                  <td>{knowledgeCategoryLabels[document.category]}</td>
                  <td>
                    <StatusChip
                      label={knowledgeStatusLabels[document.status]}
                      tone={knowledgeStatusTone[document.status]}
                      testId={`knowledge-status-${document.id}`}
                    />
                  </td>
                  <td>{document.active_version_number ?? '—'}</td>
                  <td>{document.chunk_count}</td>
                  <td>{formatDateTime(document.updated_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}

        {data && data.total > 0 ? (
          <div className="pagination">
            <span>
              共 {data.total} 条，第 {page} / {totalPages} 页
            </span>
            <div className="knowledge-actions">
              <button disabled={page <= 1} onClick={() => setPage((value) => value - 1)}>
                上一页
              </button>
              <button
                disabled={page >= totalPages}
                onClick={() => setPage((value) => value + 1)}
              >
                下一页
              </button>
            </div>
          </div>
        ) : null}
      </div>
    </section>
  )
}

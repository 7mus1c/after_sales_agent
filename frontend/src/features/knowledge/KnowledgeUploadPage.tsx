import { useState } from 'react'
import { Link, useNavigate } from 'react-router'

import { useSession } from '../auth/session'
import { errorMessage } from '../../shared/http'
import { uploadKnowledgeDocument } from './api'
import type { KnowledgeCategory } from './types'
import { knowledgeCategoryLabels } from './types'
import './knowledge.css'

const MAX_SIZE_MB = 20
const ACCEPTED = '.pdf,.docx,.txt,.md,.markdown'

function titleFromFile(file: File): string {
  return file.name.replace(/\.[^.]+$/, '').slice(0, 300)
}

/** 上传页：只负责提交文件与元数据，处理结果在详情页查看。 */
export function KnowledgeUploadPage() {
  const { api } = useSession()
  const navigate = useNavigate()
  const [file, setFile] = useState<File | null>(null)
  const [title, setTitle] = useState('')
  const [category, setCategory] = useState<KnowledgeCategory>('policy')
  const [description, setDescription] = useState('')
  const [error, setError] = useState('')
  const [submitting, setSubmitting] = useState(false)

  async function onSubmit(event: React.FormEvent) {
    event.preventDefault()
    if (!file) {
      setError('请选择要上传的文件。')
      return
    }
    setError('')
    setSubmitting(true)
    try {
      const result = await uploadKnowledgeDocument(api, {
        file,
        title: title.trim() || undefined,
        category,
        description: description.trim() || undefined,
      })
      // 上传成功只代表任务已排队，必须跳到详情页查看真实处理状态。
      navigate(`/knowledge/${result.document.id}`, {
        state: { notice: result.message },
      })
    } catch (err) {
      setError(errorMessage(err))
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <section>
      <div className="knowledge-head">
        <h2>上传知识库文档</h2>
        <Link className="button" to="/knowledge">
          返回列表
        </Link>
      </div>

      <form className="panel knowledge-upload" onSubmit={onSubmit}>
        <label>
          文件
          <input
            type="file"
            accept={ACCEPTED}
            data-testid="knowledge-file-input"
            onChange={(event) => {
              const selected = event.target.files?.[0] ?? null
              setFile(selected)
              if (selected) {
                // 用户没有手填标题时，用文件名去扩展名作为默认标题。
                setTitle((current) => current || titleFromFile(selected))
                if (selected.size > MAX_SIZE_MB * 1024 * 1024) {
                  setError(`文件超过 ${MAX_SIZE_MB} MB 限制。`)
                } else {
                  setError('')
                }
              }
            }}
          />
          <span className="knowledge-file-name">
            支持 PDF、DOCX、TXT、Markdown，单个文件不超过 {MAX_SIZE_MB} MB。
          </span>
        </label>

        <label>
          标题
          <input
            value={title}
            maxLength={300}
            onChange={(event) => setTitle(event.target.value)}
            placeholder="例如：2026 年售后政策"
          />
        </label>

        <label>
          分类
          <select
            value={category}
            onChange={(event) => setCategory(event.target.value as KnowledgeCategory)}
          >
            {Object.entries(knowledgeCategoryLabels).map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </label>

        <label>
          描述（可选）
          <textarea
            value={description}
            maxLength={2000}
            onChange={(event) => setDescription(event.target.value)}
            placeholder="简要说明文档用途，便于团队识别"
          />
        </label>

        {error ? (
          <p className="knowledge-error" role="alert">
            {error}
          </p>
        ) : null}

        <div className="knowledge-actions">
          <button className="primary" type="submit" disabled={submitting || !file}>
            {submitting ? '正在上传…' : '上传并开始处理'}
          </button>
          <span className="muted">上传成功后会在后台解析与生成向量。</span>
        </div>
      </form>
    </section>
  )
}

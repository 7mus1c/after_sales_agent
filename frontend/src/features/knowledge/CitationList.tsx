import { Link } from 'react-router'

import type { Citation } from './types'
import './knowledge.css'

/**
 * Agent 回答的引用列表。
 * 只渲染后端返回的真实引用；chunk_id 用于跳转详情页并定位切片。
 */
export function CitationList({ citations }: { citations: Citation[] }) {
  if (citations.length === 0) return null

  return (
    <section className="citation-panel" data-testid="agent-citations">
      <strong>知识库来源（{citations.length}）</strong>
      <ul className="citation-list">
        {citations.map((citation) => (
          <li key={citation.citation_id}>
            <Link
              to={`/knowledge/${citation.document_id}#chunk-${citation.chunk_id}`}
              data-testid={`citation-${citation.chunk_id}`}
            >
              {citation.document_title}
              <small>
                {citation.section_title ? `${citation.section_title}` : '知识片段'}
                {citation.page_number ? ` · 第 ${citation.page_number} 页` : ''}
              </small>
              <span className="citation-excerpt">{citation.excerpt}</span>
            </Link>
          </li>
        ))}
      </ul>
    </section>
  )
}

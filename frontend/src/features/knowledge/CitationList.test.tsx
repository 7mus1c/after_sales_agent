// @vitest-environment jsdom
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { CitationList } from './CitationList'
import type { Citation } from './types'

vi.mock('react-router', () => ({
  Link: (props: { children?: React.ReactNode; to?: string }) => (
    <a href={props.to} data-testid="citation-link">{props.children}</a>
  ),
}))

const citation: Citation = {
  citation_id: 'cit-chunk-1',
  document_id: 'doc-1',
  document_version_id: 'v1',
  chunk_id: 'chunk-1',
  document_title: '退款政策',
  page_number: 2,
  section_title: '退款时效',
  excerpt: '退款将在审核通过后 3 个工作日内原路退回。',
}

afterEach(cleanup)

describe('CitationList', () => {
  it('展示真实引用并跳转到对应切片', () => {
    render(<CitationList citations={[citation]} />)

    expect(screen.getByText('知识库来源（1）')).toBeTruthy()
    expect(screen.getByText('退款政策')).toBeTruthy()
    expect(screen.getByText(/退款时效 · 第 2 页/)).toBeTruthy()
    expect(screen.getByText(citation.excerpt)).toBeTruthy()
    expect(screen.getByTestId('citation-link').getAttribute('href')).toBe(
      '/knowledge/doc-1#chunk-chunk-1',
    )
  })

  it('没有引用时不渲染空面板', () => {
    const { container } = render(<CitationList citations={[]} />)
    expect(container.innerHTML).toBe('')
  })
})

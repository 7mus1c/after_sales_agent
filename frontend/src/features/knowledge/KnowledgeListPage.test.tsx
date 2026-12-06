// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '../../shared/http'
import { KnowledgeListPage } from './KnowledgeListPage'
import type { KnowledgeDocument } from './types'

const mocks = vi.hoisted(() => ({
  listKnowledgeDocuments: vi.fn(),
  // api 必须是稳定引用：组件 useCallback 依赖它，否则每次渲染都会重新请求。
  session: { api: {}, token: 'token' },
}))

vi.mock('../auth/session', () => ({
  useSession: () => mocks.session,
}))
vi.mock('./api', () => ({
  listKnowledgeDocuments: mocks.listKnowledgeDocuments,
}))
vi.mock('react-router', () => ({
  Link: (props: { children?: React.ReactNode; to?: string; className?: string }) => (
    <a href={props.to} className={props.className}>{props.children}</a>
  ),
}))

const now = '2026-12-07T10:00:00Z'

function doc(overrides: Partial<KnowledgeDocument>): KnowledgeDocument {
  return {
    id: 'doc-1',
    title: '退款政策',
    filename: 'refund.txt',
    mime_type: 'text/plain',
    file_size: 1024,
    category: 'policy',
    description: null,
    status: 'active',
    active_version_id: 'v1',
    active_version_number: 1,
    chunk_count: 3,
    created_by: 'u1',
    created_at: now,
    updated_at: now,
    ...overrides,
  }
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('KnowledgeListPage', () => {
  it('展示文档，并区分可检索与处理中状态', async () => {
    mocks.listKnowledgeDocuments.mockResolvedValue({
      items: [
        doc({}),
        doc({ id: 'doc-2', title: '换货政策', status: 'processing', active_version_number: null }),
      ],
      total: 2,
      page: 1,
      page_size: 20,
    })

    render(<KnowledgeListPage />)

    expect(await screen.findByText('退款政策')).toBeTruthy()
    expect(screen.getByTestId('knowledge-status-doc-1').textContent).toBe('可检索')
    // 处理中绝不能显示成已完成/可检索。
    expect(screen.getByTestId('knowledge-status-doc-2').textContent).toBe('处理中')
    expect(screen.getByText('共 2 条，第 1 / 1 页')).toBeTruthy()
  })

  it('空列表给出上传提示', async () => {
    mocks.listKnowledgeDocuments.mockResolvedValue({
      items: [],
      total: 0,
      page: 1,
      page_size: 20,
    })

    render(<KnowledgeListPage />)

    expect(await screen.findByTestId('knowledge-empty')).toBeTruthy()
  })

  it('无权限时展示后端错误，而不是空列表', async () => {
    mocks.listKnowledgeDocuments.mockRejectedValue(new ApiError('权限不足', 403))

    render(<KnowledgeListPage />)

    await waitFor(() => {
      expect(screen.getByRole('alert').textContent).toContain('权限不足')
    })
  })
})

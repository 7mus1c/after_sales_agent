// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '../../shared/http'
import { KnowledgeDetailPage } from './KnowledgeDetailPage'
import type { KnowledgeDocumentDetail } from './types'

const mocks = vi.hoisted(() => ({
  getKnowledgeDocument: vi.fn(),
  retryKnowledgeVersion: vi.fn(),
  archiveKnowledgeDocument: vi.fn(),
  uploadKnowledgeVersion: vi.fn(),
  downloadKnowledgeDocument: vi.fn(),
  // api 必须是稳定引用：详情页 loader 依赖它，否则会无限重新请求。
  session: { api: {}, token: 'token' },
}))

vi.mock('../auth/session', () => ({
  useSession: () => mocks.session,
}))
vi.mock('./api', () => ({
  getKnowledgeDocument: mocks.getKnowledgeDocument,
  retryKnowledgeVersion: mocks.retryKnowledgeVersion,
  archiveKnowledgeDocument: mocks.archiveKnowledgeDocument,
  uploadKnowledgeVersion: mocks.uploadKnowledgeVersion,
  downloadKnowledgeDocument: mocks.downloadKnowledgeDocument,
}))
vi.mock('react-router', () => ({
  Link: (props: { children?: React.ReactNode; to?: string }) => <a href={props.to}>{props.children}</a>,
  useParams: () => ({ documentId: 'doc-1' }),
  useLocation: () => ({ hash: '', state: null }),
}))

const now = '2026-12-07T10:00:00Z'

function detail(overrides: Partial<KnowledgeDocumentDetail> = {}): KnowledgeDocumentDetail {
  return {
    document: {
      id: 'doc-1',
      title: '退款政策',
      filename: 'refund.txt',
      mime_type: 'text/plain',
      file_size: 2048,
      category: 'policy',
      description: '售后政策',
      status: 'active',
      active_version_id: 'v2',
      active_version_number: 2,
      chunk_count: 1,
      created_by: 'u1',
      created_at: now,
      updated_at: now,
    },
    versions: [
      {
        id: 'v2',
        version_number: 2,
        status: 'failed',
        error_message: 'Embedding 维度与当前索引空间不一致。',
        chunk_count: 0,
        file_hash: 'a',
        embedding_model: null,
        embedding_dimension: null,
        created_at: now,
        processed_at: null,
      },
      {
        id: 'v1',
        version_number: 1,
        status: 'completed',
        error_message: null,
        chunk_count: 1,
        file_hash: 'b',
        embedding_model: 'doubao-embedding-vision-250615',
        embedding_dimension: 2048,
        created_at: now,
        processed_at: now,
      },
    ],
    active_version: null,
    chunks: [
      {
        id: 'chunk-1',
        chunk_index: 0,
        content: '签收后 7 天内支持无理由退货。',
        page_number: 1,
        section_title: '退款政策',
        start_offset: 0,
        end_offset: 18,
      },
    ],
    ...overrides,
  }
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  vi.restoreAllMocks()
})

describe('KnowledgeDetailPage', () => {
  it('展示版本状态与切片，失败版本可重新处理', async () => {
    mocks.getKnowledgeDocument.mockResolvedValue(detail())
    mocks.retryKnowledgeVersion.mockResolvedValue(detail())

    render(<KnowledgeDetailPage />)

    expect(await screen.findByTestId('knowledge-detail')).toBeTruthy()
    expect(screen.getByTestId('knowledge-detail-status').textContent).toBe('可检索')
    expect(screen.getByText('Embedding 维度与当前索引空间不一致。')).toBeTruthy()
    expect(screen.getByTestId('knowledge-chunk-chunk-1').textContent).toContain('签收后 7 天内')

    fireEvent.click(screen.getByTestId('knowledge-retry-v2'))
    await waitFor(() => {
      expect(mocks.retryKnowledgeVersion).toHaveBeenCalledWith({}, 'doc-1', 'v2')
    })
  })

  it('下载与归档调用真实 API', async () => {
    mocks.getKnowledgeDocument.mockResolvedValue(detail())
    mocks.archiveKnowledgeDocument.mockResolvedValue(null)
    vi.spyOn(window, 'confirm').mockReturnValue(true)

    render(<KnowledgeDetailPage />)
    await screen.findByTestId('knowledge-detail')

    fireEvent.click(screen.getByTestId('knowledge-download'))
    await waitFor(() => {
      expect(mocks.downloadKnowledgeDocument).toHaveBeenCalledWith('token', 'doc-1', 'refund.txt')
    })

    fireEvent.click(screen.getByTestId('knowledge-archive'))
    await waitFor(() => {
      expect(mocks.archiveKnowledgeDocument).toHaveBeenCalledWith({}, 'doc-1')
    })
  })

  it('上传新版本后提示旧版本仍可检索', async () => {
    mocks.getKnowledgeDocument.mockResolvedValue(detail())
    mocks.uploadKnowledgeVersion.mockResolvedValue({
      document: detail().document,
      version: { id: 'v3', version_number: 3 },
      message: 'queued',
    })

    render(<KnowledgeDetailPage />)
    await screen.findByTestId('knowledge-detail')

    const file = new File(['new version'], 'policy-v3.txt', { type: 'text/plain' })
    fireEvent.change(screen.getByTestId('knowledge-version-input'), {
      target: { files: [file] },
    })
    fireEvent.click(screen.getByRole('button', { name: '上传新版本' }))

    await waitFor(() => {
      expect(mocks.uploadKnowledgeVersion).toHaveBeenCalledWith({}, 'doc-1', file)
      expect(screen.getByText(/旧版本在新版本完成前继续可检索/)).toBeTruthy()
    })
  })

  it('无权限时展示明确提示', async () => {
    mocks.getKnowledgeDocument.mockRejectedValue(new ApiError('权限不足', 403))

    render(<KnowledgeDetailPage />)

    await waitFor(() => {
      expect(screen.getByRole('alert').textContent).toContain('权限不足')
    })
  })

  it('处理中不显示为完成，并展示处理中提示', async () => {
    const pending = detail()
    pending.document = {
      ...pending.document,
      status: 'processing',
      active_version_id: null,
      active_version_number: null,
      chunk_count: 0,
    }
    pending.versions = []
    pending.chunks = []
    mocks.getKnowledgeDocument.mockResolvedValue(pending)

    render(<KnowledgeDetailPage />)

    expect((await screen.findByTestId('knowledge-detail-status')).textContent).toBe('处理中')
    expect(screen.getByText(/不会显示为已完成/)).toBeTruthy()
    expect(screen.getByTestId('knowledge-chunks-empty')).toBeTruthy()
  })
})

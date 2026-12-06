// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '../../shared/http'
import { KnowledgeUploadPage } from './KnowledgeUploadPage'

const mocks = vi.hoisted(() => ({
  uploadKnowledgeDocument: vi.fn(),
  navigate: vi.fn(),
  session: { api: {}, token: 'token' },
}))

vi.mock('../auth/session', () => ({
  useSession: () => mocks.session,
}))
vi.mock('./api', () => ({
  uploadKnowledgeDocument: mocks.uploadKnowledgeDocument,
}))
vi.mock('react-router', () => ({
  Link: (props: { children?: React.ReactNode; to?: string }) => <a href={props.to}>{props.children}</a>,
  useNavigate: () => mocks.navigate,
}))

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('KnowledgeUploadPage', () => {
  it('选择文件后自动填标题，上传成功跳到详情页', async () => {
    mocks.uploadKnowledgeDocument.mockResolvedValue({
      document: { id: 'doc-9' },
      version: { id: 'v1', version_number: 1 },
      message: '文件已保存，后台正在解析与生成向量。',
    })

    render(<KnowledgeUploadPage />)
    const file = new File(['退款政策内容'], 'refund-policy.txt', { type: 'text/plain' })
    fireEvent.change(screen.getByTestId('knowledge-file-input'), {
      target: { files: [file] },
    })
    expect((screen.getByPlaceholderText('例如：2026 年售后政策') as HTMLInputElement).value)
      .toBe('refund-policy')

    fireEvent.click(screen.getByRole('button', { name: '上传并开始处理' }))

    await waitFor(() => {
      expect(mocks.uploadKnowledgeDocument).toHaveBeenCalledTimes(1)
      expect(mocks.navigate).toHaveBeenCalledWith('/knowledge/doc-9', {
        state: { notice: '文件已保存，后台正在解析与生成向量。' },
      })
    })
  })

  it('后端拒绝时展示安全错误文案', async () => {
    mocks.uploadKnowledgeDocument.mockRejectedValue(
      new ApiError('仅支持 PDF、DOCX、TXT、Markdown 文件。', 400),
    )

    render(<KnowledgeUploadPage />)
    fireEvent.change(screen.getByTestId('knowledge-file-input'), {
      target: { files: [new File(['x'], 'bad.exe', { type: 'application/octet-stream' })] },
    })
    fireEvent.click(screen.getByRole('button', { name: '上传并开始处理' }))

    await waitFor(() => {
      expect(screen.getByRole('alert').textContent).toContain('仅支持 PDF')
    })
    expect(mocks.navigate).not.toHaveBeenCalled()
  })

  it('未选择文件时不允许提交', () => {
    render(<KnowledgeUploadPage />)
    const button = screen.getByRole('button', { name: '上传并开始处理' }) as HTMLButtonElement
    expect(button.disabled).toBe(true)
  })
})

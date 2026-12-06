// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Complaint } from './types'
import { NewComplaintPage } from './NewComplaintPage'

const mocks = vi.hoisted(() => ({ createComplaint: vi.fn() }))

const session = vi.hoisted(() => ({
  api: {},
  token: 'test-token',
  onUnauthorized: vi.fn(),
}))

vi.mock('./api', () => ({ createComplaint: mocks.createComplaint }))
vi.mock('../auth/session', () => ({ useSession: () => session }))

const API = session.api

const COMPLAINT: Complaint = {
  id: 'c-1',
  order_id: null,
  ticket_id: null,
  created_by: 'user-1',
  assignee_id: null,
  title: '客服态度差',
  description: '沟通中多次被挂断',
  level: 'high',
  status: 'open',
  escalation_reason: null,
  created_at: '2026-12-06T03:00:00Z',
  updated_at: '2026-12-06T03:00:00Z',
}

function renderPage(url = '/complaints/new') {
  return render(
    <MemoryRouter initialEntries={[url]}>
      <NewComplaintPage />
    </MemoryRouter>,
  )
}

async function submit() {
  await act(async () => {
    fireEvent.submit(screen.getByTestId('complaint-form'))
  })
}

beforeEach(() => {
  mocks.createComplaint.mockReset().mockResolvedValue(COMPLAINT)
})

afterEach(() => cleanup())

describe('NewComplaintPage', () => {
  it('填写标题、描述与等级后创建投诉', async () => {
    renderPage('/complaints/new?order_id=11111111-1111-1111-1111-111111111111')
    fireEvent.change(screen.getByTestId('complaint-title'), { target: { value: ' 客服态度差 ' } })
    fireEvent.change(screen.getByTestId('complaint-description'), {
      target: { value: ' 沟通中多次被挂断 ' },
    })
    fireEvent.change(screen.getByTestId('complaint-level'), { target: { value: 'high' } })
    await submit()
    await waitFor(() => expect(mocks.createComplaint).toHaveBeenCalledTimes(1))
    const [api, body] = mocks.createComplaint.mock.calls[0]
    expect(api).toBe(API)
    expect(body).toEqual({
      title: '客服态度差',
      description: '沟通中多次被挂断',
      level: 'high',
      order_id: '11111111-1111-1111-1111-111111111111',
    })
  })

  it('缺失标题时阻止提交', async () => {
    renderPage()
    fireEvent.change(screen.getByTestId('complaint-description'), { target: { value: '描述' } })
    await submit()
    expect((await screen.findByTestId('complaint-error')).textContent).toContain('投诉标题')
    expect(mocks.createComplaint).not.toHaveBeenCalled()
  })

  it('关联订单 ID 非法时阻止提交', async () => {
    renderPage()
    fireEvent.change(screen.getByTestId('complaint-title'), { target: { value: '标题' } })
    fireEvent.change(screen.getByTestId('complaint-description'), { target: { value: '描述' } })
    fireEvent.change(screen.getByTestId('complaint-order'), { target: { value: 'not-a-uuid' } })
    await submit()
    expect((await screen.findByTestId('complaint-error')).textContent).toContain('UUID')
    expect(mocks.createComplaint).not.toHaveBeenCalled()
  })

  it('请求进行中重复提交只发送一次', async () => {
    mocks.createComplaint.mockImplementation(() => new Promise(() => undefined))
    renderPage()
    fireEvent.change(screen.getByTestId('complaint-title'), { target: { value: '标题' } })
    fireEvent.change(screen.getByTestId('complaint-description'), { target: { value: '描述' } })
    await submit()
    await act(async () => {
      fireEvent.submit(screen.getByTestId('complaint-form'))
      fireEvent.submit(screen.getByTestId('complaint-form'))
    })
    expect(mocks.createComplaint).toHaveBeenCalledTimes(1)
  })
})

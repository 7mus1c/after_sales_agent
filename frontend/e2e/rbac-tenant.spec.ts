import { expect, test } from './fixtures'

import { createTicket, loadSeed, login, logout, uniqueName } from './helpers'

const seed = loadSeed()

async function sessionToken(page: import('@playwright/test').Page) {
  const token = await page.evaluate(() =>
    sessionStorage.getItem('after-sales.session'),
  )
  expect(token).toBeTruthy()
  return token as string
}

test.describe('角色权限与租户隔离', () => {
  test('客户不能执行审批与客服操作，且看不到其他租户的工单', async ({ page }) => {
    await login(page, seed, seed.customer)

    // 1. 普通客户没有主管审批权限
    await page.goto('/approvals')
    await expect(page.getByTestId('approval-forbidden')).toBeVisible()

    // 2. 普通客户不能执行客服专属写操作（PATCH 工单）
    const title = uniqueName('租户隔离工单')
    const ticketId = await createTicket(page, title, '跨租户访问必须被拒绝。')
    const customerToken = await sessionToken(page)
    const patch = await page.request.patch(`/api/v1/tickets/${ticketId}`, {
      headers: { Authorization: `Bearer ${customerToken}` },
      data: { title: '客户越权修改' },
    })
    expect(patch.status()).toBe(403)

    // 3. 另一个租户的客户看不到、也读不到该工单
    await logout(page)
    await login(page, seed, seed.other, seed.other_tenant_code)
    await expect(page.getByRole('heading', { name: '工单管理' })).toBeVisible()
    await expect(page.getByRole('link', { name: title })).toHaveCount(0)

    const otherToken = await sessionToken(page)
    const crossRead = await page.request.get(`/api/v1/tickets/${ticketId}`, {
      headers: { Authorization: `Bearer ${otherToken}` },
    })
    expect(crossRead.status()).toBe(404)

    const crossApprove = await page.request.post(
      `/api/v1/agent/approvals/00000000-0000-0000-0000-000000000001/approve`,
      { headers: { Authorization: `Bearer ${otherToken}` } },
    )
    // 无审批权限 → 403；错误 ID 也不会泄漏存在性
    expect([403, 404]).toContain(crossApprove.status())
  })
})

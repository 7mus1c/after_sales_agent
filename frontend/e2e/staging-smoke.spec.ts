import fs from 'node:fs'

import { expect, test } from './fixtures'

import { createTicket, login, uniqueName, waitForRunStatus } from './helpers'
import type { SeedConfig } from './helpers'

/**
 * staging / 已部署环境的浏览器冒烟：
 * 登录 → 创建工单 → Agent Run → 等待 Worker → SSE 终态 → 轨迹刷新 → 历史工单仍在。
 *
 * 账号由受控部署环境的 Variables / Secrets 提供，不读取本地种子文件。
 */
const seed: SeedConfig = {
  tenant_code: process.env.E2E_SMOKE_TENANT_CODE ?? '',
  other_tenant_code: '',
  password: process.env.E2E_SMOKE_PASSWORD ?? '',
  customer: process.env.E2E_SMOKE_USERNAME ?? '',
  supervisor: '',
  agent: '',
  other: '',
  order_id: '',
}

test.describe('已部署环境冒烟', () => {
  test('登录、建单、Agent Run、SSE 终态、刷新后数据仍在', async ({ page }) => {
    expect(seed.tenant_code).toBeTruthy()
    expect(seed.customer).toBeTruthy()
    expect(seed.password).toBeTruthy()

    await login(page, seed, seed.customer)

    // 回滚前创建的工单必须在回滚后仍然存在
    const expected = process.env.E2E_EXPECT_TICKET
    if (expected) {
      await expect(
        page.getByRole('link', { name: expected }).first(),
      ).toBeVisible({ timeout: 30_000 })
    }

    const title = uniqueName('STAGING')
    await createTicket(page, title, '已部署环境 smoke：部署与回滚数据一致性。')
    await expect(page.getByRole('heading', { name: title })).toBeVisible()

    await page.goto('/agent')
    await page.getByLabel('发送消息').fill('退货政策是什么')
    await page.getByRole('button', { name: '发送', exact: true }).click()
    const traceLink = page.locator('[data-testid^="trace-link-"]').last()
    await traceLink.waitFor({ state: 'visible', timeout: 30_000 })
    await waitForRunStatus(page, '已完成', 60_000)

    await traceLink.click()
    await expect(page.getByTestId('trace-run-status')).toHaveText('已完成')
    await page.reload()
    await expect(page.getByTestId('trace-run-status')).toHaveText('已完成')

    await page.goto('/tickets')
    await expect(page.getByRole('link', { name: title }).first()).toBeVisible()

    const ticketFile = process.env.E2E_TICKET_FILE
    if (ticketFile) {
      fs.writeFileSync(ticketFile, title, 'utf-8')
    }
  })
})

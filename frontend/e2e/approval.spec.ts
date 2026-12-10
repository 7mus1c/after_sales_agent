import { expect, test } from './fixtures'

import {
  loadSeed,
  login,
  logout,
  sendAgentMessage,
  uniqueName,
  waitForRunStatus,
} from './helpers'

const seed = loadSeed()

test.describe('人工审批与业务结果', () => {
  test('高风险工具 Run 等待审批，主管批准后业务与 Run 状态一致', async ({
    page,
  }) => {
    const marker = uniqueName('电池鼓包')
    const ticketTitle = `E2E-${marker}`

    await login(page, seed, seed.customer)
    const runId = await sendAgentMessage(page, `创建工单 ${marker}`)
    expect(runId).toBeTruthy()
    await waitForRunStatus(page, '等待审批')

    // 普通客户没有审批权限
    await page.goto('/approvals')
    await expect(page.getByTestId('approval-forbidden')).toBeVisible()

    // 切换到主管账号处理审批
    await logout(page)
    await login(page, seed, seed.supervisor)
    await page.goto('/approvals')

    const row = page
      .locator('[data-testid^="approval-row-"]')
      .filter({ hasText: 'create_ticket_tool' })
    await row.first().waitFor({ state: 'visible' })
    await row.first().click()
    await expect(page.getByTestId('approval-detail')).toBeVisible()

    const payload = await page.getByTestId('approval-payload').innerText()
    expect(payload).toContain(marker)

    await page.getByTestId('approval-approve').click()
    await expect(page.getByTestId('approval-notice')).toContainText('已批准')

    // 审批通过后，真实 Worker 恢复执行并落库工单（等待业务结果出现）
    await expect
      .poll(
        async () => {
          await page.goto('/tickets')
          return page
            .getByRole('link', { name: ticketTitle })
            .first()
            .waitFor({ state: 'visible', timeout: 3_000 })
            .then(() => 1)
            .catch(() => 0)
        },
        { timeout: 60_000, intervals: [1_000, 2_000] },
      )
      .toBe(1)

    // 审计链路同步留痕：工具建单 + 审批通过
    await page.goto('/audit')
    await page.getByTestId('audit-filter-action').fill('ticket.created')
    await page.getByTestId('audit-search').click()
    await expect(
      page.getByTestId('audit-list').getByText('创建工单').first(),
    ).toBeVisible({ timeout: 30_000 })

    await page.getByTestId('audit-filter-action').fill('approval.approved')
    await page.getByTestId('audit-search').click()
    await expect(
      page.getByTestId('audit-list').getByText('审批通过').first(),
    ).toBeVisible({ timeout: 30_000 })

    // 执行轨迹按申请人隔离：回到客户账号查看 Run 终态与业务结果
    await logout(page)
    await login(page, seed, seed.customer)

    await expect
      .poll(
        async () => {
          await page.goto(`/agent/runs/${runId}`)
          return page
            .getByTestId('trace-run-status')
            .innerText()
            .catch(() => '')
        },
        { timeout: 60_000, intervals: [1_000, 2_000] },
      )
      .toBe('已完成')

    await page.goto('/tickets')
    await expect(page.getByRole('link', { name: ticketTitle }).first()).toBeVisible()
  })
})

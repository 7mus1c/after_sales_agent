import { expect, test } from './fixtures'

import { loadSeed, login, sendAgentMessage, waitForRunStatus } from './helpers'

const seed = loadSeed()

test.describe('Agent Run 与执行轨迹', () => {
  test('浏览器发起对话、Worker 执行、查看轨迹与事件、刷新后仍可回放', async ({
    page,
  }) => {
    await login(page, seed, seed.customer)

    const message = '退货政策是什么'
    const runId = await sendAgentMessage(page, message)
    expect(runId).toBeTruthy()

    // 真实 Worker 执行完成后，页面收到终态事件
    await waitForRunStatus(page, '已完成')

    // 事件时间线包含 Step 与 Tool 事件（SSE 实时推送 + 历史合并）
    await page.getByRole('button', { name: /事件时间线/ }).click()
    await expect(page.locator('[data-event-type="step_started"]').first()).toBeVisible()
    await expect(page.locator('[data-event-type="step_completed"]').first()).toBeVisible()
    await expect(page.locator('[data-event-type="tool_completed"]').first()).toBeVisible()

    // 打开执行轨迹控制台
    await page.locator('[data-testid^="trace-link-"]').last().click()
    await expect(page).toHaveURL(new RegExp(`/agent/runs/${runId}$`))
    await expect(page.getByTestId('trace-run-status')).toHaveText('已完成')
    await expect(page.getByTestId('trace-tool-count')).not.toHaveText('0 次')

    // 刷新后仍能从数据库读取历史 Run
    await page.reload()
    await expect(page.getByTestId('trace-run-status')).toHaveText('已完成')
    await expect(page.getByText(message)).toBeVisible()
  })
})

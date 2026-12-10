import { expect, test } from './fixtures'

import { loadSeed, login, sendAgentMessage, waitForRunStatus } from './helpers'

const seed = loadSeed()

test.describe('SSE 断线重连', () => {
  test('断开事件连接后自动重连，补齐历史且不产生重复事件', async ({ page }) => {
    let aborted = false
    let streamRequests = 0

    await page.route('**/api/v1/agent/runs/*/events/stream*', async (route) => {
      streamRequests += 1
      if (!aborted) {
        // 第一次连接：等待页面进入订阅后再模拟网络中断
        aborted = true
        await new Promise((resolve) => setTimeout(resolve, 800))
        await route.abort('connectionreset')
        return
      }
      await route.continue()
    })

    await login(page, seed, seed.customer)
    const runId = await sendAgentMessage(page, '退货政策是什么')
    expect(runId).toBeTruthy()

    await waitForRunStatus(page, '已完成', 60_000)
    expect(aborted).toBe(true)
    expect(streamRequests).toBeGreaterThanOrEqual(2)

    // 展开时间线：seq 唯一且连续，证明重连补齐历史后没有重复事件
    await page.getByRole('button', { name: /事件时间线/ }).click()
    const seqTexts = await page
      .locator('[data-testid^="timeline-"] .timeline-list .timeline-seq')
      .allInnerTexts()
    const seqs = seqTexts.map((text) => Number(text.replace('#', '')))
    expect(seqs.length).toBeGreaterThan(2)
    expect(new Set(seqs).size).toBe(seqs.length)
    expect(seqs).toEqual([...seqs].sort((a, b) => a - b))
    expect(seqs).toEqual(Array.from({ length: seqs.length }, (_, index) => index + 1))

    // 最终状态展示正确
    await expect(page.locator('[data-testid^="run-badge-"]').last()).toHaveText(
      '已完成',
    )
  })
})

import { expect, test } from './fixtures'

import { createTicket, loadSeed, login, uniqueName } from './helpers'

const seed = loadSeed()

test.describe('登录与工单业务', () => {
  test('登录、刷新保持会话、创建并查询工单', async ({ page }) => {
    await page.goto('/login')
    await expect(page.getByRole('heading', { name: '登录工作台' })).toBeVisible()

    await login(page, seed, seed.customer)
    await expect(page.getByRole('heading', { name: '工单管理' })).toBeVisible()

    // 刷新后登录态保持（sessionStorage + RequireSession）
    await page.reload()
    await expect(page).toHaveURL(/\/tickets$/)
    await expect(page.getByRole('heading', { name: '工单管理' })).toBeVisible()

    const title = uniqueName('浏览器建单')
    const description = 'E2E 验收：屏幕闪烁，需要售后检测。'
    const ticketId = await createTicket(page, title, description)

    // 详情页
    await expect(page.getByRole('heading', { name: title })).toBeVisible()
    await expect(page.getByText(description)).toBeVisible()

    // 列表可查询到
    await page.getByRole('link', { name: '← 工单列表' }).click()
    await expect(page).toHaveURL(/\/tickets$/)
    await expect(page.getByRole('link', { name: title })).toBeVisible()

    // 刷新详情仍可读取
    await page.goto(`/tickets/${ticketId}`)
    await page.reload()
    await expect(page.getByRole('heading', { name: title })).toBeVisible()
  })

  test('未登录访问受保护页面会跳转登录', async ({ page }) => {
    await page.goto('/tickets')
    await expect(page).toHaveURL(/\/login$/)
    await expect(page.getByRole('heading', { name: '登录工作台' })).toBeVisible()
  })
})

import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import type { Page } from '@playwright/test'

const currentDir = path.dirname(fileURLToPath(import.meta.url))

export interface SeedConfig {
  tenant_code: string
  other_tenant_code: string
  password: string
  customer: string
  supervisor: string
  agent: string
  other: string
  order_id: string
}

/**
 * 账号来源优先级：
 * 1. 环境变量（staging / CI，凭据来自受控 Secrets）；
 * 2. 本地 `.seed.json`（由 backend/tests/e2e_seed.py 生成）。
 * 两者都没有时直接失败，避免误用开发环境账号。
 */
export function loadSeed(): SeedConfig {
  const fromEnv =
    process.env.E2E_TENANT_CODE &&
    process.env.E2E_CUSTOMER_USERNAME &&
    process.env.E2E_SUPERVISOR_USERNAME &&
    process.env.E2E_PASSWORD

  if (fromEnv) {
    return {
      tenant_code: process.env.E2E_TENANT_CODE!,
      other_tenant_code: process.env.E2E_OTHER_TENANT_CODE ?? '',
      password: process.env.E2E_PASSWORD!,
      customer: process.env.E2E_CUSTOMER_USERNAME!,
      supervisor: process.env.E2E_SUPERVISOR_USERNAME!,
      agent: process.env.E2E_AGENT_USERNAME ?? '',
      other: process.env.E2E_OTHER_USERNAME ?? '',
      order_id: process.env.E2E_ORDER_ID ?? '',
    }
  }

  const file = path.resolve(currentDir, '.seed.json')
  if (!fs.existsSync(file)) {
    throw new Error(
      '缺少 E2E 账号配置：请设置 E2E_TENANT_CODE 等环境变量，' +
        '或先运行 scripts/e2e.sh 生成 frontend/e2e/.seed.json。',
    )
  }
  return JSON.parse(fs.readFileSync(file, 'utf-8')) as SeedConfig
}

export function uniqueName(prefix: string): string {
  return `${prefix}-${Date.now()}-${Math.floor(Math.random() * 10_000)}`
}

export async function login(
  page: Page,
  seed: SeedConfig,
  username: string,
  tenantCode = seed.tenant_code,
): Promise<void> {
  await page.goto('/login')
  await page.getByLabel('租户编码').fill(tenantCode)
  await page.getByLabel('用户名').fill(username)
  await page.getByLabel('密码').fill(seed.password)
  await page.getByRole('button', { name: '登录', exact: true }).click()
  // 登录成功后统一落到工单列表：避免 RequireSession 的 state.from
  // 把不同用例带到上一个账号停留的页面。
  await page.waitForURL((url) => !url.pathname.endsWith('/login'))
  await page.goto('/tickets')
  await page.getByRole('heading', { name: '工单管理' }).waitFor()
}

export async function logout(page: Page): Promise<void> {
  await page.getByRole('button', { name: '退出登录' }).click()
  await page.waitForURL(/\/login$/)
}

export async function createTicket(
  page: Page,
  title: string,
  description: string,
): Promise<string> {
  await page.goto('/tickets/new')
  await page.getByLabel('标题').fill(title)
  await page.getByLabel('问题描述').fill(description)
  await page.getByRole('button', { name: '创建工单' }).click()
  await page.waitForURL(/\/tickets\/[0-9a-f-]{36}$/)
  const match = /\/tickets\/([0-9a-f-]{36})$/.exec(page.url())
  if (!match) throw new Error(`无法从 URL 解析工单 ID：${page.url()}`)
  return match[1]
}

/** 发送 Agent 消息，返回该条对话的 Run ID（若已创建）。 */
export async function sendAgentMessage(
  page: Page,
  message: string,
  options: { waitForRun?: boolean } = {},
): Promise<string | null> {
  await page.goto('/agent')
  const composer = page.getByLabel('发送消息')
  await composer.fill(message)
  await page.getByRole('button', { name: '发送', exact: true }).click()

  if (options.waitForRun === false) return null

  const traceLink = page.locator('[data-testid^="trace-link-"]').last()
  await traceLink.waitFor({ state: 'visible', timeout: 30_000 })
  const href = await traceLink.getAttribute('href')
  const match = href ? /\/agent\/runs\/([0-9a-f-]{36})/.exec(href) : null
  if (!match) throw new Error('无法从执行轨迹链接解析 Run ID')
  return match[1]
}

/** 等待 Agent 页面某条 Run 进入指定状态。 */
export async function waitForRunStatus(
  page: Page,
  statusLabel: string,
  timeout = 45_000,
): Promise<void> {
  await page
    .locator('[data-testid^="run-badge-"]')
    .last()
    .filter({ hasText: statusLabel })
    .waitFor({ state: 'visible', timeout })
}

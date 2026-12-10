import { defineConfig, devices } from '@playwright/test'

const baseURL = process.env.E2E_BASE_URL ?? 'http://127.0.0.1:4173'

/**
 * 浏览器级 E2E：真实前端生产构建（vite preview）+ 真实 API + Worker + PostgreSQL。
 * 不使用组件测试代替，也不 Mock 业务接口。
 */
export default defineConfig({
  testDir: './e2e',
  // staging 冒烟只使用部署环境账号，默认回归不包含它。
  testIgnore: process.env.E2E_INCLUDE_STAGING_SMOKE
    ? []
    : ['**/staging-smoke.spec.ts'],
  timeout: 90_000,
  expect: { timeout: 20_000 },
  fullyParallel: false,
  workers: 1,
  retries: process.env.CI ? 1 : 0,
  reporter: [
    ['list'],
    ['html', { outputFolder: '../artifacts/playwright-report', open: 'never' }],
    ['junit', { outputFile: '../artifacts/playwright-junit.xml' }],
  ],
  outputDir: '../artifacts/playwright-results',
  use: {
    baseURL,
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    // 视频需要 ffmpeg 二进制；截图 + Trace 已满足失败诊断要求。
    video: 'off',
    actionTimeout: 15_000,
    navigationTimeout: 30_000,
  },
  projects: [
    {
      name: 'chromium',
      use: {
        ...devices['Desktop Chrome'],
        // CI 使用 Playwright 自带 Chromium；本地可用系统 Chrome 规避下载。
        channel: process.env.E2E_BROWSER_CHANNEL,
      },
    },
  ],
})

import { expect as baseExpect, test as base } from '@playwright/test'

/**
 * 在基础 test 上补充控制台诊断：
 * 失败时把浏览器 console.error / 未捕获异常附加到测试报告，
 * 与 Playwright Trace、截图一起用于定位问题。
 */
export const test = base.extend({
  page: async ({ page }, use, testInfo) => {
    const errors: string[] = []
    page.on('console', (message) => {
      if (message.type() === 'error') {
        errors.push(`[console.error] ${message.text()}`)
      }
    })
    page.on('pageerror', (error) => {
      errors.push(`[pageerror] ${error.message}`)
    })

    // oxlint-disable-next-line react-hooks/rules-of-hooks -- Playwright fixture 的 use 回调不是 React Hook
    await use(page)

    if (errors.length > 0) {
      await testInfo.attach('console-errors.log', {
        body: errors.join('\n'),
        contentType: 'text/plain',
      })
    }
  },
})

export const expect = baseExpect

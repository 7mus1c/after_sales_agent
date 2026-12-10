import react from '@vitejs/plugin-react'
import { defineConfig } from 'vitest/config'

// https://vite.dev/config/
export default defineConfig({
  plugins: [react()],
  // 浏览器 E2E 由 Playwright 运行，不能被打包进 Vitest 单元测试。
  test: {
    exclude: ['e2e/**', 'node_modules/**', 'dist/**'],
  },
  server: {
    proxy: {
      '/api': process.env.BACKEND_URL ?? 'http://127.0.0.1:8000',
    },
  },
  // 生产构建的等价前端服务：E2E 使用 `vite preview` 提供真实 dist，
  // 并通过同一代理规则把 /api（含 SSE）转发到后端。
  preview: {
    proxy: {
      '/api': process.env.BACKEND_URL ?? 'http://127.0.0.1:8000',
    },
  },
})

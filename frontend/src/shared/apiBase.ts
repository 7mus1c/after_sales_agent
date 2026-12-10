// API Base URL 运行时配置。
//
// 默认值 '/api'（相对路径）：生产环境由 Nginx 同源代理 /api → API 服务，
// 不依赖 Vite dev proxy（它只在 `vite dev` 中生效）。
//
// 运行时覆盖：部署时可在 index.html 之前注入全局配置，无需重新构建镜像：
//   <script src="/config.js"></script>  // 可选文件
//   // config.js 内容示例：
//   // window.__APP_CONFIG__ = { apiBaseUrl: 'https://api.example.com' }
//
// 安全约定：API 地址不是 Secret，任何前端可读；任何 Secret 都不得编译进
// 前端静态资源，认证完全依赖用户 JWT。

declare global {
  interface Window {
    __APP_CONFIG__?: { apiBaseUrl?: string }
  }
}

function trimTrailingSlash(value: string): string {
  return value.endsWith('/') ? value.slice(0, -1) : value
}

export function getApiBase(): string {
  const configured = globalThis.window?.__APP_CONFIG__?.apiBaseUrl
  const base = trimTrailingSlash(configured?.trim() || '/api')
  return base
}

/** 拼接 v1 API 完整路径：`getApiV1Url('/auth/login')` → `/api/v1/auth/login`。 */
export function getApiV1Url(path: string): string {
  return `${getApiBase()}/v1${path}`
}

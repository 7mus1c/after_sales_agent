# 售后工作台前端

## 本地启动

Vite 支持 Node.js 20.19+ 的 20.x 版本，以及 Node.js 22.12+。启动 FastAPI 后，在 `frontend` 目录运行以下命令。

```bash
npm ci
npm run dev
```

Vite 将 `/api` 代理到 `http://127.0.0.1:8000`。后端地址不同时，用 `BACKEND_URL` 环境变量启动 Vite。构建和检查命令为 `npm run build` 与 `npm run lint`。

## 目录

```text
src/
├── App.tsx           # 组合路由与会话 Provider
├── app/              # 路由表、默认跳转和页面不存在时的处理
├── layouts/          # 工作台外壳和导航
├── features/
│   ├── auth/         # 登录页、会话、认证 API、登录守卫
│   ├── tickets/      # 工单列表、新建、详情、类型、API 和样式
│   └── agent/        # 对话页、会话内的对话状态、Agent API 和样式
└── shared/           # 通用 HTTP 请求、查询状态、品牌与错误界面
```

每个业务目录持有自己的页面、接口契约和样式。页面通过各自业务目录的 API 函数调用 FastAPI，这些函数复用 `shared/http.ts` 的请求与错误处理。会话负责给受保护的请求携带 Bearer Token，并在收到 401 后清理会话。访问受保护页面时，登录成功会回到原路径和查询参数。

## 路由

| 地址 | 页面 |
| --- | --- |
| `/login` | 登录 |
| `/tickets` | 工单列表。状态、优先级和页码存放在查询参数中 |
| `/tickets/new` | 新建工单 |
| `/tickets/:ticketId` | 工单详情 |
| `/agent` | Agent 助手 |

根路径跳转到工单列表，旧版带 `#` 的工单和 Agent 链接会跳转到当前路径。生产部署时，静态站点需要把页面深链接回退到 `index.html`，同时将同源的 `/api` 转发给 FastAPI。

## 依赖

React 与 TypeScript 负责页面和类型，Vite 负责本地开发和构建，Oxlint 负责静态检查。React Router 负责页面匹配、嵌套路由、导航和查询参数。请求使用原生 `fetch`，会话与工作台内的对话记录使用 React Context，表单状态留在对应页面。

后续 Run、SSE 和审批页面可按各自业务建立目录。出现跨页数据缓存和失效需求时评估 TanStack Query，出现跨业务的客户端状态时评估 Zustand，后台表格与表单需要统一组件时评估 Ant Design。Agent 首版使用项目的 REST 接口，`@langchain/react` 可在接入兼容流协议时单独评估。

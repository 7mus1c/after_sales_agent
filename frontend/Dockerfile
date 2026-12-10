# 前端生产镜像：Node 24 构建静态资源，Nginx 提供服务。多阶段构建，
# node_modules、源码与开发依赖不进入最终镜像。

FROM node:24-alpine AS builder

WORKDIR /app

# 先复制依赖清单再安装，依赖不变时命中缓存层
COPY package.json package-lock.json ./
RUN npm ci

COPY . .

# TypeScript 类型检查 + Vite 生产构建（tsc -b && vite build）
RUN npm run build

FROM nginx:1.29-alpine AS runtime

# 安全修复：基础镜像内置的 brotli-libs 1.2.0-r0 存在 CRITICAL 漏洞
# （CVE-2026-111497，Out-of-Bounds Write），Alpine v3.23 已发布 1.2.1-r0。
# 只升级该包，避免整机升级带来不可控变更；Trivy 仍以 CRITICAL 阻断构建。
RUN apk upgrade --no-cache brotli-libs

# SPA 静态资源服务与 history fallback 配置
COPY nginx.conf /etc/nginx/conf.d/default.conf

COPY --from=builder /app/dist /usr/share/nginx/html

EXPOSE 80

CMD ["nginx", "-g", "daemon off;"]

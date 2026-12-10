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

# SPA 静态资源服务与 history fallback 配置
COPY nginx.conf /etc/nginx/conf.d/default.conf

COPY --from=builder /app/dist /usr/share/nginx/html

EXPOSE 80

CMD ["nginx", "-g", "daemon off;"]

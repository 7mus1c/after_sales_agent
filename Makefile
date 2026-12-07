# 开发环境统一入口。
# 具体实现见 scripts/dev.sh；这里只做命令映射，避免 Makefile 里堆积进程管理逻辑。

.PHONY: dev dev-down dev-logs dev-status

# 启动全部开发服务（前台驻留，Ctrl+C 优雅停止）。
dev:
	@./scripts/dev.sh up

# 停止本脚本启动的应用进程；不停止容器、不删除数据。
dev-down:
	@./scripts/dev.sh down

# 查看并跟随日志；可指定服务：make dev-logs SERVICE=api
dev-logs:
	@./scripts/dev.sh logs $(SERVICE)

# 检查基础设施、API、前端与 Worker 状态。
dev-status:
	@./scripts/dev.sh status

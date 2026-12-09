# 开发环境统一入口。
# 具体实现见 scripts/dev.sh；这里只做命令映射，避免 Makefile 里堆积进程管理逻辑。

.PHONY: dev dev-down dev-logs dev-status \
	obs-up obs-down obs-logs obs-status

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

# 启动本地可观测性栈（Tempo / Prometheus / Loki / Collector / Grafana）。
# 与业务进程独立：观测栈不可用不影响 API 与 Worker。
obs-up:
	@./scripts/observability.sh up

# 停止观测栈，保留数据卷。
obs-down:
	@./scripts/observability.sh down

# 查看观测栈日志；可指定服务：make obs-logs SERVICE=tempo
obs-logs:
	@./scripts/observability.sh logs $(SERVICE)

# 查看观测栈容器与端点状态。
obs-status:
	@./scripts/observability.sh status

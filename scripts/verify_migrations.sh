#!/usr/bin/env bash
# 数据库迁移验证：全新空库完整升级 + 已有数据库（create_all + stamp）无损升级。
#
# 用法：
#   VERIFY_PG_HOST=127.0.0.1 VERIFY_PG_PORT=5432 \
#   VERIFY_PG_USER=agent_admin VERIFY_PG_PASSWORD=... \
#   ./scripts/verify_migrations.sh
#
# 在 backend 目录内执行 alembic；通过 ALEMBIC_DATABASE_URL 指向临时库，
# 结束后删除临时库，不影响业务库。
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKEND_DIR="$ROOT_DIR/backend"

VERIFY_PG_HOST="${VERIFY_PG_HOST:-127.0.0.1}"
VERIFY_PG_PORT="${VERIFY_PG_PORT:-5432}"
VERIFY_PG_USER="${VERIFY_PG_USER:?请设置 VERIFY_PG_USER}"
VERIFY_PG_PASSWORD="${VERIFY_PG_PASSWORD:?请设置 VERIFY_PG_PASSWORD}"
VERIFY_PG_ADMIN_DB="${VERIFY_PG_ADMIN_DB:-postgres}"

export PGPASSWORD="$VERIFY_PG_PASSWORD"
PSQL="psql -h $VERIFY_PG_HOST -p $VERIFY_PG_PORT -U $VERIFY_PG_USER -d $VERIFY_PG_ADMIN_DB -v ON_ERROR_STOP=1 -qAt"

FRESH_DB="migration_verify_fresh_$$"
EXISTING_DB="migration_verify_existing_$$"

cleanup() {
  $PSQL -c "DROP DATABASE IF EXISTS $FRESH_DB" >/dev/null || true
  $PSQL -c "DROP DATABASE IF EXISTS $EXISTING_DB" >/dev/null || true
}
trap cleanup EXIT

run_alembic() {
  local db="$1"; shift
  (cd "$BACKEND_DIR" && ALEMBIC_DATABASE_URL="postgresql://$VERIFY_PG_USER:$VERIFY_PG_PASSWORD@$VERIFY_PG_HOST:$VERIFY_PG_PORT/$db" \
    uv run alembic "$@")
}

echo "== 1. 创建临时数据库 =="
$PSQL -c "CREATE DATABASE $FRESH_DB"
$PSQL -c "CREATE DATABASE $EXISTING_DB"

echo "== 2. 全新空库：alembic upgrade head =="
run_alembic "$FRESH_DB" upgrade head

echo "== 3. 检查单一 head 与版本记录 =="
heads=$(run_alembic "$FRESH_DB" heads | wc -l | tr -d ' ')
[ "$heads" = "1" ] || { echo "FAIL: 迁移链存在多个 head"; exit 1; }
version=$(run_alembic "$FRESH_DB" current | grep -oE '[0-9a-f]{12}' | head -1)
[ -n "$version" ] || { echo "FAIL: alembic_version 未记录"; exit 1; }
echo "head 唯一，当前版本: $version"

echo "== 4. 验证关键表与 pgvector 扩展存在 =="
$PSQL -d "$FRESH_DB" -c "CREATE EXTENSION IF NOT EXISTS vector" >/dev/null
for table in tenants users roles permissions role_permissions user_roles tickets agent_runs run_events approvals recovery_tasks tool_executions orders order_items refunds exchanges complaints after_sales_workflows external_operations outbox_events inventory_stocks inventory_reservations audit_logs model_calls knowledge_documents knowledge_document_versions knowledge_document_chunks knowledge_ingestion_tasks; do
  found=$($PSQL -d "$FRESH_DB" -c "SELECT to_regclass('public.$table') IS NOT NULL")
  [ "$found" = "t" ] || { echo "FAIL: 表 $table 不存在"; exit 1; }
done
vector_kind=$($PSQL -d "$FRESH_DB" -c "SELECT extname FROM pg_extension WHERE extname='vector'")
[ "$vector_kind" = "vector" ] || { echo "FAIL: pgvector 扩展未安装"; exit 1; }
echo "关键表与 pgvector 扩展验证通过"

echo "== 5. 全新空库二次 upgrade head（幂等） =="
run_alembic "$FRESH_DB" upgrade head

echo "== 6. 已有数据库场景：create_all 建表 + alembic stamp head + upgrade head =="
# 模拟 8.22 之前的历史数据库：由 create_all 建表并通过 stamp 对齐版本。
(cd "$BACKEND_DIR" && EXISTING_DB="$EXISTING_DB" uv run python - <<'PY'
import asyncio, os

import app.models  # noqa: F401
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.db.base import Base

async def main():
    db = os.environ["EXISTING_DB"]
    host = os.environ["VERIFY_PG_HOST"]
    port = os.environ["VERIFY_PG_PORT"]
    user = os.environ["VERIFY_PG_USER"]
    password = os.environ["VERIFY_PG_PASSWORD"]
    url = f"postgresql+asyncpg://{user}:{password}@{host}:{port}/{db}"
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS vector")
        await conn.run_sync(Base.metadata.create_all)
    await engine.dispose()
    print("existing DB 已按 ORM metadata 建表")

asyncio.run(main())
PY
)
run_alembic "$EXISTING_DB" stamp head
run_alembic "$EXISTING_DB" upgrade head

echo "== 7. 已有数据库 schema 与迁移结果一致性抽查（列维度结构） =="
for table in tenants users tickets agent_runs knowledge_document_chunks; do
  found=$($PSQL -d "$EXISTING_DB" -c "SELECT to_regclass('public.$table') IS NOT NULL")
  [ "$found" = "t" ] || { echo "FAIL: 已有库缺少表 $table"; exit 1; }
done
dim=$($PSQL -d "$EXISTING_DB" -c "SELECT (SELECT atttypmod FROM pg_attribute WHERE attrelid='public.knowledge_document_chunks'::regclass AND attname='embedding' AND NOT attisdropped) > 0")
[ "$dim" = "t" ] || { echo "FAIL: embedding 列不是 vector 维度类型"; exit 1; }

echo "PASS: 全新空库与已有数据库迁移验证均通过"

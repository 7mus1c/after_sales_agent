"""LangGraph Checkpoint 的授权只读查询。

约束：
- thread_id 由服务端用 Run + Attempt 计算（``langgraph_thread_id_for_attempt``），
  不接受客户端传入，因此无法通过猜测 thread_id 读取其他 Run 的 Checkpoint；
- 只执行白名单 SELECT，不暴露 LangGraph 内部表的原始记录；
- 不读取 messages、Prompt、密钥等原始内容：状态摘要只包含白名单标量
  （task_status / intent / ticket_id）与通道名；
- 只读：没有恢复、编辑、删除或分叉执行入口，也不会写入 Checkpoint。
"""

from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_run import AgentRun
from app.schemas.trace import CheckpointDetail, CheckpointPage, CheckpointSummary
from app.services import agent_run_service

# 允许出现在状态摘要中的白名单通道（只取字符串标量）。
SAFE_STATE_KEYS = ("task_status", "intent", "ticket_id")

_CHECKPOINT_FILTER = "thread_id = :thread_id AND checkpoint_ns = ''"

_LIST_SQL = f"""
SELECT checkpoint_id,
       parent_checkpoint_id,
       checkpoint_ns,
       checkpoint->>'ts' AS ts,
       metadata->>'step' AS step,
       metadata->>'source' AS source
FROM checkpoints
WHERE {_CHECKPOINT_FILTER}
ORDER BY checkpoint_id DESC
OFFSET :offset LIMIT :limit
"""

_COUNT_SQL = f"SELECT count(*) AS total FROM checkpoints WHERE {_CHECKPOINT_FILTER}"

_DETAIL_SQL = """
SELECT c.checkpoint_id,
       c.parent_checkpoint_id,
       c.checkpoint_ns,
       c.checkpoint->>'ts' AS ts,
       c.metadata->>'step' AS step,
       c.metadata->>'source' AS source,
       CASE WHEN jsonb_typeof(c.checkpoint->'updated_channels') = 'array'
            THEN ARRAY(
                SELECT jsonb_array_elements_text(c.checkpoint->'updated_channels')
            )
            ELSE ARRAY[]::text[] END AS updated_channels,
       CASE WHEN jsonb_typeof(c.checkpoint->'channel_versions') = 'object'
            THEN ARRAY(
                SELECT jsonb_object_keys(c.checkpoint->'channel_versions')
            )
            ELSE ARRAY[]::text[] END AS channel_names,
       CASE WHEN jsonb_typeof(c.checkpoint->'channel_values'->'messages') = 'array'
            THEN jsonb_array_length(c.checkpoint->'channel_values'->'messages')
            ELSE NULL END AS message_count,
       CASE WHEN jsonb_typeof(c.checkpoint->'channel_values'->'task_status') = 'string'
            THEN c.checkpoint->'channel_values'->>'task_status' END AS task_status,
       CASE WHEN jsonb_typeof(c.checkpoint->'channel_values'->'intent') = 'string'
            THEN c.checkpoint->'channel_values'->>'intent' END AS intent,
       CASE WHEN jsonb_typeof(c.checkpoint->'channel_values'->'ticket_id') = 'string'
            THEN c.checkpoint->'channel_values'->>'ticket_id' END AS ticket_id
FROM checkpoints c
WHERE c.thread_id = :thread_id
  AND c.checkpoint_ns = ''
  AND c.checkpoint_id = :checkpoint_id
"""


def checkpoint_thread_id(run: AgentRun, attempt: int) -> str:
    """服务端计算 Checkpoint 线程；调用方必须先校验 Attempt 属于该 Run。"""

    return agent_run_service.langgraph_thread_id_for_attempt(run, attempt)


def _parse_timestamp(value) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _parse_step(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


async def list_checkpoints(
    db: AsyncSession,
    *,
    thread_id: str,
    page: int,
    page_size: int,
) -> CheckpointPage:
    """分页返回线程的 Checkpoint 元信息，按 checkpoint_id 稳定倒序。"""

    total = await db.scalar(
        text(_COUNT_SQL), {"thread_id": thread_id}
    )
    rows = (
        await db.execute(
            text(_LIST_SQL),
            {
                "thread_id": thread_id,
                "offset": (page - 1) * page_size,
                "limit": page_size,
            },
        )
    ).mappings().all()

    items = [
        CheckpointSummary(
            checkpoint_id=row["checkpoint_id"],
            parent_checkpoint_id=row["parent_checkpoint_id"],
            checkpoint_ns=row["checkpoint_ns"],
            thread_id=thread_id,
            created_at=_parse_timestamp(row["ts"]),
            step=_parse_step(row["step"]),
            source=row["source"],
        )
        for row in rows
    ]
    return CheckpointPage(
        items=items, total=total or 0, page=page, page_size=page_size
    )


async def get_checkpoint(
    db: AsyncSession,
    *,
    thread_id: str,
    checkpoint_id: str,
) -> CheckpointDetail | None:
    """读取单个 Checkpoint 的安全状态摘要；不存在或不属于该线程时返回 None。"""

    # checkpoint_id 只作为字符串参数传入，不拼接 SQL。
    row: dict[str, Any] | None = (
        (
            await db.execute(
                text(_DETAIL_SQL),
                {"thread_id": thread_id, "checkpoint_id": checkpoint_id},
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        return None

    channel_names = list(row["channel_names"] or [])
    state = {
        key: row[key] for key in SAFE_STATE_KEYS if row.get(key) is not None
    }
    return CheckpointDetail(
        checkpoint_id=row["checkpoint_id"],
        parent_checkpoint_id=row["parent_checkpoint_id"],
        checkpoint_ns=row["checkpoint_ns"],
        thread_id=thread_id,
        created_at=_parse_timestamp(row["ts"]),
        step=_parse_step(row["step"]),
        source=row["source"],
        updated_channels=list(row["updated_channels"] or []),
        channel_names=channel_names,
        has_messages="messages" in channel_names,
        message_count=row["message_count"],
        state=state,
    )


__all__ = [
    "checkpoint_thread_id",
    "get_checkpoint",
    "is_valid_checkpoint_id",
    "list_checkpoints",
]


def is_valid_checkpoint_id(value: str) -> bool:
    """Checkpoint ID 由 LangGraph 生成，只接受短字母数字与连字符。"""

    if not value or len(value) > 100:
        return False
    return all(char.isalnum() or char in "-_" for char in value)

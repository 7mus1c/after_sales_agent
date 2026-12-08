"""模型调用记录的写入与读取。

事件流（application.py）在 on_chat_model_start / on_chat_model_end /
on_chat_model_error 时调用本文件：

- 写入使用独立短事务，和 Step/Tool 事件一样先锁 AgentRun 并校验
  execution_token，旧 Worker 在 Run 被接管后无法继续写统计；
- 同一个 LangChain 模型调用重复投递时命中唯一约束，只保留一条记录；
- token 只接受 Provider 的 usage_metadata，缺失时保持 NULL（unavailable）。
"""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.model_call import ModelCall, ModelCallStatus
from app.services import run_event_service

MODEL_NAME_MAX_LENGTH = 100


def safe_model_name(value) -> str | None:
    """只接受短的模型/节点标识，避免把任意字符串写进统计表。"""

    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()[:MODEL_NAME_MAX_LENGTH]


def parse_usage(output) -> tuple[int, int, int] | None:
    """从模型响应中读取真实 usage；缺失或非法时返回 None。

    只认 usage_metadata 的 input/output/total，不用字符数估算。
    """

    usage = getattr(output, "usage_metadata", None)
    if isinstance(usage, dict):
        values = (
            usage.get("input_tokens"),
            usage.get("output_tokens"),
            usage.get("total_tokens"),
        )
    else:
        # 兼容 LLMResult 结构：llm_output.token_usage。
        llm_output = getattr(output, "llm_output", None)
        if not isinstance(llm_output, dict):
            return None
        token_usage = llm_output.get("token_usage")
        if not isinstance(token_usage, dict):
            return None
        values = (
            token_usage.get("prompt_tokens"),
            token_usage.get("completion_tokens"),
            token_usage.get("total_tokens"),
        )

    if any(type(value) is not int or value < 0 for value in values):
        return None
    input_tokens, output_tokens, total_tokens = values
    return input_tokens, output_tokens, total_tokens


def safe_error_type(value) -> str | None:
    """只保存短的异常类型名，不保存异常文本。"""

    if not isinstance(value, str) or not value:
        return None
    return value[:100]


async def record_started(
    db: AsyncSession,
    run_id: UUID,
    attempt: int,
    *,
    tenant_id: UUID,
    call_id: str,
    model_name: str | None,
    node_name: str | None,
    execution_token: int | None = None,
) -> bool:
    """记录一次模型调用的开始，事务由调用方提交。

    返回 False 表示当前执行权已失效（Run 被接管/取消），本次统计被拒绝。
    """

    if (
        await run_event_service.lock_writable_run(
            db, run_id, attempt, execution_token
        )
        is None
    ):
        return False

    await db.execute(
        insert(ModelCall)
        .values(
            tenant_id=tenant_id,
            run_id=run_id,
            attempt=attempt,
            call_id=call_id[:128],
            model_name=safe_model_name(model_name),
            node_name=safe_model_name(node_name),
            status=ModelCallStatus.RUNNING,
            started_at=func.clock_timestamp(),
        )
        .on_conflict_do_nothing(constraint="uq_model_calls_run_attempt_call")
    )
    return True


async def record_finished(
    db: AsyncSession,
    run_id: UUID,
    attempt: int,
    *,
    tenant_id: UUID,
    call_id: str,
    status: ModelCallStatus,
    tokens: tuple[int, int, int] | None,
    error_type: str | None,
    model_name: str | None = None,
    node_name: str | None = None,
    execution_token: int | None = None,
) -> bool:
    """记录一次模型调用的结束；重复事件幂等覆盖同一行。

    没有观察到开始事件时也能落库：started_at 保持 NULL，
    历史查询据此把耗时标记为 incomplete，而不是补一个虚假开始时间。
    """

    if (
        await run_event_service.lock_writable_run(
            db, run_id, attempt, execution_token
        )
        is None
    ):
        return False

    input_tokens, output_tokens, total_tokens = (
        tokens if tokens is not None else (None, None, None)
    )
    safe_type = safe_error_type(error_type)
    await db.execute(
        insert(ModelCall)
        .values(
            tenant_id=tenant_id,
            run_id=run_id,
            attempt=attempt,
            call_id=call_id[:128],
            model_name=safe_model_name(model_name),
            node_name=safe_model_name(node_name),
            status=status,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            started_at=None,
            finished_at=func.clock_timestamp(),
            error_type=safe_type,
        )
        .on_conflict_do_update(
            constraint="uq_model_calls_run_attempt_call",
            set_={
                "status": status,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": total_tokens,
                "finished_at": func.clock_timestamp(),
                "error_type": safe_type,
            },
        )
    )
    return True


async def list_model_calls(
    db: AsyncSession, run_id: UUID, attempt: int
) -> list[ModelCall]:
    """按开始时间稳定排序返回一次 Attempt 的模型调用记录。"""

    calls = await db.scalars(
        select(ModelCall)
        .where(ModelCall.run_id == run_id, ModelCall.attempt == attempt)
        .order_by(
            ModelCall.started_at.asc().nulls_last(),
            ModelCall.id.asc(),
        )
    )
    return list(calls)

"""RAG 评测统一入口：真实检索 + 真实生成 + 真实引用 + 报告落盘。

执行顺序（与文档一致）：

1. 加载并校验 CSV 数据集；
2. 检查租户/用户的知识库读取权限（不足直接报错，不跑半套）；
3. 逐条调用真实 ``search()`` 并记录文档、分数、切片与耗时；
4. 需要时调用生产答案生成链路，取回真实答案与引用；
5. 计算检索/生成/引用/性能四组指标；
6. 生成逐样本明细与汇总，写出 JSON + CSV 报告。

任何一条样本出错都会以 ``retrieval_failed`` / ``generation_failed`` 记入报告，
既不会静默跳过，也不会让整体结论变成「全部成功」。
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import subprocess
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.services import knowledge_retrieval_service

from evaluation.rag.dataset import DatasetError, dataset_hash, load_dataset
from evaluation.rag.generation import (
    ProductionAnswerGenerator,
    build_production_generator,
)
from evaluation.rag.metrics import (
    CaseEvaluation,
    CitationRecord,
    GenerationResult,
    RetrievalResult,
    evaluate_case,
)
from evaluation.rag.report import DEFAULT_OUTPUT_DIR, build_report, print_summary, write_reports
from evaluation.rag.safety import block_business_writes

logger = logging.getLogger(__name__)

# 失败原因只保留一段可读文本，避免把整段堆栈塞进报告。
MAX_FAILURE_REASON = 500


@dataclass(frozen=True)
class Failure:
    """一条样本的失败信息。

    ``category`` 与 ``error_type`` 可以安全写入公开报告；``reason`` 是完整
    异常消息，可能含 UUID、数据库地址、密钥或用户输入，只允许进终端日志与
    显式开启的本地敏感报告。
    """

    category: str
    error_type: str
    reason: str


def _git_commit() -> str | None:
    """取当前提交号；拿不到就返回 None，不影响评测本身。"""

    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=Path(__file__).resolve().parents[3],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        return result.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def _failure(category: str, error: BaseException) -> Failure:
    """整理失败信息：分类 + 异常类型进报告，完整消息只进日志。

    终端调试需要完整堆栈时看日志即可；公开报告只保留
    ``retrieval_failed`` / ``generation_failed`` / ``citation_failed`` 与
    ``RuntimeError`` 这类稳定信息。
    """

    message = str(error).replace("\n", " ").strip()
    logger.warning(
        "%s：%s: %s", category, type(error).__name__, message, exc_info=error
    )
    return Failure(
        category=category,
        error_type=type(error).__name__,
        reason=(f"{category}：{type(error).__name__}: {message}" if message else (
            f"{category}：{type(error).__name__}"
        ))[:MAX_FAILURE_REASON],
    )


def _citation_records(
    citations: list[dict], allowed_chunk_ids: set[UUID]
) -> tuple[CitationRecord, ...]:
    """把生产链路的引用转成评测记录，并用数据库授权结果标记是否有效。"""

    records: list[CitationRecord] = []
    for citation in citations:
        raw_chunk_id = citation.get("chunk_id")
        try:
            chunk_id = UUID(str(raw_chunk_id))
        except (TypeError, ValueError):
            chunk_id = None
        records.append(
            CitationRecord(
                document_title=str(citation.get("document_title") or ""),
                excerpt=str(citation.get("excerpt") or ""),
                chunk_id=str(raw_chunk_id or ""),
                # 越权、已失效或不存在的引用在这里被判为无效。
                valid=chunk_id is not None and chunk_id in allowed_chunk_ids,
            )
        )
    return tuple(records)


async def _allowed_chunk_ids(
    db: AsyncSession, *, tenant_id: UUID, user_id: UUID, citations: list[dict]
) -> set[UUID]:
    """按当前数据库状态复核引用片段是否仍可访问。"""

    chunk_ids: list[UUID] = []
    for citation in citations:
        try:
            chunk_ids.append(UUID(str(citation.get("chunk_id"))))
        except (TypeError, ValueError):
            continue
    if not chunk_ids:
        return set()
    return await knowledge_retrieval_service.authorized_chunk_ids(
        db, tenant_id=tenant_id, user_id=user_id, chunk_ids=chunk_ids
    )


async def evaluate_case_live(
    db: AsyncSession,
    case,
    *,
    tenant_id: UUID,
    user_id: UUID,
    top_k: int,
    score_threshold: float | None,
    provider,
    generator: ProductionAnswerGenerator | None,
) -> CaseEvaluation:
    """跑一条样本的检索与（可选）生成，任何异常都落到失败状态里。"""

    # ---- 检索：真实调用生产检索服务 ----
    retrieval_started = time.perf_counter()
    try:
        chunks = await knowledge_retrieval_service.search(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            query=case.question,
            top_k=top_k,
            score_threshold=score_threshold,
            provider=provider,
        )
    except Exception as error:  # noqa: BLE001 - 单条失败必须记录而不是中断全量
        await db.rollback()
        failure = _failure("retrieval_failed", error)
        return evaluate_case(
            case,
            None,
            None,
            status=failure.category,
            failure_reason=failure.reason,
            failure_error_type=failure.error_type,
        )
    retrieval_latency = (time.perf_counter() - retrieval_started) * 1000
    retrieval = RetrievalResult(
        documents=tuple(chunk.document_title for chunk in chunks),
        scores=tuple(float(chunk.score) for chunk in chunks),
        latency_ms=retrieval_latency,
    )

    if generator is None:
        # 只跑检索时，引用用生产链路的 resolve_citations() 复核结果代替。
        try:
            resolved = await knowledge_retrieval_service.resolve_citations(
                db, tenant_id=tenant_id, user_id=user_id, results=chunks
            )
        except Exception as error:  # noqa: BLE001
            await db.rollback()
            failure = _failure("citation_failed", error)
            return evaluate_case(
                case,
                retrieval,
                None,
                status=failure.category,
                failure_reason=failure.reason,
                failure_error_type=failure.error_type,
            )
        return evaluate_case(
            case,
            retrieval,
            None,
            resolved_citations=_citation_records(
                list(resolved),
                {chunk.chunk_id for chunk in chunks},
            ),
        )
    # ---- 生成：真实生产答案生成链路 ----
    generation_started = time.perf_counter()
    try:
        generated = await generator.generate(
            question=case.question, tenant_id=tenant_id, user_id=user_id
        )
    except Exception as error:  # noqa: BLE001
        await db.rollback()
        failure = _failure("generation_failed", error)
        return evaluate_case(
            case,
            retrieval,
            None,
            status=failure.category,
            failure_reason=failure.reason,
            failure_error_type=failure.error_type,
        )
    generation_latency = (time.perf_counter() - generation_started) * 1000

    citations = list(generated.citations)
    try:
        allowed = await _allowed_chunk_ids(
            db, tenant_id=tenant_id, user_id=user_id, citations=citations
        )
    except Exception as error:  # noqa: BLE001
        await db.rollback()
        failure = _failure("citation_failed", error)
        return evaluate_case(
            case,
            retrieval,
            None,
            status=failure.category,
            failure_reason=failure.reason,
            failure_error_type=failure.error_type,
        )

    generation = GenerationResult(
        answer=generated.answer,
        citations=_citation_records(citations, allowed),
        latency_ms=generation_latency,
    )
    return evaluate_case(case, retrieval, generation)


async def run_evaluation(
    *,
    tenant_id: UUID,
    user_id: UUID,
    dataset_path: str | Path | None = None,
    top_k: int | None = None,
    score_threshold: float | None = None,
    retrieval_only: bool = False,
    output_dir: str | Path = DEFAULT_OUTPUT_DIR,
    answer_generator: ProductionAnswerGenerator | None = None,
    session_factory=AsyncSessionLocal,
    provider=None,
    run_id: UUID | None = None,
    include_sensitive: bool = False,
) -> dict:
    """跑完整评测并落盘报告，返回报告字典。

    生成阶段会临时禁用业务写工具（工单 / 退款 / 换货 / 投诉），
    保证评测不会在业务库里留下真实单据。
    """

    cases = load_dataset(dataset_path)
    evaluation_run_id = run_id or uuid4()
    started_at = datetime.now(UTC)
    effective_top_k = top_k or settings.KNOWLEDGE_TOP_K_DEFAULT
    threshold = (
        settings.KNOWLEDGE_SCORE_THRESHOLD
        if score_threshold is None
        else score_threshold
    )

    generator = None
    if not retrieval_only:
        generator = answer_generator or build_production_generator(
            session_factory=session_factory
        )

    evaluations: list[CaseEvaluation] = []
    blocked_writes: list[str] = []
    async with session_factory() as db:  # type: AsyncSession
        # 权限不足时直接抛 KnowledgePermissionError，评测一条都不跑。
        await knowledge_retrieval_service.ensure_read_permission(
            db, tenant_id=tenant_id, user_id=user_id
        )
        with block_business_writes() as blocked_writes:
            for case in cases:
                evaluations.append(
                    await evaluate_case_live(
                        db,
                        case,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        top_k=effective_top_k,
                        score_threshold=threshold,
                        provider=provider,
                        generator=generator,
                    )
                )

    finished_at = datetime.now(UTC)
    generation_meta = (
        {
            "engine": "production:run_ticket_agent",
            "model": generator.model_name,
            "real_model": generator.is_real_model,
            "skipped": False,
        }
        if generator is not None
        else {
            "engine": None,
            "model": None,
            "real_model": False,
            "skipped": True,
            "reason": "retrieval_only",
        }
    )
    # 写保护是评测可信度的一部分：拦截过几次必须看得见。
    generation_meta["business_writes_blocked"] = len(blocked_writes)
    generation_meta["blocked_write_targets"] = sorted(set(blocked_writes))

    report = build_report(
        evaluations,
        run_id=evaluation_run_id,
        started_at=started_at,
        finished_at=finished_at,
        dataset_path=str(dataset_path or "dataset.csv"),
        dataset_digest=dataset_hash(dataset_path),
        tenant_id=tenant_id,
        user_id=user_id,
        top_k=effective_top_k,
        score_threshold=threshold,
        mode="retrieval_only" if retrieval_only else "full",
        generation_meta=generation_meta,
        git_commit=_git_commit(),
        include_sensitive=include_sensitive,
    )
    json_path, csv_path = write_reports(
        report,
        output_dir=output_dir,
        run_id=evaluation_run_id,
        started_at=started_at,
    )
    report["report_paths"] = {"json": str(json_path), "csv": str(csv_path)}
    return report


def main(argv: list[str] | None = None) -> int:
    """CLI：失败样本存在时返回非 0，避免 CI 把失败当成功。"""

    parser = argparse.ArgumentParser(description="运行 RAG 端到端评测（18 条基准集）")
    parser.add_argument("--tenant-id", required=True, help="知识库所属租户 ID")
    parser.add_argument("--user-id", required=True, help="具备 knowledge:read 的用户 ID")
    parser.add_argument("--top-k", type=int, default=None, help="检索 Top-K")
    parser.add_argument(
        "--score-threshold", type=float, default=None, help="相似度阈值，默认取配置"
    )
    parser.add_argument("--dataset", default=None, help="数据集 CSV 路径")
    parser.add_argument(
        "--retrieval-only", action="store_true", help="只跑检索与引用，不调用生成"
    )
    parser.add_argument(
        "--output-dir", default=str(DEFAULT_OUTPUT_DIR), help="报告输出目录"
    )
    parser.add_argument(
        "--include-sensitive",
        action="store_true",
        help="本地敏感产物：报告里保留答案原文与真实租户/用户 ID（禁止提交 Git）",
    )
    args = parser.parse_args(argv)

    try:
        report = asyncio.run(
            run_evaluation(
                tenant_id=UUID(args.tenant_id),
                user_id=UUID(args.user_id),
                dataset_path=args.dataset,
                top_k=args.top_k,
                score_threshold=args.score_threshold,
                retrieval_only=args.retrieval_only,
                output_dir=args.output_dir,
                include_sensitive=args.include_sensitive,
            )
        )
    except DatasetError as error:
        print(f"数据集校验失败：{error}")
        return 2
    except PermissionError as error:
        print(f"权限不足，评测终止：{error}")
        return 3

    paths = report["report_paths"]
    print_summary(report, Path(paths["json"]), Path(paths["csv"]))
    failed = report["summary"]["counts"]["failed"]
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

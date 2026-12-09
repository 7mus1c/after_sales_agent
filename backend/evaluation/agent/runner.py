"""Agent 业务评估统一入口：数据集 → 执行 → 指标 → 报告 → 可选云端实验。

执行顺序：

1. 加载并校验版本化数据集（唯一 ID、枚举、工具名、参数规则、版本、指纹）；
2. 校验运行环境（真实模式必须显式确认且提供合成租户/用户/订单，审批必须开启）；
3. 逐条执行：``mock`` 走脚本化观测，``real`` 走生产 Run + Worker 执行链路；
4. 用确定性 Evaluator 逐条判定，再汇总指标；
5. **先落盘本地 JSON / CSV**；
6. 需要时再发布 LangSmith Dataset 并执行 Experiment，失败只记录分类，
   本地结果保持不变。

两条硬约束：

- ``mock`` 结果只证明评估框架可用，不能用来证明真实模型质量；
- 真实模式不会产生真实出款：出款写保护在进程内生效，高风险工具只停在
  待审批状态（Approval=PENDING），报告里 ``paid_refunds`` 必须为 0。
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4


from app.core.config import settings
from app.db.session import AsyncSessionLocal

from evaluation.agent.dataset import AgentDataset, DatasetError, load_dataset
from evaluation.agent.executor import AgentEvaluationExecutor, MockScript
from evaluation.agent.experiments import (
    ExperimentConfig,
    compare_reports,
    format_comparison,
    run_model_experiment,
    run_prompt_experiment,
    run_retrieval_experiment,
)
from evaluation.agent.langsmith_adapter import (
    LangSmithEvalError,
    LangSmithEvalOptions,
    LangSmithEvaluationAdapter,
    build_client,
)
from evaluation.agent.metrics import CaseEvaluation, CaseObservation, evaluate_case
from evaluation.agent.prompts import (
    BASELINE_PROMPT,
    CANDIDATE_PROMPTS,
    PromptVariant,
    resolve_prompt,
)
from evaluation.agent.report import (
    DEFAULT_OUTPUT_DIR,
    build_report,
    print_summary,
    write_reports,
)
from evaluation.agent.safety import (
    EvaluationEnvironment,
    EvaluationEnvironmentError,
    require_synthetic_environment,
    verify_evaluation_environment,
)

logger = logging.getLogger(__name__)

# mock 模式使用的固定合成订单 ID：只用于脚本化观测，不对应任何真实数据。
MOCK_ORDER_ID = UUID("00000000-0000-4000-8000-000000000042")


def _git_commit() -> str | None:
    """取当前提交号；拿不到就返回 None，不影响评估本身。"""

    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        return result.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def _identity_ref(value: UUID | None) -> str | None:
    import hashlib

    if value is None:
        return None
    digest = hashlib.sha256(str(value).encode("utf-8")).hexdigest()
    return f"sha256:{digest[:12]}"


def _environment_meta(
    environment: EvaluationEnvironment, *, include_sensitive: bool
) -> dict:
    """报告里的环境元信息必须来自真实校验结果，不能无条件写 synthetic=True。"""

    payload: dict = {
        # None = mock（不写业务数据）；True = 数据库层面校验通过。
        "synthetic": environment.synthetic,
        "isolation": environment.isolation,
        "database": environment.database,
        "checks": {name: passed for name, passed in environment.checks},
    }
    if include_sensitive:
        payload.update(
            {
                "tenant_id": (
                    str(environment.tenant_id) if environment.tenant_id else None
                ),
                "user_id": str(environment.user_id) if environment.user_id else None,
                "order_id": str(environment.order_id) if environment.order_id else None,
            }
        )
    else:
        payload.update(
            {
                "tenant_ref": _identity_ref(environment.tenant_id),
                "user_ref": _identity_ref(environment.user_id),
                "order_ref": _identity_ref(environment.order_id),
            }
        )
    return payload


async def run_evaluation(
    *,
    mode: str = "mock",
    dataset_path: str | Path | None = None,
    tenant_id: UUID | None = None,
    user_id: UUID | None = None,
    order_id: UUID | None = None,
    model_factory=None,
    model_name: str | None = None,
    prompt_variant: PromptVariant | None = None,
    top_k: int | None = None,
    score_threshold: float | None = None,
    output_dir: str | Path = DEFAULT_OUTPUT_DIR,
    session_factory=AsyncSessionLocal,
    checkpointer=None,
    timeout_seconds: int | None = None,
    experiment_name: str = "agent-baseline",
    include_sensitive: bool = False,
    real_model: bool = False,
    allow_real_model: bool = False,
    limit: int | None = None,
    run_id: UUID | None = None,
    mock_script: MockScript | None = None,
    langsmith_options: LangSmithEvalOptions | None = None,
    langsmith_adapter: LangSmithEvaluationAdapter | None = None,
) -> dict:
    """跑一次完整评估并落盘报告，返回报告字典。"""

    if mode not in {"mock", "real"}:
        raise ValueError(f"未知评估模式：{mode}")
    if real_model and mode != "real":
        raise EvaluationEnvironmentError("real_model=True 只能用于 real 模式")
    if mode == "real" and not allow_real_model:
        # 默认 pytest 与业务请求都不会走到这里；真实模式必须显式确认。
        raise EvaluationEnvironmentError(
            "真实链路评估必须显式传入 --allow-real-model"
        )

    dataset = load_dataset(dataset_path)
    cases = dataset.cases[:limit] if limit else dataset.cases
    prompt = prompt_variant or BASELINE_PROMPT
    effective_order_id = order_id or (MOCK_ORDER_ID if mode == "mock" else None)
    if mode == "real":
        # 环境准入必须在创建 Run、执行 Agent 或写入业务数据之前完成：
        # 只传 UUID 不代表合成数据，必须到数据库确认租户/用户/订单与库名。
        async with session_factory() as db:
            environment = await verify_evaluation_environment(
                db,
                tenant_id=tenant_id,
                user_id=user_id,
                order_id=effective_order_id,
                mode=mode,
                real_model=real_model,
            )
    else:
        environment = EvaluationEnvironment(
            mode=mode,
            tenant_id=tenant_id,
            user_id=user_id,
            order_id=effective_order_id,
            real_model=real_model,
        )
        require_synthetic_environment(environment)

    effective_top_k = top_k or settings.KNOWLEDGE_TOP_K_DEFAULT
    threshold = (
        settings.KNOWLEDGE_SCORE_THRESHOLD
        if score_threshold is None
        else score_threshold
    )
    evaluation_run_id = run_id or uuid4()
    started_at = datetime.now(UTC)

    # 真实链路必须带 Checkpointer，否则审批 interrupt 无处持久化。
    # CLI 未注入时由 Runner 自行创建并负责关闭；测试可注入共享实例。
    owned_checkpointer = None
    if mode == "real" and checkpointer is None:
        from app.agents.checkpointer import create_checkpointer

        owned_checkpointer = await create_checkpointer()
        checkpointer = owned_checkpointer.saver

    executor = AgentEvaluationExecutor(
        mode=mode,
        prompt_variant=prompt,
        order_id=effective_order_id,
        tenant_id=tenant_id,
        user_id=user_id,
        model_factory=model_factory,
        checkpointer=checkpointer,
        session_factory=session_factory,
        timeout_seconds=timeout_seconds or settings.AGENT_RUN_TIMEOUT_SECONDS,
        mock_script=mock_script,
        environment=environment,
    )

    evaluations: list[CaseEvaluation] = []
    try:
        for case in cases:
            observation = await _observe(executor, case)
            evaluations.append(
                evaluate_case(case, observation, order_id=effective_order_id)
            )
    finally:
        if owned_checkpointer is not None:
            await owned_checkpointer.aclose()

    finished_at = datetime.now(UTC)
    meta_dataset = {
        "path": dataset.path,
        "version": dataset.version,
        "hash": dataset.digest,
        "cases": len(dataset.cases),
        "evaluated_cases": len(cases),
    }
    execution_meta = {
        "mode": mode,
        "real_model": real_model,
        # 真实链路 = 生产 Graph + Worker 执行 + 真实数据库读写。
        "production_chain": mode == "real",
        "engine": (
            "production:agent_run+worker_execute_run"
            if mode == "real"
            else "scripted_trace"
        ),
        "limit": limit,
        "timeout_seconds": executor.timeout_seconds,
    }
    report = build_report(
        evaluations,
        run_id=evaluation_run_id,
        started_at=started_at,
        finished_at=finished_at,
        dataset=meta_dataset,
        execution=execution_meta,
        environment=_environment_meta(environment, include_sensitive=include_sensitive),
        experiment_name=experiment_name,
        git_commit=_git_commit(),
        include_sensitive=include_sensitive,
        langsmith_meta={
            "enabled": False,
            "status": "disabled",
            "reason": "未显式开启 LangSmith 云端评估",
        },
    )
    # 报告元信息里的模型、Prompt、检索配置必须反映实际使用的参数。
    report["meta"]["model"] = {
        "name": model_name or ("scripted" if mode == "mock" else settings.DEEPSEEK_MODEL),
        "real_model": real_model,
    }
    report["meta"]["prompt"] = prompt.snapshot()
    report["meta"]["retrieval"] = {
        "top_k": effective_top_k,
        "score_threshold": threshold,
        "embedding_model": settings.ARK_EMBEDDING_MODEL,
        "search_tool": "search_after_sales_knowledge",
    }
    # 单对象配置快照：实验结束后仍能一眼看出实际用了什么。
    report["meta"]["config_snapshot"] = ExperimentConfig(
        experiment_name=experiment_name,
        prompt_version=prompt.version,
        model_name=report["meta"]["model"]["name"],
        top_k=effective_top_k,
        score_threshold=threshold,
        mode=mode,
    ).snapshot()

    # 先落盘，再尝试云端：云端失败绝不能丢失本地结果。
    json_path, csv_path = write_reports(
        report, output_dir=output_dir, run_id=evaluation_run_id, started_at=started_at
    )
    report["report_paths"] = {"json": str(json_path), "csv": str(csv_path)}

    if langsmith_options is not None and langsmith_options.enabled:
        langsmith_meta = await _publish(
            dataset, report, langsmith_options, langsmith_adapter
        )
        report["meta"]["langsmith"] = langsmith_meta
        # 有实验链接时在元信息顶层也记一份，便于报告消费者直接读取。
        experiment = (langsmith_meta or {}).get("experiment") or {}
        report["meta"]["langsmith_experiment_url"] = experiment.get("experiment_url")
        write_reports(
            report,
            output_dir=output_dir,
            run_id=evaluation_run_id,
            started_at=started_at,
        )

    return report


async def _observe(
    executor: AgentEvaluationExecutor, case
) -> CaseObservation:
    """执行单条样本；任何异常都转成失败观测，不让整次评估中断。"""

    try:
        return await executor.run_case(case)
    except Exception as exc:  # noqa: BLE001 - 单条失败必须记录而不是中断全量
        logger.exception("评估样本 %s 执行异常", case.case_id)
        return CaseObservation(
            case=case,
            status="execution_failed",
            failure_category="executor_error",
            failure_error_type=type(exc).__name__,
        )


async def _publish(
    dataset: AgentDataset,
    report: dict,
    options: LangSmithEvalOptions,
    adapter: LangSmithEvaluationAdapter | None,
) -> dict:
    """发布并执行云端实验；失败只返回分类，不影响已落盘的本地报告。"""

    try:
        active_adapter = adapter or LangSmithEvaluationAdapter(build_client())
    except LangSmithEvalError as exc:
        return {
            "enabled": True,
            "status": "failed",
            "error_category": exc.category,
            "retryable": exc.retryable,
            "message": str(exc),
            "local_report_preserved": True,
        }
    return await active_adapter.publish_and_run(
        dataset=dataset, local_report=report, options=options
    )


def _chat_model_factory(model_name: str):
    """真实模式模型工厂：按指定模型名构建 ChatDeepSeek。"""

    from langchain_deepseek import ChatDeepSeek

    def factory(_case):  # noqa: ANN001 - 工厂签名由执行器约定
        return ChatDeepSeek(
            model=model_name,
            api_key=settings.DEEPSEEK_API_KEY,
            temperature=0,
            max_retries=2,
        )

    return factory


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="售后 Agent 业务评估（默认 mock；真实模式需显式确认）"
    )
    parser.add_argument("--mode", choices=["mock", "real"], default="mock")
    parser.add_argument("--dataset", default=None, help="数据集 JSON 路径")
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 条样本")
    parser.add_argument("--tenant-id", type=UUID, default=None)
    parser.add_argument("--user-id", type=UUID, default=None)
    parser.add_argument("--order-id", type=UUID, default=None)
    parser.add_argument(
        "--allow-real-model", action="store_true", help="真实链路评估的显式确认"
    )
    parser.add_argument("--model", default=None, help="真实模式使用的模型名")
    parser.add_argument(
        "--prompt",
        default=BASELINE_PROMPT.name,
        help="Prompt 版本名称（默认生产 Prompt）",
    )
    parser.add_argument("--top-k", type=int, default=None)
    parser.add_argument("--score-threshold", type=float, default=None)
    parser.add_argument("--output-dir", default=str(DEFAULT_OUTPUT_DIR))
    parser.add_argument("--experiment-name", default="agent-baseline")
    parser.add_argument("--include-sensitive", action="store_true")
    parser.add_argument(
        "--compare", default=None, help="与指定的历史 JSON 报告做对比"
    )
    parser.add_argument(
        "--experiment",
        choices=["none", "prompt", "model", "retrieval"],
        default="none",
        help="对比实验类型",
    )
    parser.add_argument("--candidate-prompt", default="citation-strict")
    parser.add_argument("--candidate-model", default="deepseek-chat")
    parser.add_argument("--candidate-top-k", type=int, default=10)
    parser.add_argument("--candidate-score-threshold", type=float, default=None)
    parser.add_argument("--enable-langsmith", action="store_true")
    parser.add_argument("--langsmith-project", default=settings.LANGSMITH_PROJECT)
    parser.add_argument(
        "--langsmith-experiment-prefix", default="agent-eval"
    )
    args = parser.parse_args(argv)
    return args


async def _run_from_args(args: argparse.Namespace) -> dict:
    """按 CLI 参数执行；实验模式下返回对比结果。"""

    if args.experiment == "retrieval":
        if args.tenant_id is None or args.user_id is None:
            raise EvaluationEnvironmentError(
                "检索策略实验需要 --tenant-id 与 --user-id（合成租户）"
            )
        return await run_retrieval_experiment(
            tenant_id=args.tenant_id,
            user_id=args.user_id,
            baseline_top_k=args.top_k or settings.KNOWLEDGE_TOP_K_DEFAULT,
            candidate_top_k=args.candidate_top_k,
            baseline_threshold=args.score_threshold,
            candidate_threshold=args.candidate_score_threshold,
            dataset_path=args.dataset,
            output_dir=args.output_dir,
        )

    prompt = resolve_prompt(args.prompt)
    if args.experiment in {"prompt", "model"} and args.order_id is not None:
        # 对比实验的两侧必须各自持有独立合成订单，复用同一订单会互相预占额度。
        raise EvaluationEnvironmentError(
            "Prompt/模型对比实验不允许传入 --order-id：两侧订单由实验自动创建"
        )
    shared: dict = {
        "mode": args.mode,
        "dataset_path": args.dataset,
        "tenant_id": args.tenant_id,
        "user_id": args.user_id,
        "order_id": args.order_id,
        "top_k": args.top_k,
        "score_threshold": args.score_threshold,
        "output_dir": args.output_dir,
        "include_sensitive": args.include_sensitive,
        "limit": args.limit or None,
        "allow_real_model": args.allow_real_model,
    }
    if args.mode == "real":
        model_name = args.model or settings.DEEPSEEK_MODEL
        shared["model_factory"] = _chat_model_factory(model_name)
        shared["model_name"] = model_name
        shared["real_model"] = True

    if args.experiment == "prompt":
        candidate = CANDIDATE_PROMPTS.get(args.candidate_prompt)
        if candidate is None:
            raise KeyError(f"未知的候选 Prompt：{args.candidate_prompt}")
        return await run_prompt_experiment(
            baseline_prompt=prompt,
            candidate_prompt=candidate,
            **shared,
        )
    if args.experiment == "model":
        if args.mode != "real":
            raise EvaluationEnvironmentError("模型对比实验必须使用 --mode real")
        return await run_model_experiment(
            baseline_model_factory=_chat_model_factory(
                args.model or settings.DEEPSEEK_MODEL
            ),
            baseline_model_name=args.model or settings.DEEPSEEK_MODEL,
            candidate_model_factory=_chat_model_factory(args.candidate_model),
            candidate_model_name=args.candidate_model,
            real_model=True,
            allow_real_model=args.allow_real_model,
            mode=args.mode,
            dataset_path=args.dataset,
            tenant_id=args.tenant_id,
            user_id=args.user_id,
            order_id=args.order_id,
            top_k=args.top_k,
            score_threshold=args.score_threshold,
            output_dir=args.output_dir,
            include_sensitive=args.include_sensitive,
            limit=args.limit or None,
        )

    options = LangSmithEvalOptions(
        enabled=args.enable_langsmith,
        project=args.langsmith_project,
        experiment_prefix=args.langsmith_experiment_prefix,
    )
    return await run_evaluation(
        **shared,
        prompt_variant=prompt,
        experiment_name=args.experiment_name,
        langsmith_options=options if options.enabled else None,
    )


def main(argv: list[str] | None = None) -> int:
    """CLI：存在未通过样本时返回非 0，避免 CI 把失败当成功。"""

    args = _parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    try:
        result = asyncio.run(_run_from_args(args))
    except DatasetError as error:
        print(f"数据集校验失败：{error}")
        return 2
    except EvaluationEnvironmentError as error:
        print(f"评估环境不满足要求：{error}")
        return 3
    except (KeyError, ValueError) as error:
        print(f"参数错误：{error}")
        return 4

    if "metrics" in result:  # 对比实验
        print(result.get("experiment", "experiment"))
        print(format_comparison(result))
        if "baseline_report" in result:
            print(f"baseline report: {result['baseline_report']}")
            print(f"candidate report: {result['candidate_report']}")
        # 对比实验只要有一侧指标不可用或数据集不一致，就返回非 0。
        return 0 if result.get("comparable") else 1

    paths = result["report_paths"]
    print_summary(result, Path(paths["json"]), Path(paths["csv"]))
    if args.compare:
        baseline_path = Path(args.compare)
        if not baseline_path.is_file():
            print(f"对比基线不存在：{baseline_path}")
            return 4
        import json

        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
        print(format_comparison(compare_reports(baseline, result)))

    failed = result["summary"]["counts"]["failed"]
    unfinished = sum(
        1 for item in result["cases"] if item["result"] != "pass"
    )
    return 1 if failed or unfinished else 0


if __name__ == "__main__":
    sys.exit(main())

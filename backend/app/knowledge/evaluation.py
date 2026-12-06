"""RAG 检索评估：数据集、指标与可重复运行入口。

首期基线只评估「文档级召回」，避免为了指标好看而虚构切片级标注：

- Recall@K：期望文档是否出现在前 K 条结果；
- MRR：第一条相关结果的倒数排名均值；
- Citation Accuracy：返回引用中是否包含期望文档；
- No-evidence Accuracy：没有答案的问题是否返回空结果；
- Latency p50 / p95：检索耗时（含 Embedding 调用）。

指标计算与 Provider 无关，可以用 Fake Provider 做单元测试；
真实基线通过 `python -m app.knowledge.evaluation --tenant-id ... --user-id ...`
连接真实数据库与真实 Ark Endpoint 运行。
"""

import argparse
import asyncio
import statistics
import time
from dataclasses import dataclass, field

from app.db.session import AsyncSessionLocal
from app.services import knowledge_retrieval_service


@dataclass
class EvaluationCase:
    """一条评估样本。expected_titles 为空表示期望「无证据」。"""

    query: str
    expected_titles: list[str] = field(default_factory=list)


# 首期评估集：问题覆盖退款、换货、运费、时效与无答案场景。
# expected_titles 与知识库中文档标题对应，部署后可按企业文档调整。
EVALUATION_CASES: list[EvaluationCase] = [
    EvaluationCase("签收后几天内可以无理由退货？", ["退款政策"]),
    EvaluationCase("退款多久能到账？", ["退款政策"]),
    EvaluationCase("定制商品可以无理由退货吗？", ["退款政策"]),
    EvaluationCase("质量问题多久内可以换货？", ["换货政策"]),
    EvaluationCase("换货需要寄回赠品吗？", ["换货政策"]),
    EvaluationCase("发票如何开具？", []),
]


@dataclass
class CaseResult:
    """单个样本的检索结果（只保留评估需要的字段）。"""

    query: str
    expected_titles: list[str]
    retrieved_titles: list[str]
    cited_titles: list[str]
    latency_ms: float
    retrieved_scores: list[float] = field(default_factory=list)

    @property
    def is_no_evidence_case(self) -> bool:
        return not self.expected_titles

    def first_relevant_rank(self) -> int | None:
        """期望文档第一次出现的排名（从 1 开始）。"""

        expected = set(self.expected_titles)
        for index, title in enumerate(self.retrieved_titles, start=1):
            if title in expected:
                return index
        return None


def compute_metrics(results: list[CaseResult], k: int = 5) -> dict:
    """计算文档级检索指标；无样本时返回 0，避免除零。"""

    if not results:
        return {
            "cases": 0,
            f"recall@{k}": 0.0,
            "mrr": 0.0,
            "citation_accuracy": 0.0,
            "no_evidence_accuracy": 0.0,
            "latency_p50_ms": 0.0,
            "latency_p95_ms": 0.0,
        }

    answerable = [item for item in results if not item.is_no_evidence_case]
    no_evidence = [item for item in results if item.is_no_evidence_case]

    hits = 0
    reciprocal_ranks: list[float] = []
    citation_hits = 0
    for item in answerable:
        rank = item.first_relevant_rank()
        if rank is not None and rank <= k:
            hits += 1
        reciprocal_ranks.append(1.0 / rank if rank else 0.0)
        expected = set(item.expected_titles)
        if expected & set(item.cited_titles):
            citation_hits += 1

    latencies = sorted(item.latency_ms for item in results)
    p95_index = max(0, min(len(latencies) - 1, int(round(0.95 * (len(latencies) - 1)))))
    return {
        "cases": len(results),
        f"recall@{k}": hits / len(answerable) if answerable else 0.0,
        "mrr": statistics.fmean(reciprocal_ranks) if reciprocal_ranks else 0.0,
        "citation_accuracy": (
            citation_hits / len(answerable) if answerable else 0.0
        ),
        "no_evidence_accuracy": (
            sum(1 for item in no_evidence if not item.retrieved_titles)
            / len(no_evidence)
            if no_evidence
            else 0.0
        ),
        "latency_p50_ms": statistics.median(latencies),
        "latency_p95_ms": latencies[p95_index],
    }


async def run_evaluation(
    *,
    tenant_id,
    user_id,
    cases: list[EvaluationCase] | None = None,
    top_k: int = 5,
    provider=None,
    session_factory=AsyncSessionLocal,
) -> dict:
    """在当前数据库上逐条运行评估集，返回指标与逐样本明细。"""

    cases = cases or EVALUATION_CASES
    results: list[CaseResult] = []
    async with session_factory() as db:
        for case in cases:
            started = time.perf_counter()
            retrieved = await knowledge_retrieval_service.search(
                db,
                tenant_id=tenant_id,
                user_id=user_id,
                query=case.query,
                top_k=top_k,
                provider=provider,
            )
            citations = await knowledge_retrieval_service.resolve_citations(
                db,
                tenant_id=tenant_id,
                user_id=user_id,
                results=retrieved,
            )
            latency_ms = (time.perf_counter() - started) * 1000
            results.append(
                CaseResult(
                    query=case.query,
                    expected_titles=case.expected_titles,
                    retrieved_titles=[
                        item.document_title for item in retrieved[:top_k]
                    ],
                    cited_titles=[
                        citation["document_title"] for citation in citations
                    ],
                    latency_ms=latency_ms,
                    retrieved_scores=[
                        round(item.score, 4) for item in retrieved[:top_k]
                    ],
                )
            )

    return {
        "metrics": compute_metrics(results, k=top_k),
        "details": [
            {
                "query": item.query,
                "expected_titles": item.expected_titles,
                "retrieved_titles": item.retrieved_titles,
                "cited_titles": item.cited_titles,
                "retrieved_scores": item.retrieved_scores,
                "latency_ms": round(item.latency_ms, 2),
            }
            for item in results
        ],
    }


def main() -> None:
    """CLI：使用显式租户/用户身份对真实数据库运行评估。"""

    parser = argparse.ArgumentParser(description="运行 RAG 检索基线评估")
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--user-id", required=True)
    parser.add_argument("--top-k", type=int, default=5)
    args = parser.parse_args()

    import uuid as _uuid

    report = asyncio.run(
        run_evaluation(
            tenant_id=_uuid.UUID(args.tenant_id),
            user_id=_uuid.UUID(args.user_id),
            top_k=args.top_k,
        )
    )
    import json

    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

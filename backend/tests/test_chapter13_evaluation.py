"""第十三章：RAG 评估指标与评估入口测试。"""

import uuid

from app.core.config import settings
from app.knowledge.embedding import FakeEmbeddingProvider
from app.knowledge.evaluation import CaseResult, EvaluationCase, compute_metrics, run_evaluation
from app.models.knowledge import (
    Document,
    DocumentChunk,
    DocumentStatus,
    DocumentVersion,
    DocumentVersionStatus,
)
from tests.fixtures.database import TestSessionLocal

TEXT = "退款政策：签收后 7 天内支持无理由退货，退款 3 个工作日内原路退回。"


def test_compute_metrics_for_hits_misses_and_no_evidence():
    """Recall/MRR/引用准确率/无答案准确率按定义计算。"""

    results = [
        CaseResult("q1", ["退款政策"], ["退款政策", "换货政策"], ["退款政策"], 100),
        CaseResult("q2", ["退款政策"], ["换货政策", "退款政策"], ["换货政策"], 200),
        CaseResult("q3", ["换货政策"], ["退款政策"], [], 300),
        CaseResult("q4", [], [], [], 400),
    ]
    metrics = compute_metrics(results, k=5)

    assert metrics["cases"] == 4
    assert metrics["recall@5"] == 2 / 3
    # 排名分别为 1、2、未命中 → (1 + 0.5 + 0) / 3
    assert abs(metrics["mrr"] - 0.5) < 1e-9
    assert metrics["citation_accuracy"] == 1 / 3
    assert metrics["no_evidence_accuracy"] == 1.0
    assert metrics["latency_p50_ms"] == 250
    assert metrics["latency_p95_ms"] == 400


def test_compute_metrics_empty():
    """空评估集不能除零。"""

    metrics = compute_metrics([], k=5)
    assert metrics["cases"] == 0
    assert metrics["recall@5"] == 0.0


async def test_run_evaluation_against_database_with_fake_provider(
    test_tenant, test_agent
):
    """评估入口在真实数据库上可重复运行（Fake Provider）。"""

    provider = FakeEmbeddingProvider(dimension=settings.ARK_EMBEDDING_DIMENSION)
    vector = await provider.embed_query(TEXT)
    storage_key = f"{test_tenant['id']}/{uuid.uuid4().hex}.txt"
    async with TestSessionLocal() as db:
        document = Document(
            tenant_id=test_tenant["id"],
            title="退款政策",
            filename="refund.txt",
            mime_type="text/plain",
            file_size=len(TEXT),
            storage_key=storage_key,
            category="policy",
            status=DocumentStatus.ACTIVE,
            created_by=test_agent["id"],
        )
        db.add(document)
        await db.flush()
        version = DocumentVersion(
            tenant_id=test_tenant["id"],
            document_id=document.id,
            version_number=1,
            file_hash="c" * 64,
            storage_key=storage_key,
            status=DocumentVersionStatus.COMPLETED,
            chunk_count=1,
            embedding_model=settings.ARK_EMBEDDING_MODEL,
            embedding_dimension=settings.ARK_EMBEDDING_DIMENSION,
        )
        db.add(version)
        await db.flush()
        db.add(
            DocumentChunk(
                tenant_id=test_tenant["id"],
                document_id=document.id,
                version_id=version.id,
                chunk_index=0,
                content=TEXT,
                content_hash="d" * 64,
                chunk_metadata={},
                start_offset=0,
                end_offset=len(TEXT),
                embedding=vector,
                embedding_model=settings.ARK_EMBEDDING_MODEL,
                embedding_dimension=settings.ARK_EMBEDDING_DIMENSION,
            )
        )
        document.active_version_id = version.id
        await db.commit()

    report = await run_evaluation(
        tenant_id=test_tenant["id"],
        user_id=test_agent["id"],
        cases=[EvaluationCase(TEXT, ["退款政策"]), EvaluationCase("不存在的问题", [])],
        provider=provider,
        session_factory=TestSessionLocal,
    )

    assert report["metrics"]["cases"] == 2
    assert report["metrics"]["recall@5"] == 1.0
    assert report["metrics"]["mrr"] == 1.0
    assert report["metrics"]["citation_accuracy"] == 1.0
    assert len(report["details"]) == 2

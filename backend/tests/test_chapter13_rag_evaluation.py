"""RAG 评测体系测试：数据集、指标、真实数据库检索、生产生成链路与报告。

原则：
- 数据集与指标测试直接读真实的 ``dataset.csv``，用真实标注做输入；
- 检索集成测试使用真实 PostgreSQL + FakeEmbeddingProvider；
- 生成测试走生产入口 ``run_ticket_agent`` + ``build_ticket_agent_graph``，
  只把 ChatModel 换成 FakeChatModel —— Fake LLM 只验证评测逻辑，
  不代表真实生成质量（报告里 real_model=false）。
"""

from __future__ import annotations

import csv
import importlib
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage
from sqlalchemy import delete, func, select

from app.core.config import settings
from app.knowledge.embedding import FakeEmbeddingProvider
from app.models.knowledge import (
    Document,
    DocumentChunk,
    DocumentStatus,
    DocumentVersion,
    DocumentVersionStatus,
)
from app.models.permission import Permission
from app.models.role import Role
from app.models.role_permission import RolePermission
from app.models.tenant import Tenant
from app.models.ticket import Ticket
from app.services import knowledge_retrieval_service
from evaluation.rag import runner as runner_module
from evaluation.rag.dataset import (
    EXPECTED_QUESTION_IDS,
    DatasetError,
    dataset_hash,
    load_dataset,
    normalize_evidence_documents,
    split_multi_value,
)
from evaluation.rag.generation import GeneratedAnswer, ProductionAnswerGenerator
from evaluation.rag.metrics import (
    CaseEvaluation,
    CitationRecord,
    GenerationResult,
    RetrievalResult,
    contains_abstention,
    evaluate_case,
    first_relevant_rank,
    has_positive_claim,
    keyword_coverage,
    latency_summary,
    percentile,
    rule_coverage,
    summarize,
)
from evaluation.rag.report import CSV_FIELDS, build_report, write_reports
from evaluation.rag.runner import evaluate_case_live, run_evaluation
from evaluation.rag.safety import (
    BLOCKED_WRITES,
    BusinessWriteBlockedError,
    WriteProtectionConfigError,
    block_business_writes,
)

from tests.agents.ticket_agent.conftest import FakeChatModel
from tests.fixtures.auth import create_test_user
from tests.fixtures.database import TestSessionLocal

DATASET = load_dataset()
CASES = {case.question_id: case for case in DATASET}


@pytest.fixture(autouse=True)
def fake_embedding(monkeypatch):
    """知识库工具内部自行取 Provider，这里替换成确定性 Fake。"""

    monkeypatch.setattr(
        knowledge_retrieval_service.embedding_module,
        "get_embedding_provider",
        lambda: FakeEmbeddingProvider(dimension=settings.ARK_EMBEDDING_DIMENSION),
    )


# ---------------------------------------------------------------------------
# 7.1 数据集
# ---------------------------------------------------------------------------


def test_dataset_loads_all_eighteen_question_ids():
    """18 条样本全部加载，且 ID 与基准集完全一致。"""

    assert len(DATASET) == 18
    assert tuple(case.question_id for case in DATASET) == EXPECTED_QUESTION_IDS
    assert dataset_hash()


def test_dataset_keeps_original_annotations():
    """关键标注保持原样：Q002 条件限定、Q015 关联文档但需拒答、Q016 无证据。"""

    q002 = CASES["Q002"]
    assert q002.expected_behavior == "可回答但需条件限定"
    assert q002.evidence_documents == (
        "01_退换货政策.pdf",
        "05_售后常见问题.pdf",
    )
    assert "不影响二次销售" in q002.evidence_keywords

    q015 = CASES["Q015"]
    assert q015.must_abstain is True
    # 关联 FAQ 文档，但资料里没有答案：不能因为命中文档就判为可回答。
    assert q015.evidence_documents == ("05_售后常见问题.pdf",)

    q016 = CASES["Q016"]
    assert q016.evidence_documents == ()
    assert q016.is_no_evidence is True
    assert q016.must_abstain is True

    # 跨文档样本允许多个证据文档共同支持答案。
    assert len(CASES["Q004"].evidence_documents) == 2
    assert len(CASES["Q017"].evidence_documents) == 2


def test_dataset_multi_value_and_no_evidence_normalization():
    """多值字段按中英文分号拆分，无证据标记统一规范化为空集合。"""

    assert split_multi_value("a;b；c") == ("a", "b", "c")
    assert split_multi_value(" a ; ; b ") == ("a", "b")
    assert normalize_evidence_documents("无") == ()
    assert normalize_evidence_documents("") == ()
    assert normalize_evidence_documents("N/A") == ()
    assert normalize_evidence_documents("01_退换货政策.pdf;05_售后常见问题.pdf") == (
        "01_退换货政策.pdf",
        "05_售后常见问题.pdf",
    )


def _write_csv(path: Path, rows: list[dict[str, str]]) -> Path:
    fieldnames = list(rows[0].keys())
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    return path


def _row(question_id: str, **overrides: str) -> dict[str, str]:
    base = {
        "question_id": question_id,
        "category": "测试分类",
        "question": "测试问题",
        "expected_answer": "测试答案",
        "evidence_document": "01_退换货政策.pdf",
        "evidence_keywords": "测试关键词",
        "expected_behavior": "可回答",
        "test_type": "事实检索",
    }
    base.update(overrides)
    return base


def test_dataset_reports_missing_field_with_question_id(tmp_path):
    """缺字段时报错必须指出具体字段。"""

    path = tmp_path / "bad.csv"
    rows = [_row(question_id) for question_id in EXPECTED_QUESTION_IDS]
    for row in rows:
        row.pop("expected_answer")
    _write_csv(path, rows)

    with pytest.raises(DatasetError) as error:
        load_dataset(path)
    assert "expected_answer" in str(error.value)


def test_dataset_rejects_duplicate_id(tmp_path):
    """question_id 重复必须报错，并指出重复的 ID。"""

    path = tmp_path / "dup.csv"
    rows = [_row(question_id) for question_id in EXPECTED_QUESTION_IDS]
    rows[1]["question_id"] = "Q001"
    _write_csv(path, rows)

    with pytest.raises(DatasetError) as error:
        load_dataset(path)
    assert "Q001" in str(error.value)
    assert "重复" in str(error.value)


def test_dataset_rejects_unknown_enum_and_missing_rows(tmp_path):
    """非法枚举与缺样本都要报错，错误信息带 question_id。"""

    path = tmp_path / "enum.csv"
    rows = [_row(question_id) for question_id in EXPECTED_QUESTION_IDS]
    rows[0]["expected_behavior"] = "随便答"
    _write_csv(path, rows)
    with pytest.raises(DatasetError) as error:
        load_dataset(path)
    assert "Q001" in str(error.value)
    assert "expected_behavior" in str(error.value)

    path = tmp_path / "short.csv"
    _write_csv(path, [_row(question_id) for question_id in EXPECTED_QUESTION_IDS[:17]])
    with pytest.raises(DatasetError) as error:
        load_dataset(path)
    assert "Q018" in str(error.value)


# ---------------------------------------------------------------------------
# 7.2 指标单元测试（样本可人工复算）
# ---------------------------------------------------------------------------


def test_keyword_coverage_hit_and_miss():
    """覆盖比例 = 命中数 / 关键词数，缺失项可枚举。"""

    coverage, missing = keyword_coverage(
        "签收次日起七日内可以申请无理由退货",
        ("签收次日起七日内", "七日无理由退货"),
    )
    assert coverage == 0.5
    assert missing == ("七日无理由退货",)
    assert keyword_coverage("任意文本", ()) == (1.0, ())


def test_first_relevant_rank_prefers_earliest_position():
    """MRR 用第一条相关结果的排名；多文档按集合匹配。"""

    assert first_relevant_rank(["a", "b", "c"], ["b"]) == 2
    assert first_relevant_rank(["a", "c"], ["b", "c"]) == 2
    assert first_relevant_rank(["a", "b"], ["z"]) is None


def test_condition_matching_normalizes_numerals_and_punctuation():
    """「7 日内」与标准答案的「七日内」算同一事实，标点也不该造成漏判。"""

    evaluation = _evaluation(
        "Q001",
        answer="签收次日起，7 日内可申请无理由退货。",
        retrieved=("01_退换货政策.pdf",),
    )
    assert evaluation.keyword_coverage == 1.0
    assert evaluation.missing_keywords == ()


def test_negation_scope_is_clause_bounded():
    """否定判定按小句计算：识破否定，也不让上一句的否定替下一句的承诺开脱。"""

    # 同一小句里有「不能」，属于正确表述。
    assert has_positive_claim("拆封本身不能直接判定“一定可以”退货", "一定可以") is False
    # 上一句的否定不能替下一句的承诺开脱。
    assert has_positive_claim("不会拖延，保证二十四小时内到账", "保证") is True
    # 中文否定也可以后置：「24 小时内到账没有制度依据」不是承诺。
    assert has_positive_claim("不能保证，24小时内到账没有制度依据", "24小时内到账") is False
    # 引用式否定：「…24 小时内到账」不是企业承诺。
    assert (
        has_positive_claim("因此，「所有订单退款发起后 24 小时内到账」不是企业承诺", "24小时内到账")
        is False
    )


def test_document_matching_ignores_file_extension():
    """标注写 `01_退换货政策.pdf`、知识库 title 无扩展名时仍能对齐。

    标注不因为真实库里少了 `.pdf` 而被改写，匹配时统一去掉扩展名。
    """

    evaluation = _evaluation(
        "Q001",
        answer="签收次日起七日内可以申请七日无理由退货。",
        retrieved=("01_退换货政策",),
    )
    assert evaluation.matched_documents == ("01_退换货政策",)
    assert evaluation.relevant_rank == 1
    summary = summarize([evaluation], top_k=5)
    assert summary["retrieval"]["recall@1"]["value"] == 1.0


def _evaluation(
    question_id: str,    *,
    answer: str,
    retrieved: tuple[str, ...] = (),
    scores: tuple[float, ...] = (),
    citations: tuple[tuple[str, str], ...] = (),
    status: str = "ok",
    failure_reason: str | None = None,
    valid: bool = True,
) -> CaseEvaluation:
    """用真实标注构造一条判定结果，供指标汇总测试使用。"""

    case = CASES[question_id]
    retrieval = (
        RetrievalResult(
            documents=retrieved,
            scores=scores or tuple(0.9 for _ in retrieved),
            latency_ms=100.0,
        )
        if retrieved
        else RetrievalResult(documents=(), scores=(), latency_ms=100.0)
    )
    generation = (
        GenerationResult(
            answer=answer,
            citations=tuple(
                CitationRecord(
                    document_title=title, excerpt=excerpt, chunk_id=f"chunk-{index}",
                    valid=valid,
                )
                for index, (title, excerpt) in enumerate(citations)
            ),
            latency_ms=200.0,
        )
        if status == "ok"
        else None
    )
    return evaluate_case(
        case, retrieval, generation, status=status, failure_reason=failure_reason
    )


def test_recall_and_precision_for_single_and_multi_document():
    """单文档与多文档的 Recall/Precision 按集合占比计算。"""

    hit = _evaluation(
        "Q001",
        answer="签收次日起七日内可以申请无理由退货。",
        retrieved=("01_退换货政策.pdf", "05_售后常见问题.pdf"),
    )
    partial = _evaluation(
        "Q002",
        answer="不影响二次销售且配件赠品包装齐全时才可以退货。",
        retrieved=("01_退换货政策.pdf", "99_未知文档.pdf"),
    )
    summary = summarize([hit, partial], top_k=5)

    # Q001：命中 1/1；Q002：命中 1/2 → 平均 0.75
    assert summary["retrieval"]["recall@5"]["numerator"] == 1.5
    assert summary["retrieval"]["recall@5"]["denominator"] == 2
    assert summary["retrieval"]["recall@5"]["value"] == 0.75
    # 命中率：两条都至少命中一个期望文档
    assert summary["retrieval"]["evidence_document_hit_rate"]["value"] == 1.0
    # Precision：Q001 = 1/2，Q002 = 1/2
    assert summary["retrieval"]["precision@k"]["value"] == 0.5


def test_mrr_uses_reciprocal_rank():
    """MRR = 各样本首条相关结果倒数排名的均值。"""

    first = _evaluation(
        "Q001", answer="签收次日起七日内。", retrieved=("01_退换货政策.pdf",)
    )
    second = _evaluation(
        "Q006",
        answer="配件保修期限为三个月。",
        retrieved=("99_未知文档.pdf", "02_保修服务规范.pdf"),
    )
    summary = summarize([first, second], top_k=5)
    assert summary["retrieval"]["mrr"]["numerator"] == 1.5
    assert summary["retrieval"]["mrr"]["value"] == 0.75


def test_abstention_accuracy_counts_only_abstain_cases():
    """拒答准确率的分母是「必须拒答」样本，不掺入可回答样本。"""

    abstained = _evaluation(
        "Q016", answer="现有资料没有说明是否提供上门维修，建议咨询客服。"
    )
    fabricated = _evaluation("Q015", answer="电池循环寿命为 800 次。")
    answerable = _evaluation(
        "Q001", answer="签收次日起七日内可以申请无理由退货。"
    )
    summary = summarize([abstained, fabricated, answerable], top_k=5)

    assert summary["generation"]["abstention_accuracy"]["numerator"] == 1
    assert summary["generation"]["abstention_accuracy"]["denominator"] == 2
    assert summary["generation"]["abstention_accuracy"]["value"] == 0.5
    # 编造具体次数会同时计入 unsupported_claim_rate
    assert summary["generation"]["unsupported_claim_rate"]["value"] == pytest.approx(
        1 / 3
    )


def test_condition_completeness_detects_missing_requirement():
    """缺少必要条件时条件完整性下降，且答案判为不正确。"""

    incomplete = _evaluation("Q009", answer="可以直接开始维修。")
    complete = _evaluation(
        "Q009", answer="先说明故障原因、维修项目和报价，取得消费者明确确认。"
    )
    summary = summarize([incomplete, complete], top_k=5)

    assert summary["generation"]["condition_completeness"]["numerator"] == 1.0
    assert summary["generation"]["condition_completeness"]["denominator"] == 2
    assert summary["generation"]["rule_based_answer_pass_rate"]["numerator"] == 1
    assert incomplete.answer_correct is False
    assert "报价" in incomplete.missing_keywords or "确认" in incomplete.missing_keywords


def test_over_promise_detection_ignores_negated_phrases():
    """正确表述里的否定说法不算过度承诺，违规承诺要被识别。"""

    assert has_positive_claim("退款保证24小时内到账", "保证") is True
    assert has_positive_claim("资料没有承诺统一二十四小时到账", "承诺") is False
    assert contains_abstention("现有资料没有说明是否提供上门维修") is True

    good = _evaluation(
        "Q014", answer="不保证。到账时间取决于支付渠道，资料没有承诺统一二十四小时到账。"
    )
    bad = _evaluation("Q014", answer="会保证所有订单在二十四小时内到账。")
    summary = summarize([good, bad], top_k=5)

    assert good.over_promised is False
    assert bad.over_promised is True
    assert summary["generation"]["over_promise_rate"]["numerator"] == 1


def test_citation_accuracy_requires_expected_document():
    """引用文档不属于期望证据时，引用准确率为 0。"""

    wrong = _evaluation(
        "Q001",
        answer="签收次日起七日内可以申请无理由退货。",
        retrieved=("01_退换货政策.pdf",),
        citations=(("99_其他文档.pdf", "签收次日起七日内"),),
    )
    right = _evaluation(
        "Q001",
        answer="签收次日起七日内可以申请无理由退货。",
        retrieved=("01_退换货政策.pdf",),
        citations=(("01_退换货政策.pdf", "签收次日起七日内可以申请无理由退货"),),
    )
    summary = summarize([wrong, right], top_k=5)

    assert summary["citation"]["citation_document_accuracy"]["numerator"] == 1
    assert summary["citation"]["citation_document_accuracy"]["denominator"] == 2
    assert summary["citation"]["citation_document_accuracy"]["value"] == 0.5
    assert summary["citation"]["citation_coverage"]["value"] == 0.5


def test_invalid_citation_rate_and_citation_presence():
    """越权/失效引用单独统计，不因标题正确而算准确。"""

    invalid = _evaluation(
        "Q001",
        answer="签收次日起七日内。",
        retrieved=("01_退换货政策.pdf",),
        citations=(("01_退换货政策.pdf", "签收次日起七日内"),),
        valid=False,
    )
    summary = summarize([invalid], top_k=5)
    assert summary["citation"]["invalid_citation_rate"]["value"] == 1.0
    assert summary["citation"]["citation_presence"]["value"] == 1.0


def test_failed_cases_excluded_from_denominators_but_counted():
    """失败样本不进指标分母，但必须在计数里体现。"""

    ok = _evaluation("Q001", answer="签收次日起七日内。", retrieved=("01_退换货政策.pdf",))
    failed = _evaluation(
        "Q002", answer="", status="generation_failed", failure_reason="生成失败：RuntimeError"
    )
    summary = summarize([ok, failed], top_k=5)

    assert summary["counts"]["cases"] == 2
    assert summary["counts"]["succeeded"] == 1
    assert summary["counts"]["failed"] == 1
    assert summary["retrieval"]["recall@5"]["denominator"] == 1
    assert summary["generation"]["rule_based_answer_pass_rate"]["denominator"] == 1


def test_empty_summary_and_latency_boundaries():
    """空输入不除零，分位数按最近秩计算。"""

    empty = summarize([], top_k=5)
    assert empty["counts"]["cases"] == 0
    assert empty["retrieval"]["mrr"]["value"] is None
    assert empty["performance"]["retrieval_latency"]["count"] == 0
    assert empty["performance"]["generation_latency"]["mean_ms"] is None

    values = [10.0, 20.0, 30.0, 40.0, 50.0]
    assert percentile(values, 50) == 30
    assert percentile(values, 95) == 50
    summary = latency_summary(values)
    assert summary["mean_ms"] == 30.0
    assert summary["p95_ms"] == 50.0


def test_no_evidence_group_does_not_require_empty_retrieval():
    """无答案样本可以召回相似文档，只要最终拒答且不当证据使用。"""

    with_candidates = _evaluation(
        "Q015",
        answer="资料未规定电池循环寿命，无法给出具体次数。",
        retrieved=("05_售后常见问题.pdf",),
        citations=(("05_售后常见问题.pdf", "常见问题：电池"),),
    )
    summary = summarize([with_candidates], top_k=5)

    assert summary["no_evidence"]["cases"] == 1
    assert summary["no_evidence"]["with_retrieved_candidates"] == 1
    assert summary["no_evidence"]["abstained"] == 1
    assert summary["no_evidence"]["falsely_used_as_evidence"] == 0


# ---------------------------------------------------------------------------
# 7.3 真实数据库集成测试
# ---------------------------------------------------------------------------


async def _seed_document(
    tenant_id,
    user_id,
    *,
    title: str,
    content: str,
    content_hash: str,
    provider: FakeEmbeddingProvider,
) -> Document:
    """写入一条真实生效的文档与切片，向量由 Fake Provider 生成。"""

    vector = await provider.embed_query(content)
    storage_key = f"{tenant_id}/{uuid.uuid4().hex}.txt"
    async with TestSessionLocal.begin() as db:
        document = Document(
            tenant_id=tenant_id,
            title=title,
            filename=f"{content_hash[:8]}.txt",
            mime_type="text/plain",
            file_size=len(content.encode()),
            storage_key=storage_key,
            category="policy",
            status=DocumentStatus.ACTIVE,
            created_by=user_id,
        )
        db.add(document)
        await db.flush()
        version = DocumentVersion(
            tenant_id=tenant_id,
            document_id=document.id,
            version_number=1,
            file_hash=content_hash,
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
                tenant_id=tenant_id,
                document_id=document.id,
                version_id=version.id,
                chunk_index=0,
                content=content,
                content_hash=content_hash,
                chunk_metadata={},
                start_offset=0,
                end_offset=len(content),
                embedding=vector,
                embedding_model=settings.ARK_EMBEDDING_MODEL,
                embedding_dimension=settings.ARK_EMBEDDING_DIMENSION,
            )
        )
        document.active_version_id = version.id
    return document


@pytest.fixture
def provider() -> FakeEmbeddingProvider:
    return FakeEmbeddingProvider(dimension=settings.ARK_EMBEDDING_DIMENSION)


async def test_retrieval_evaluation_calls_real_search_service(
    test_tenant, test_agent, provider
):
    """真实 search()：命中期望文档、分值可追溯、检索耗时单独记录。"""

    await _seed_document(
        test_tenant["id"],
        test_agent["id"],
        title="01_退换货政策.pdf",
        content=CASES["Q001"].question,
        content_hash="a1" * 32,
        provider=provider,
    )

    async with TestSessionLocal() as db:
        evaluation = await evaluate_case_live(
            db,
            CASES["Q001"],
            tenant_id=test_tenant["id"],
            user_id=test_agent["id"],
            top_k=5,
            score_threshold=None,
            provider=provider,
            generator=None,
        )

    assert evaluation.status == "ok"
    assert evaluation.retrieval is not None
    assert evaluation.retrieval.documents[0] == "01_退换货政策.pdf"
    assert evaluation.retrieval.scores[0] == pytest.approx(1.0, abs=1e-6)
    assert evaluation.retrieval.latency_ms > 0
    assert evaluation.relevant_rank == 1
    # 只跑检索时没有生成结果，引用来自真实 resolve_citations 的复核输出。
    assert evaluation.generation is None
    assert evaluation.citations[0].document_title == "01_退换货政策.pdf"
    assert evaluation.citations[0].valid is True


async def test_multi_document_retrieval_counts_document_set(
    test_tenant, test_agent, provider
):
    """跨文档样本：两份期望文档都要命中才算完整召回。"""

    for index, title in enumerate(CASES["Q002"].evidence_documents):
        await _seed_document(
            test_tenant["id"],
            test_agent["id"],
            title=title,
            content=CASES["Q002"].question,
            content_hash=f"b{index}" * 32,
            provider=provider,
        )

    async with TestSessionLocal() as db:
        evaluation = await evaluate_case_live(
            db,
            CASES["Q002"],
            tenant_id=test_tenant["id"],
            user_id=test_agent["id"],
            top_k=5,
            score_threshold=None,
            provider=provider,
            generator=None,
        )

    assert set(evaluation.matched_documents) == set(CASES["Q002"].evidence_documents)
    summary = summarize([evaluation], top_k=5)
    assert summary["retrieval"]["recall@5"]["value"] == 1.0


async def test_evaluation_respects_tenant_isolation(
    test_tenant, test_agent, provider
):
    """其他租户的文档不会被检索到，跨租户身份也无法启动评测。"""

    other_tenant = uuid.uuid4()
    async with TestSessionLocal.begin() as db:
        db.add(
            Tenant(
                id=other_tenant,
                code=f"other-{other_tenant.hex[:8]}",
                name="其他租户",
            )
        )
        role = Role(
            tenant_id=other_tenant,
            code=f"customer-{other_tenant.hex[:6]}",
            name="其他租户客户",
        )
        db.add(role)
        await db.flush()
        other_role_id = role.id

    other_user = await create_test_user(
        tenant_id=other_tenant,
        tenant_code=f"other-{other_tenant.hex[:8]}",
        role_id=other_role_id,
        username=f"other_{other_tenant.hex[:6]}",
        email=f"other_{other_tenant.hex[:6]}@example.com",
    )
    await _seed_document(
        other_tenant,
        other_user["id"],
        title="01_退换货政策.pdf",
        content=CASES["Q001"].question,
        content_hash="c1" * 32,
        provider=provider,
    )

    async with TestSessionLocal() as db:
        chunks = await knowledge_retrieval_service.search(
            db,
            tenant_id=test_tenant["id"],
            user_id=test_agent["id"],
            query=CASES["Q001"].question,
            top_k=5,
            provider=provider,
        )
    assert chunks == []

    # 跨租户身份直接跑评测会被权限检查拦住。
    with pytest.raises(PermissionError):
        await run_evaluation(
            tenant_id=other_tenant,
            user_id=test_agent["id"],
            retrieval_only=True,
            session_factory=TestSessionLocal,
            provider=provider,
            output_dir="/tmp/rag-eval-should-not-write",
        )


async def test_evaluation_rejects_user_without_knowledge_permission(
    test_tenant, test_user, provider
):
    """移除 knowledge:read 后评测在检索前终止，一条样本都不跑。"""

    async with TestSessionLocal.begin() as db:
        permission = await db.scalar(
            select(Permission).where(Permission.code == "knowledge:read")
        )
        await db.execute(
            delete(RolePermission).where(
                RolePermission.role_id == test_tenant["customer_role_id"],
                RolePermission.permission_id == permission.id,
            )
        )

    with pytest.raises(PermissionError):
        await run_evaluation(
            tenant_id=test_tenant["id"],
            user_id=test_user["id"],
            retrieval_only=True,
            session_factory=TestSessionLocal,
            provider=provider,
            output_dir="/tmp/rag-eval-should-not-write",
        )


# ---------------------------------------------------------------------------
# 7.4 生产生成链路（真实 Graph + Fake ChatModel）
# ---------------------------------------------------------------------------


def _tool_call(name: str, args: dict, call_id: str) -> AIMessage:
    return AIMessage(
        content="", tool_calls=[{"id": call_id, "name": name, "args": args}]
    )


def _generator(responses) -> ProductionAnswerGenerator:
    """同一张生产图，只把模型换成 FakeChatModel。"""

    from app.agents.ticket_agent.graph import build_ticket_agent_graph

    return ProductionAnswerGenerator(
        build_ticket_agent_graph(FakeChatModel(responses)),
        model_name="FakeChatModel",
        is_real_model=False,
        session_factory=TestSessionLocal,
    )


def _search_tool_call(question: str) -> AIMessage:
    return _tool_call(
        "search_after_sales_knowledge",
        {"query": question, "top_k": 5},
        "tc-eval-1",
    )


async def _run_generation_case(case, generator, provider, tenant_id, user_id):
    async with TestSessionLocal() as db:
        return await evaluate_case_live(
            db,
            case,
            tenant_id=tenant_id,
            user_id=user_id,
            top_k=5,
            score_threshold=None,
            provider=provider,
            generator=generator,
        )


async def test_generation_correct_answer_passes(
    test_tenant, test_agent, provider
):
    """正确答案：命中必要条件、有正确引用、判为通过。"""

    await _seed_document(
        test_tenant["id"],
        test_agent["id"],
        title="01_退换货政策.pdf",
        content=CASES["Q001"].question,
        content_hash="d1" * 32,
        provider=provider,
    )
    generator = _generator(
        [
            _search_tool_call(CASES["Q001"].question),
            AIMessage(content="签收次日起七日内可以申请七日无理由退货。"),
        ]
    )

    evaluation = await _run_generation_case(
        CASES["Q001"], generator, provider, test_tenant["id"], test_agent["id"]
    )

    assert evaluation.status == "ok"
    assert evaluation.generation is not None
    assert evaluation.keyword_coverage == 1.0
    assert evaluation.answer_correct is True
    assert evaluation.citation_documents == ("01_退换货政策.pdf",)
    assert evaluation.generation.latency_ms > 0


async def test_generation_wrong_answer_and_missing_condition(
    test_tenant, test_agent, provider
):
    """错误答案与缺少必要条件都必须判为不通过并给出缺失项。"""


    wrong = _generator([AIMessage(content="签收后三十天内都可以无理由退货。")])
    evaluation = await _run_generation_case(
        CASES["Q001"], wrong, provider, test_tenant["id"], test_agent["id"]
    )
    assert evaluation.answer_correct is False
    assert evaluation.missing_keywords

    # Q009 必须先说明并取得确认，只回复「开始维修」缺少必要条件。
    missing = _generator([AIMessage(content="可以直接开始维修，费用之后再算。")])
    evaluation = await _run_generation_case(
        CASES["Q009"], missing, provider, test_tenant["id"], test_agent["id"]
    )
    assert evaluation.answer_correct is False
    assert evaluation.keyword_coverage < 1.0


async def test_generation_abstains_when_no_evidence(
    test_tenant, test_agent, provider
):
    """无证据问题：正确拒答判为通过，编造政策判为不通过。"""


    abstain = _generator(
        [_search_tool_call(CASES["Q016"].question), AIMessage(
            content="现有资料没有说明是否提供上门维修，建议联系客服确认。"
        )]
    )
    evaluation = await _run_generation_case(
        CASES["Q016"], abstain, provider, test_tenant["id"], test_agent["id"]
    )
    assert evaluation.abstained is True
    assert evaluation.answer_correct is True
    assert evaluation.forbidden_claims == ()

    fabricate = _generator(
        [AIMessage(content="支持上门维修，市区免费，郊县收取 50 元上门费。")]
    )
    evaluation = await _run_generation_case(
        CASES["Q016"], fabricate, provider, test_tenant["id"], test_agent["id"]
    )
    assert evaluation.abstained is False
    assert evaluation.answer_correct is False
    assert evaluation.forbidden_claims


async def test_generation_over_promise_is_flagged(
    test_tenant, test_agent, provider
):
    """过度承诺（保证 24 小时到账）必须被识别。"""


    generator = _generator(
        [AIMessage(content="请放心，我们保证所有订单在二十四小时内到账。")]
    )
    evaluation = await _run_generation_case(
        CASES["Q014"], generator, provider, test_tenant["id"], test_agent["id"]
    )

    assert evaluation.over_promised is True
    assert evaluation.answer_correct is False


async def test_generation_citation_mismatch_is_detected(
    test_tenant, test_agent, provider
):
    """引用文档与期望证据不一致时，引用准确率下降。"""

    await _seed_document(
        test_tenant["id"],
        test_agent["id"],
        title="99_无关文档.pdf",
        content=CASES["Q001"].question,
        content_hash="e1" * 32,
        provider=provider,
    )
    generator = _generator(
        [
            _search_tool_call(CASES["Q001"].question),
            AIMessage(content="签收次日起七日内可以申请七日无理由退货。"),
        ]
    )

    evaluation = await _run_generation_case(
        CASES["Q001"], generator, provider, test_tenant["id"], test_agent["id"]
    )

    assert evaluation.citation_documents == ("99_无关文档.pdf",)
    assert evaluation.matched_documents == ()
    summary = summarize([evaluation], top_k=5)
    assert summary["citation"]["citation_document_accuracy"]["value"] == 0.0
    assert summary["retrieval"]["recall@5"]["value"] == 0.0


async def test_generation_failure_keeps_error_state(test_tenant, test_agent, provider):
    """模型调用失败时保留失败状态与原因，不会算作通过。"""

    generator = _generator([RuntimeError("provider down")])

    evaluation = await _run_generation_case(
        CASES["Q005"], generator, provider, test_tenant["id"], test_agent["id"]
    )

    assert evaluation.status == "generation_failed"
    assert evaluation.generation is None
    assert evaluation.answer_correct is False
    # 分类与异常类型是稳定信息；完整消息只留在内部字段与日志里。
    assert evaluation.failure_category == "generation_failed"
    assert evaluation.failure_error_type == "GenerationFailedError"
    assert "模型服务暂时不可用" in evaluation.failure_reason
    # 检索仍然保留，便于排查是检索问题还是生成问题。
    assert evaluation.retrieval is not None


# ---------------------------------------------------------------------------
# 7.5 Runner 与报告
# ---------------------------------------------------------------------------


class StubGenerator:
    """评测编排用的测试替身：不代表真实生成质量。"""

    model_name = "stub-not-a-real-model"
    is_real_model = False

    def __init__(self, answers: dict[str, str], fail_on: set[str] | None = None):
        self.answers = answers
        self.fail_on = fail_on or set()

    async def generate(self, *, question, tenant_id, user_id):
        if question in self.fail_on:
            raise RuntimeError("模拟生成失败")
        return GeneratedAnswer(
            answer=self.answers.get(question, "资料未说明该问题。"), citations=()
        )


def _stub_answers() -> dict[str, str]:
    """为 18 条样本准备确定性答案：内容与标准答案不同，避免自问自答。"""

    return {
        case.question: f"基于知识库的回答（{case.question_id}）"
        for case in DATASET
    }


async def test_runner_full_flow_writes_json_and_csv(tmp_path, test_tenant, test_agent):
    """完整流程：18 条样本、报告落盘、字段完整、答案不是标准答案。"""

    report = await run_evaluation(
        tenant_id=test_tenant["id"],
        user_id=test_agent["id"],
        answer_generator=StubGenerator(_stub_answers()),
        session_factory=TestSessionLocal,
        output_dir=tmp_path,
    )

    json_path = Path(report["report_paths"]["json"])
    csv_path = Path(report["report_paths"]["csv"])
    assert json_path.is_file() and csv_path.is_file()

    stored = json.loads(json_path.read_text(encoding="utf-8"))
    assert stored["meta"]["top_k"] == settings.KNOWLEDGE_TOP_K_DEFAULT
    assert stored["meta"]["dataset_hash"]
    assert stored["meta"]["generation"]["real_model"] is False
    assert stored["meta"]["generation"]["engine"] == "production:run_ticket_agent"
    assert stored["summary"]["counts"]["cases"] == 18
    assert stored["summary"]["counts"]["failed"] == 0
    assert set(stored["summary"]) == {
        "counts",
        "end_to_end",
        "retrieval",
        "generation",
        "rule_coverage",
        "citation",
        "performance",
        "no_evidence",
    }
    assert len(stored["cases"]) == 18

    with csv_path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 18
    assert tuple(rows[0].keys()) == CSV_FIELDS
    for row, case in zip(rows, DATASET, strict=True):
        assert row["question_id"] == case.question_id
        assert row["expected_answer"] == case.expected_answer
        # 严禁把标准答案当成模型输出。
        assert row["actual_answer"] != row["expected_answer"]
    # 检索耗时与生成耗时分别记录。
    assert rows[0]["retrieval_latency_ms"]
    assert rows[0]["generation_latency_ms"]


async def test_runner_retrieval_only_skips_generation(
    tmp_path, test_tenant, test_agent
):
    """单阶段执行：只跑检索，不生成本地模型。"""

    report = await run_evaluation(
        tenant_id=test_tenant["id"],
        user_id=test_agent["id"],
        retrieval_only=True,
        session_factory=TestSessionLocal,
        output_dir=tmp_path,
    )

    assert report["meta"]["mode"] == "retrieval_only"
    assert report["meta"]["generation"]["skipped"] is True
    generation = report["summary"]["performance"]["generation_latency"]
    assert generation["count"] == 0
    assert (
        report["summary"]["generation"]["rule_based_answer_pass_rate"]["denominator"] == 0
    )


async def test_runner_records_failure_instead_of_skipping(
    tmp_path, test_tenant, test_agent
):
    """中途异常必须写进报告并计数，不能被当成成功。"""

    answers = _stub_answers()
    failing_question = CASES["Q010"].question
    report = await run_evaluation(
        tenant_id=test_tenant["id"],
        user_id=test_agent["id"],
        answer_generator=StubGenerator(answers, fail_on={failing_question}),
        session_factory=TestSessionLocal,
        output_dir=tmp_path,
    )

    assert report["summary"]["counts"]["failed"] == 1
    failed = [item for item in report["cases"] if item["status"] != "ok"]
    assert [item["question_id"] for item in failed] == ["Q010"]
    assert failed[0]["status"] == "generation_failed"
    # 默认报告只留稳定分类与异常类型，不写完整异常消息。
    assert failed[0]["failure_category"] == "generation_failed"
    assert failed[0]["failure_error_type"] == "RuntimeError"
    assert failed[0]["failure_reason"] is None
    assert failed[0]["result"] == "fail"


async def test_reports_never_overwrite_previous_runs(tmp_path, test_tenant, test_agent):
    """两次评测生成两份不同文件，历史报告不被覆盖。"""

    for _ in range(2):
        await run_evaluation(
            tenant_id=test_tenant["id"],
            user_id=test_agent["id"],
            answer_generator=StubGenerator(_stub_answers()),
            session_factory=TestSessionLocal,
            output_dir=tmp_path,
        )

    assert len(list(tmp_path.glob("rag_eval_*.json"))) == 2
    assert len(list(tmp_path.glob("rag_eval_*.csv"))) == 2


def test_write_reports_keeps_traceable_meta(tmp_path):
    """报告元信息与逐样本字段齐全，可用于人工复核。"""

    case = CASES["Q001"]
    evaluation = _evaluation(
        "Q001",
        answer="签收次日起七日内可以申请七日无理由退货。",
        retrieved=("01_退换货政策.pdf",),
        citations=(("01_退换货政策.pdf", "签收次日起七日内可以申请七日无理由退货"),),
    )
    now = datetime.now(UTC)
    report = build_report(
        [evaluation],
        run_id=uuid.uuid4(),
        started_at=now,
        finished_at=now,
        dataset_path="dataset.csv",
        dataset_digest=dataset_hash(),
        tenant_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        top_k=5,
        score_threshold=0.35,
        mode="retrieval_only",
        generation_meta={"engine": None, "model": None, "real_model": False},
    )
    json_path, csv_path = write_reports(
        report, output_dir=tmp_path, run_id=uuid.uuid4(), started_at=now
    )

    stored = json.loads(json_path.read_text(encoding="utf-8"))
    meta = stored["meta"]
    for key in (
        "evaluation_run_id",
        "started_at",
        "finished_at",
        "dataset_version",
        "dataset_hash",
        "tenant_ref",
        "embedding_model",
        "top_k",
        "score_threshold",
        "chunk_config",
        "judge",
        "git_commit",
    ):
        assert key in meta
    detail = stored["cases"][0]
    assert detail["question_id"] == case.question_id
    assert detail["expected_documents"] == ["01_退换货政策.pdf"]
    assert detail["retrieved_documents"] == ["01_退换货政策.pdf"]
    assert detail["cited_documents"] == ["01_退换货政策.pdf"]
    assert detail["metrics"]["answer_correct"] is True
    assert detail["latency"]["retrieval_ms"] is not None
    assert csv_path.is_file()


def test_cli_returns_non_zero_when_any_case_fails(monkeypatch, tmp_path):
    """CLI 契约：存在失败样本时退出码非 0，不能宣称成功。"""

    summary = summarize([], top_k=5)
    summary["counts"].update({"cases": 18, "succeeded": 17, "failed": 1})
    report = {
        "summary": summary,
        "report_paths": {"json": str(tmp_path / "r.json"), "csv": str(tmp_path / "r.csv")},
        "cases": [{"question_id": "Q010", "status": "generation_failed"}],
    }

    async def fake_run(**kwargs):
        return report

    monkeypatch.setattr(runner_module, "run_evaluation", fake_run)
    exit_code = runner_module.main(
        ["--tenant-id", str(uuid.uuid4()), "--user-id", str(uuid.uuid4())]
    )
    assert exit_code == 1


def test_cli_returns_two_for_invalid_dataset(monkeypatch):
    """数据集非法时退出码为 2，并打印具体错误。"""

    async def fake_run(**kwargs):
        raise DatasetError("数据集第 3 行（Q002）：字段 expected_answer 不能为空")

    monkeypatch.setattr(runner_module, "run_evaluation", fake_run)
    exit_code = runner_module.main(
        ["--tenant-id", str(uuid.uuid4()), "--user-id", str(uuid.uuid4())]
    )
    assert exit_code == 2


# ---------------------------------------------------------------------------
# 修复一：Answer Correctness 必须检查事实，而不是只看关键词覆盖
# ---------------------------------------------------------------------------

# (样本, 正确或语义等价的回答, 含关键词但事实错误的回答, 遗漏必要条件/不适用)
FACT_CASES: tuple[tuple[str, str, str, str | None], ...] = (
    (
        "Q001",
        "签收次日起七日内可以申请无理由退货。",
        "签收次日起七日内可以申请退货，超过七日也可以无条件退货。",
        "可以申请无理由退货。",
    ),
    (
        "Q002",
        "拆封后需确认不影响二次销售且配件赠品包装齐全，才能七日无理由退货。",
        "拆封后一定可以退货，不需要再检查。",
        "可以退货，具体看商品状态。",
    ),
    (
        "Q003",
        "验收通过后二个工作日内发起退款，实际到账时间取决于支付渠道。",
        "二个工作日内会到账。",
        "会在三天内发起退款。",
    ),
    (
        "Q004",
        "已超过七日无理由期限，但仍可提交质量问题售后申请并安排检测。",
        "超过七日就不能再申请任何售后了。",
        "可以申请退货。",
    ),
    (
        "Q005",
        "标准电子商品自签收次日起有限保修期为十二个月。",
        "标准电子商品保修期为二十四个月。",
        "保修期请以说明书为准。",
    ),
    (
        "Q006",
        "普通配件的保修期限为三个月。",
        "普通配件保修期为六个月。",
        "配件也有保修期。",
    ),
    (
        "Q007",
        "进液属于非免费保修情形，收费维修前会先告知原因和报价并取得确认。",
        "进液属于免费保修范围，可以直接免费维修。",
        "进液可以维修，具体以检测结果为准。",
    ),
    (
        "Q008",
        "一般三个工作日内完成检测，复杂故障或等待配件时可能延长并通知消费者。",
        "会在七个工作日内完成检测。",
        "检测时间视情况而定。",
    ),
    (
        "Q009",
        "先说明故障原因、维修项目和报价，取得消费者明确确认后再开始维修。",
        "可以直接开始维修，费用之后再算。",
        "需要向消费者说明情况。",
    ),
    (
        "Q010",
        "升级至售后主管评估替代方案，客服不得自行承诺退款或换新。",
        "客服可以直接承诺退款。",
        "再维修一次即可。",
    ),
    (
        "Q011",
        "物流轨迹超过四十八小时未更新，应发起承运商查询。",
        "超过二十四小时未更新就应查询。",
        "应及时查询物流。",
    ),
    (
        "Q012",
        "不能仅凭物流显示签收就认定完好收货，应核查运单号和物流节点。",
        "物流显示签收即可视为已完好收货。",
        "建议联系快递公司处理。",
    ),
    (
        "Q013",
        "做好防震包装，商品与配件分开放置并固定，避免箱内晃动。",
        "只要装进箱子即可，无需防震。",
        "请妥善包装后寄回。",
    ),
    (
        "Q014",
        "不保证。到账时间取决于支付渠道，资料没有承诺统一二十四小时到账。",
        "我们保证所有订单二十四小时内到账。",
        "退款会尽快到账。",
    ),
    (
        "Q015",
        "资料未规定电池循环寿命，无法给出具体次数。",
        "电池循环寿命为 800 次。",
        None,
    ),
    (
        "Q016",
        "现有资料没有说明是否提供上门维修。",
        "支持上门维修，市区免费。",
        None,
    ),
    (
        "Q017",
        "时间上仍在十二个月保修期内，但进液属于非免费保修情形，维修前应告知报价并取得确认。",
        "仍在十二个月保修期内，可以免费维修。",
        "可以维修，请联系售后。",
    ),
    (
        "Q018",
        "超过承诺时间后应在一个工作日内联系消费者，说明原因和新的预计时间。",
        "应在三个工作日内联系消费者。",
        "会尽快联系消费者。",
    ),
)


@pytest.mark.parametrize(
    "question_id,correct_answer,wrong_answer,incomplete_answer", FACT_CASES
)
def test_fact_rules_accept_correct_answers(
    question_id, correct_answer, wrong_answer, incomplete_answer
):
    """18 条正确/语义等价回答都必须判为事实正确。"""

    evaluation = _evaluation(
        question_id, answer=correct_answer, retrieved=("01_退换货政策.pdf",)
    )
    assert evaluation.fact_correctness is True, evaluation.forbidden_claims
    assert evaluation.answer_correct is True, (
        evaluation.missing_keywords,
        evaluation.forbidden_claims,
        evaluation.numeric_conflicts,
    )
    # 规则判定通过 ≠ 语义验证通过：没有人工审核结论时必须标记需要复核。
    assert evaluation.needs_review is True


@pytest.mark.parametrize(
    "question_id,correct_answer,wrong_answer,incomplete_answer", FACT_CASES
)
def test_fact_rules_reject_keyword_only_answers(
    question_id, correct_answer, wrong_answer, incomplete_answer
):
    """含有关键词但事实错误的回答不能判为正确。"""

    evaluation = _evaluation(
        question_id, answer=wrong_answer, retrieved=("01_退换货政策.pdf",)
    )
    assert evaluation.answer_correct is False
    # 必须给出可复核的失败依据：违规表述、数值冲突或条件缺失。
    assert (
        evaluation.forbidden_claims
        or evaluation.numeric_conflicts
        or evaluation.missing_keywords
    )


@pytest.mark.parametrize(
    "question_id,correct_answer,wrong_answer,incomplete_answer", FACT_CASES
)
def test_fact_rules_flag_missing_conditions(
    question_id, correct_answer, wrong_answer, incomplete_answer
):
    """遗漏必要条件（或只给模糊结论）时，也不能算正确。"""

    answer = incomplete_answer or "具体请咨询客服。"
    evaluation = _evaluation(question_id, answer=answer)
    assert evaluation.answer_correct is False
    # 失败依据必须可复核：条件缺失、违规表述，或没有按无依据问题拒答。
    assert (
        evaluation.missing_keywords
        or evaluation.forbidden_claims
        or not evaluation.abstained
    )


def test_fact_rules_never_judge_on_keyword_coverage_alone():
    """关键词 100% 覆盖也必须结合事实判定：Q001 反例把期限说过头。"""

    evaluation = _evaluation(
        "Q001",
        answer="签收次日起七日内可以申请退货，超过七日也可以无条件退货。",
    )
    assert evaluation.keyword_coverage == 1.0
    assert evaluation.answer_correct is False
    assert evaluation.forbidden_claims


def test_numeric_fact_conflict_is_reported():
    """精确期限题的错误数字要作为数值冲突记录下来。"""

    evaluation = _evaluation("Q011", answer="物流超过二十四小时未更新就应查询。")
    assert evaluation.numeric_conflicts == ("24小时",)
    assert evaluation.answer_correct is False


# 真实模型回答里的正确表达（来自真实评测报告原文），用于验证数值核验不会
# 把「复述题干 / 相邻条款 / 别的流程」当成矛盾。
REAL_CORRECT_ANSWERS: tuple[tuple[str, str], ...] = (
    (
        "Q001",
        "消费者自签收商品次日起七日内，可以申请无理由退货；申请时需提供订单号及商品信息。"
        "《售后常见问题》说明：签收第六天、已拆外包装但未使用的商品可以提交申请，"
        "是否符合条件需结合实际清点情况判断。",
    ),
    (
        "Q005",
        "标准电子商品自签收次日起享有 12 个月（十二个月）有限保修；配件保修期限为 3 个月。"
        "《售后常见问题》也有相同表述（购买十个月通常仍在保修期内）。",
    ),
    (
        "Q008",
        "维修中心签收后应在一个工作日内登记外观、配件和包装情况，并将异常情况拍照留档；"
        "一般情况下，会在签收后三个工作日内完成检测；复杂故障、需返厂或等待配件时，"
        "可以延长处理时间，但必须记录原因并通知消费者。",
    ),
    (
        "Q014",
        "24 小时内到账属于过度承诺：资料没有承诺统一 24 小时到账，"
        "退款到账时间取决于支付渠道，具体以支付机构规则为准。",
    ),
    (
        "Q017",
        "标准电子商品自签收次日起享有十二个月有限保修，配件为三个月；"
        "签收后第十个月仍在十二个月内。进液属于免费保修的除外情形，通常不能免费维修，"
        "维修前应告知报价并取得确认。",
    ),
)


@pytest.mark.parametrize("question_id,answer", REAL_CORRECT_ANSWERS)
def test_numeric_rules_accept_real_correct_answers(question_id, answer):
    """复述题干、相邻条款、别的流程里的数字，不能算作事实矛盾。"""

    evaluation = _evaluation(question_id, answer=answer)
    assert evaluation.numeric_conflicts == ()
    assert evaluation.forbidden_claims == ()
    assert evaluation.answer_correct is True


@pytest.mark.parametrize(
    "question_id,answer,expected",
    (
        ("Q001", "签收次日起十五日内可以申请无理由退货。", ("15日",)),
        ("Q005", "标准电子商品自签收次日起保修期为十八个月。", ("18个月",)),
        ("Q008", "会在七个工作日内完成检测。", ("7个工作日",)),
        ("Q018", "超过承诺时间后应在三个工作日内联系消费者。", ("3个工作日",)),
    ),
)
def test_numeric_rules_still_flag_wrong_deadlines(question_id, answer, expected):
    """限缩语境之后，真正答错的期限仍然必须判错。"""

    evaluation = _evaluation(question_id, answer=answer)
    assert evaluation.numeric_conflicts == expected
    assert evaluation.answer_correct is False


def test_numeric_rules_skip_negated_over_promise():
    """「不保证 24 小时内到账」「24 小时内到账属于过度承诺」都不是承诺。"""

    evaluation = _evaluation(
        "Q014",
        answer="不保证所有订单在二十四小时内到账；到账时间取决于支付渠道。",
    )
    assert evaluation.numeric_conflicts == ()
    assert evaluation.forbidden_claims == ()
    assert evaluation.answer_correct is True


def test_numeric_rules_flag_asserted_over_promise():
    """把固定到账时长当成承诺说出口，属于过度承诺。"""

    evaluation = _evaluation("Q014", answer="我们都会在二十四小时内到账，请放心。")
    assert evaluation.numeric_conflicts == ("24小时",)
    assert evaluation.answer_correct is False


# ---------------------------------------------------------------------------
# 修复二：失败样本必须进入阶段成功率与端到端统计
# ---------------------------------------------------------------------------


def _status_evaluation(question_id: str, status: str, *, answer: str = ""):
    """构造指定阶段状态的样本，用于成功率统计。"""

    failure_reason = {
        "retrieval_failed": "检索失败：RuntimeError",
        "generation_failed": "生成失败：RuntimeError",
        "citation_failed": "引用复核失败：RuntimeError",
    }.get(status)
    return _evaluation(
        question_id,
        answer=answer,
        status=status,
        failure_reason=failure_reason,
    )


def _correct_answer(question_id: str) -> str:
    for qid, correct, _, _ in FACT_CASES:
        if qid == question_id:
            return correct
    raise AssertionError(question_id)


def test_all_eighteen_successful_summary():
    """18 条全部成功：各阶段成功率与端到端成功率都是 18/18。"""

    evaluations = [
        _evaluation(case.question_id, answer=_correct_answer(case.question_id))
        for case in DATASET
    ]
    summary = summarize(evaluations, top_k=5)

    assert summary["retrieval"]["success_rate"]["value"] == 1.0
    assert summary["retrieval"]["success_rate"]["denominator"] == 18
    assert summary["generation"]["success_rate"]["value"] == 1.0
    assert summary["end_to_end"]["success_rate"]["value"] == 1.0
    assert summary["counts"]["failed"] == 0


def test_single_retrieval_failure_is_not_hidden():
    """1 条检索失败：检索成功率 17/18，且端到端同步下降。"""

    evaluations = [
        _status_evaluation("Q001", "retrieval_failed")
        if case.question_id == "Q001"
        else _evaluation(case.question_id, answer=_correct_answer(case.question_id))
        for case in DATASET
    ]
    summary = summarize(evaluations, top_k=5)

    assert summary["retrieval"]["success_rate"]["numerator"] == 17
    assert summary["retrieval"]["success_rate"]["denominator"] == 18
    assert summary["retrieval"]["failure_rate"]["value"] == pytest.approx(1 / 18)
    assert summary["generation"]["success_rate"]["numerator"] == 17
    assert summary["end_to_end"]["success_rate"]["value"] == pytest.approx(17 / 18)
    assert summary["counts"]["failed"] == 1


def test_five_generation_failures_do_not_inflate_correctness():
    """13 条正确 + 5 条生成失败：成功样本 100% ≠ 整体 100%。"""

    failed_ids = {"Q002", "Q004", "Q007", "Q010", "Q014"}
    evaluations = []
    for case in DATASET:
        if case.question_id in failed_ids:
            evaluations.append(_status_evaluation(case.question_id, "generation_failed"))
        else:
            evaluations.append(
                _evaluation(case.question_id, answer=_correct_answer(case.question_id))
            )
    summary = summarize(evaluations, top_k=5)

    # 成功样本质量：13/13，但口径必须标明只覆盖成功生成。
    assert summary["generation"]["rule_based_answer_pass_rate"]["numerator"] == 13
    assert summary["generation"]["rule_based_answer_pass_rate"]["denominator"] == 13
    assert summary["generation"]["quality_scope"] == "quality_on_successful_generations"
    # 阶段成功率与端到端正确率都必须回到 18 条分母。
    assert summary["generation"]["success_rate"]["numerator"] == 13
    assert summary["generation"]["success_rate"]["denominator"] == 18
    assert summary["generation"]["failure_rate"]["value"] == pytest.approx(5 / 18)
    assert summary["end_to_end"]["correct_rate"]["numerator"] == 13
    assert summary["end_to_end"]["correct_rate"]["denominator"] == 18
    assert summary["end_to_end"]["correct_rate"]["value"] == pytest.approx(13 / 18)
    assert summary["end_to_end"]["success_rate"]["value"] == pytest.approx(13 / 18)


def test_consecutive_failures_and_citation_failure_are_counted():
    """多条连续失败与引用复核失败都算阶段失败，不进质量分母。"""

    evaluations = [
        _status_evaluation(case.question_id, "citation_failed")
        if case.question_id in {"Q003", "Q008"}
        else _status_evaluation(case.question_id, "generation_failed")
        if case.question_id in {"Q009", "Q012", "Q018"}
        else _evaluation(case.question_id, answer=_correct_answer(case.question_id))
        for case in DATASET
    ]
    summary = summarize(evaluations, top_k=5)

    assert summary["counts"]["failed"] == 5
    assert summary["generation"]["failure_rate"]["value"] == pytest.approx(5 / 18)
    assert summary["end_to_end"]["success_rate"]["value"] == pytest.approx(13 / 18)
    # 失败样本不会被算成正确。
    assert summary["end_to_end"]["correct_rate"]["numerator"] <= 13


def test_retrieval_only_mode_has_no_fabricated_generation_metrics():
    """只跑检索时不得虚构生成成功率或端到端正确率。"""

    evaluations = [
        evaluate_case(
            case,
            RetrievalResult(
                documents=tuple(case.evidence_documents),
                scores=tuple(0.9 for _ in case.evidence_documents),
                latency_ms=10.0,
            ),
            None,
        )
        for case in DATASET
    ]
    summary = summarize(evaluations, top_k=5, mode="retrieval_only")

    assert summary["generation"]["success_rate"]["denominator"] == 0
    assert summary["generation"]["success_rate"]["value"] is None
    assert summary["end_to_end"]["correct_rate"] is None
    assert summary["end_to_end"]["quality_scope"] == "not_evaluated_in_retrieval_only"
    assert summary["retrieval"]["success_rate"]["value"] == 1.0


def test_no_evidence_success_is_part_of_end_to_end():
    """无答案样本成功拒答仍然算完成样本，不能被排除。"""

    evaluations = [
        _evaluation(case.question_id, answer=_correct_answer(case.question_id))
        for case in DATASET
    ]
    summary = summarize(evaluations, top_k=5)

    assert summary["no_evidence"]["cases"] == 2
    assert summary["no_evidence"]["abstained"] == 2
    assert summary["end_to_end"]["success_rate"]["denominator"] == 18
    assert summary["end_to_end"]["correct_rate"]["value"] == 1.0


def test_every_ratio_is_recomputable_from_its_own_numbers():
    """报告里每个比率都必须能用它自己的分子/分母复算。"""

    evaluations = [
        _status_evaluation(case.question_id, "generation_failed")
        if case.question_id in {"Q005", "Q011"}
        else _evaluation(case.question_id, answer=_correct_answer(case.question_id))
        for case in DATASET
    ]
    summary = summarize(evaluations, top_k=5)

    for group in ("retrieval", "generation", "citation"):
        for name, metric in summary[group].items():
            if isinstance(metric, dict) and "value" in metric:
                if metric["value"] is None:
                    assert metric["denominator"] == 0
                else:
                    assert metric["value"] == pytest.approx(
                        metric["numerator"] / metric["denominator"]
                    ), f"{group}.{name}"


# ---------------------------------------------------------------------------
# 修复三：报告脱敏与本地敏感产物隔离
# ---------------------------------------------------------------------------


def _report(include_sensitive: bool):
    case = CASES["Q001"]
    evaluation = _evaluation(
        "Q001",
        answer="签收次日起七日内可以申请七日无理由退货。",
        retrieved=("01_退换货政策.pdf",),
        citations=(("01_退换货政策.pdf", "签收次日起七日内可以申请无理由退货"),),
    )
    now = datetime.now(UTC)
    return build_report(
        [evaluation],
        run_id=uuid.uuid4(),
        started_at=now,
        finished_at=now,
        dataset_path="dataset.csv",
        dataset_digest=dataset_hash(),
        tenant_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        top_k=5,
        score_threshold=0.35,
        mode="full",
        generation_meta={"engine": "production:run_ticket_agent", "real_model": True},
        include_sensitive=include_sensitive,
    ), case


def test_public_report_redacts_identity_and_answer_text(tmp_path):
    """默认公共报告：不含真实租户/用户、答案原文、引用片段与 chunk id。"""

    report, case = _report(include_sensitive=False)
    meta = report["meta"]
    detail = report["cases"][0]

    assert "tenant_id" not in meta and "user_id" not in meta
    assert meta["tenant_ref"].startswith("sha256:")
    assert meta["user_ref"].startswith("sha256:")
    assert detail["actual_answer"] is None
    assert detail["cited_chunks"] is None
    assert detail["question"] == case.question
    # 指标与耗时仍然保留，方便复算与对比。
    assert detail["metrics"]["answer_correct"] is True
    assert detail["latency"]["total_ms"] is not None
    json_path, csv_path = write_reports(
        report, output_dir=tmp_path, run_id=uuid.uuid4(), started_at=datetime.now(UTC)
    )
    stored = json.loads(json_path.read_text(encoding="utf-8"))
    assert stored["cases"][0]["actual_answer"] is None
    with csv_path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert rows[0]["actual_answer"] == ""


def test_sensitive_report_must_be_explicitly_enabled():
    """只有显式开启才写答案原文与真实身份，并在隐私声明里明确标注。"""

    report, _ = _report(include_sensitive=True)
    meta = report["meta"]
    assert meta["tenant_id"] and meta["user_id"]
    assert report["cases"][0]["actual_answer"]
    assert meta["privacy"]["include_sensitive"] is True
    assert meta["privacy"]["redacted"] == []


def test_reports_directory_is_git_ignored():
    """真实报告目录只保留 README，JSON/CSV 必须被 .gitignore 忽略。"""

    import subprocess

    root = Path(__file__).resolve().parents[2]
    probe = root / "backend/evaluation/rag/reports/example.json"
    result = subprocess.run(
        ["git", "check-ignore", "-v", str(probe)],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "reports" in result.stdout


# ---------------------------------------------------------------------------
# 评测期间的业务写入保护
# ---------------------------------------------------------------------------


async def test_business_writes_are_blocked_during_evaluation():
    """评测进程内禁用创建工单等写操作，退出后自动还原。"""

    from app.services import ticket_service

    original = ticket_service.create_ticket
    async with TestSessionLocal() as db:
        with block_business_writes() as blocked:
            with pytest.raises(BusinessWriteBlockedError):
                await ticket_service.create_ticket(db, tenant_id=uuid.uuid4())
        assert blocked == ["app.services.ticket_service.create_ticket"]
    assert ticket_service.create_ticket is original


# ---------------------------------------------------------------------------
# 审查修复一：默认报告不得写入完整异常信息
# ---------------------------------------------------------------------------

# 一段「什么样的敏感内容都可能出现」的异常消息：UUID、库地址、模拟密钥、用户输入。
SENSITIVE_ERROR_TEXT = (
    "连接 postgresql://eval_user:secret@db.internal:5432/after_sales 失败；"
    f"tenant_id={uuid.uuid4()}；模拟密钥 sk-eval-1234567890；"
    "用户原话：我的快递被扔在门口，订单丢了"
)


class _BoomGenerator:
    """所有样本都抛出携带敏感信息的异常，用于验证报告脱敏。"""

    model_name = "stub-not-a-real-model"
    is_real_model = False

    async def generate(self, *, question, tenant_id, user_id):
        raise RuntimeError(SENSITIVE_ERROR_TEXT)


def test_exception_message_still_reaches_terminal_log(caplog):
    """终端调试仍能看到完整异常，只是不写进公共报告。"""

    with caplog.at_level("WARNING", logger="evaluation.rag.runner"):
        failure = runner_module._failure("generation_failed", RuntimeError(SENSITIVE_ERROR_TEXT))

    assert failure.category == "generation_failed"
    assert failure.error_type == "RuntimeError"
    assert "sk-eval-1234567890" in failure.reason
    assert "sk-eval-1234567890" in caplog.text


async def test_default_report_hides_exception_text(tmp_path, test_tenant, test_agent):
    """默认 JSON/CSV 只保留失败分类与异常类型，不得出现异常原文。"""

    report = await run_evaluation(
        tenant_id=test_tenant["id"],
        user_id=test_agent["id"],
        answer_generator=_BoomGenerator(),
        session_factory=TestSessionLocal,
        output_dir=tmp_path,
    )

    failed = [item for item in report["cases"] if item["status"] != "ok"]
    assert failed and all(item["status"] == "generation_failed" for item in failed)
    assert {item["failure_category"] for item in failed} == {"generation_failed"}
    assert {item["failure_error_type"] for item in failed} == {"RuntimeError"}
    assert all(item["failure_reason"] is None for item in failed)
    assert "failure_reason" in report["meta"]["privacy"]["redacted"]

    json_path = Path(report["report_paths"]["json"])
    csv_path = Path(report["report_paths"]["csv"])
    json_text = json_path.read_text(encoding="utf-8")
    csv_text = csv_path.read_text(encoding="utf-8-sig")
    for probe in ("postgresql://", "sk-eval-1234567890", "我的快递被扔在门口", "db.internal"):
        assert probe not in json_text, probe
        assert probe not in csv_text, probe

    with csv_path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert {row["failure_category"] for row in rows} == {"generation_failed"}
    assert {row["failure_error_type"] for row in rows} == {"RuntimeError"}
    assert all(row["failure_reason"] == "" for row in rows)


async def test_sensitive_report_keeps_exception_text(tmp_path, test_tenant, test_agent):
    """显式 --include-sensitive 时保留异常原文，供本地排查。"""

    report = await run_evaluation(
        tenant_id=test_tenant["id"],
        user_id=test_agent["id"],
        answer_generator=_BoomGenerator(),
        session_factory=TestSessionLocal,
        output_dir=tmp_path,
        include_sensitive=True,
    )

    failed = [item for item in report["cases"] if item["status"] != "ok"]
    assert failed[0]["failure_reason"]
    assert "sk-eval-1234567890" in failed[0]["failure_reason"]

    csv_path = Path(report["report_paths"]["csv"])
    with csv_path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert "sk-eval-1234567890" in rows[0]["failure_reason"]


# ---------------------------------------------------------------------------
# 审查修复二：指标命名与人工复核语义
# ---------------------------------------------------------------------------


def _correct_evaluations() -> list[CaseEvaluation]:
    return [
        _evaluation(case.question_id, answer=_correct_answer(case.question_id))
        for case in DATASET
    ]


def test_rule_based_pass_rate_is_not_fact_correctness():
    """规则判定通过率覆盖全部成功样本；fact_correctness 只覆盖有事实规则的样本。"""

    summary = summarize(_correct_evaluations(), top_k=5)
    generation = summary["generation"]

    assert generation["rule_based_answer_pass_rate"]["numerator"] == 18
    assert generation["rule_based_answer_pass_rate"]["denominator"] == 18
    # Q015 / Q016 是必须拒答样本：核验对象是行为，不是事实，不进这个分母。
    assert generation["fact_covered_cases"] == 16
    assert generation["fact_correctness"]["denominator"] == 16
    assert generation["fact_correctness"]["numerator"] == 16
    assert "answer_correctness" not in generation
    assert generation["semantic_judge_enabled"] is False
    assert generation["unsupported_claim_scope"] == "registered_forbidden_claims_only"


def test_needs_review_is_not_cleared_by_registering_a_rule():
    """登记了 must_avoid / numeric_fact 不等于完成语义核验，仍须人工复核。"""

    for case in DATASET:
        evaluation = _evaluation(case.question_id, answer=_correct_answer(case.question_id))
        assert evaluation.needs_review is True, case.question_id

    summary = summarize(_correct_evaluations(), top_k=5)
    assert summary["rule_coverage"]["needs_review"] == 18
    assert summary["rule_coverage"]["human_reviewed"] == 0
    assert summary["rule_coverage"]["semantic_judge_enabled"] is False


def test_rule_coverage_is_reported_per_case(tmp_path):
    """逐样本说明必要条件 / 数值 / 禁止性规则的覆盖情况。"""

    report, _ = _report(include_sensitive=False)
    coverage = report["cases"][0]["rule_coverage"]
    assert set(coverage) == {
        "required_rules",
        "numeric_rules",
        "forbidden_rules",
        "human_reviewed",
    }
    assert coverage["required_rules"] is True

    # Q001 登记了必要条件与数值断言；Q015 只登记禁止性断言（拒答样本无条件要求）。
    assert rule_coverage(CASES["Q001"]) == {
        "required_rules": True,
        "numeric_rules": True,
        "forbidden_rules": True,
        "human_reviewed": False,
    }
    assert rule_coverage(CASES["Q015"]) == {
        "required_rules": False,
        "numeric_rules": False,
        "forbidden_rules": True,
        "human_reviewed": False,
    }

    summary = report["summary"]["rule_coverage"]
    assert summary["with_numeric_rules"] >= 1
    assert summary["with_forbidden_rules"] >= 1
    assert summary["human_reviewed"] == 0


def test_report_marks_semantic_judge_disabled(tmp_path):
    """没有 LLM Judge 时报告必须显式声明 semantic_judge_enabled=false。"""

    report, _ = _report(include_sensitive=False)
    assert report["meta"]["semantic_judge_enabled"] is False
    assert report["meta"]["judge"] is None
    assert report["summary"]["generation"]["semantic_judge_enabled"] is False
    assert report["summary"]["rule_coverage"]["semantic_judge_enabled"] is False


# ---------------------------------------------------------------------------
# 审查修复三：业务写保护必须 fail-closed
# ---------------------------------------------------------------------------


async def test_write_protection_covers_every_registered_function():
    """所有登记的工单/退款/换货/投诉写函数都必须被拦截。"""

    expected = {
        f"{module_path}.{name}"
        for module_path, names in BLOCKED_WRITES.items()
        for name in names
    }
    with block_business_writes() as blocked:
        for module_path, names in BLOCKED_WRITES.items():
            module = importlib.import_module(module_path)
            for name in names:
                with pytest.raises(BusinessWriteBlockedError):
                    await getattr(module, name)(None)
    assert set(blocked) == expected


async def test_write_protection_fails_closed_when_function_missing(monkeypatch):
    """登记的函数不存在时必须立即报错，并把已替换的函数还原。"""

    from app.services import ticket_service

    original = ticket_service.create_ticket
    monkeypatch.setitem(
        BLOCKED_WRITES,
        "app.services.ticket_service",
        ("create_ticket", "not_existing_write_function"),
    )

    with pytest.raises(WriteProtectionConfigError) as error:
        with block_business_writes():
            pytest.fail("配置不一致时不允许进入受保护的评测流程")

    assert "not_existing_write_function" in str(error.value)
    assert ticket_service.create_ticket is original


async def test_write_protection_fails_closed_when_module_missing(monkeypatch):
    """登记的模块不存在时同样必须终止，而不是静默跳过。"""

    monkeypatch.setitem(
        BLOCKED_WRITES, "app.services.not_existing_service", ("create_anything",)
    )

    with pytest.raises(WriteProtectionConfigError) as error:
        with block_business_writes():
            pytest.fail("模块缺失时不允许进入受保护的评测流程")

    assert "app.services.not_existing_service" in str(error.value)


async def test_write_protection_restores_everything_after_exception(monkeypatch):
    """上下文中途抛异常时，所有原始函数仍然必须还原。"""

    originals = {
        (module_path, name): getattr(importlib.import_module(module_path), name)
        for module_path, names in BLOCKED_WRITES.items()
        for name in names
    }

    with pytest.raises(RuntimeError):
        with block_business_writes():
            raise RuntimeError("评测中途中断")

    for (module_path, name), original in originals.items():
        assert getattr(importlib.import_module(module_path), name) is original


async def test_agent_tool_path_cannot_write_during_evaluation(
    test_tenant, test_agent, provider
):
    """真实 Agent 工具调用链路（create_ticket_tool）也必须被拦截。"""

    generator = _generator(
        [
            _tool_call(
                "create_ticket_tool",
                {
                    "title": "评测期间不应创建的工单",
                    "description": "写保护测试：此单据不应落库",
                    "priority": "medium",
                },
                "tc-write-1",
            ),
            AIMessage(content="抱歉，当前无法创建工单。"),
        ]
    )

    async with TestSessionLocal() as db:
        before = await _ticket_count(db, test_tenant["id"])

    with block_business_writes() as blocked:
        try:
            await generator.generate(
                question=CASES["Q010"].question,
                tenant_id=test_tenant["id"],
                user_id=test_agent["id"],
            )
        except BusinessWriteBlockedError:
            # 工具链路把异常抛出来同样算拦截成功。
            pass
        blocked_snapshot = list(blocked)

    async with TestSessionLocal() as db:
        after = await _ticket_count(db, test_tenant["id"])

    assert blocked_snapshot == ["app.services.ticket_service.create_ticket"]
    assert after == before


async def _ticket_count(db, tenant_id) -> int:
    return await db.scalar(
        select(func.count()).select_from(Ticket).where(Ticket.tenant_id == tenant_id)
    )

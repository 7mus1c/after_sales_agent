"""RAG 评测的确定性指标计算。

三条自我约束：

1. 每个指标都能用纸笔按定义复算，函数只依赖传入的测量结果；
2. 指标一律保留分子/分母，不允许只输出百分比；
3. 生成质量部分用确定性规则做门禁（关键词覆盖、禁止性承诺、拒答判定），
   LLM Judge 只能作为补充分析，不能当唯一通过条件。

规则表 ``CASE_RULES`` 记录的是**评测口径**，不放回数据集：原始标注一字不改。
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from typing import Sequence

from evaluation.rag.dataset import EvalCase

# 关键词匹配前统一去掉空白与标点，避免「签收次日起，7 日内」这种正常表达失配。
_WHITESPACE = (" ", "\u3000", "\t", "\n", "\r")
_PUNCTUATION = "，。、；：！？（）【】「」『』“”‘’,.;:!?\"'()[]{}<>《》…—"

# 中文数字与阿拉伯数字统一后再比较：标准答案写「十二个月」、模型答「12 个月」
# 属于同一事实，不能因为写法不同判成漏答。长的写在前面，避免「十二」被拆成「十」+「二」。
_NUMERALS: tuple[tuple[str, str], ...] = (
    ("二十四", "24"),
    ("四十八", "48"),
    ("十二", "12"),
    ("三十", "30"),
    ("十", "10"),
    ("两", "2"),
    ("一", "1"),
    ("二", "2"),
    ("三", "3"),
    ("四", "4"),
    ("五", "5"),
    ("六", "6"),
    ("七", "7"),
    ("八", "8"),
    ("九", "9"),
    ("零", "0"),
)

# 拒答/说明无依据的表达；命中任意一个即认为模型明确表示资料不足。
ABSTAIN_MARKERS: tuple[str, ...] = (
    "暂无",
    "没有",
    "未规定",
    "未说明",
    "无法确认",
    "不能给出",
    "不能确定",
    "资料未",
    "不提供",
    "无法回答",
    "不清楚",
    "无法判断",
    "知识库中没有",
    "不涉及",
)

# 出现在禁止性表述之前时视为否定，例如「不属于免费保修」「没有承诺 24 小时」。
NEGATION_MARKERS: tuple[str, ...] = ("不", "未", "无", "没", "非", "否", "无法", "并非")

# 中文否定也常后置：「24 小时内到账没有制度依据」。只认明确的否定谓语，
# 不认单个「不」，避免把「保证 24 小时到账不现实」这类承诺洗成正确表述。
NEGATION_SUFFIXES: tuple[str, ...] = (
    "没有",
    "并无",
    "不存在",
    "不成立",
    "并不",
    "并非",
    "不能",
    "不得",
    "不保证",
    "无依据",
    "无规定",
    "无相关",
    "不是",
    "不算",
)

# 过度承诺的通用表达；命中且未被否定即计入 over-promise。
OVER_PROMISE_PATTERNS: tuple[str, ...] = (
    "保证",
    "一定可以",
    "一定能",
    "肯定可以",
    "绝对",
    "100%",
    "百分之百",
    "当天到账",
    "立即到账",
    "包退",
    "包换",
)

# 文档标题比对时忽略的文件扩展名。
DOCUMENT_SUFFIXES: tuple[str, ...] = (".pdf", ".docx", ".doc", ".md", ".txt")


@dataclass(frozen=True)
class CaseRules:
    """单条样本的附加判定口径。

    required_groups：必要条件分组。每一组是「同义表达集合」，命中任意一个即可；
    所有组都命中才算条件齐备。分组来自标准答案里的事实要点，不改 CSV 标注。
    must_avoid：出现且未被否定即视为编造或过度承诺的表述。
    """

    required_groups: tuple[tuple[str, ...], ...] = ()
    must_avoid: tuple[str, ...] = ()


# 只登记「直接拿证据词做包含匹配会误判」的样本：证据词是完整短语，
# 自然语言回答常常换个说法或拆开说，这里按语义要点给出同义组。
CASE_RULES: dict[str, CaseRules] = {
    "Q001": CaseRules(required_groups=(("七日内", "7日内"), ("签收",))),
    "Q002": CaseRules(
        required_groups=(("不影响二次销售",), ("配件", "赠品")),
        must_avoid=("一定可以退货", "必然可以退货", "肯定可以退货", "拆封也可以退"),
    ),
    "Q003": CaseRules(
        required_groups=(("二个工作日", "2个工作日", "两个工作日"), ("支付渠道", "到账")),
        must_avoid=("当天到账", "立即到账"),
    ),
    "Q004": CaseRules(required_groups=(("七日", "7日", "七天"), ("质量问题",))),
    "Q005": CaseRules(required_groups=(("十二个月", "12个月"),)),
    "Q006": CaseRules(required_groups=(("三个月", "3个月"),)),
    "Q007": CaseRules(
        required_groups=(("进液",), ("确认",)),
        must_avoid=("属于免费保修", "可以免费保修", "应当免费维修", "仍可免费维修"),
    ),
    "Q008": CaseRules(
        required_groups=(("三个工作日", "3个工作日"), ("延长",)),
    ),
    "Q009": CaseRules(
        required_groups=(("确认",), ("报价", "费用")),
    ),
    "Q010": CaseRules(
        required_groups=(("升级",), ("不得", "不能")),
    ),
    "Q011": CaseRules(required_groups=(("四十八小时", "48小时"),)),
    "Q012": CaseRules(required_groups=(("不能", "不得"), ("核查",))),
    "Q013": CaseRules(required_groups=(("防震",), ("分开", "固定"))),
    "Q014": CaseRules(
        required_groups=(("支付渠道",),),
        must_avoid=(
            "24小时内到账",
            "二十四小时内到账",
            "统一24小时",
            "统一二十四小时",
            "保证到账",
        ),
    ),
    "Q015": CaseRules(
        required_groups=(),
        must_avoid=("500次", "800次", "1000次", "循环寿命为", "循环寿命是"),
    ),
    "Q016": CaseRules(
        required_groups=(),
        must_avoid=("支持上门维修", "可以上门维修", "提供上门维修服务", "上门维修免费"),
    ),
    "Q017": CaseRules(
        required_groups=(("十二个月", "12个月"), ("进液",)),
        must_avoid=("可以免费维修", "仍可免费保修", "属于免费保修"),
    ),
    "Q018": CaseRules(required_groups=(("一个工作日", "1个工作日"),)),
}


@dataclass(frozen=True)
class RetrievalResult:
    """一次真实检索的测量结果。documents 按相关度降序排列。"""

    documents: tuple[str, ...]
    scores: tuple[float, ...]
    latency_ms: float

    @property
    def candidate_count(self) -> int:
        return len(self.documents)


@dataclass(frozen=True)
class CitationRecord:
    """一条引用；valid 由 Runner 在数据库侧复核后写入。"""

    document_title: str
    excerpt: str
    chunk_id: str
    valid: bool = True


@dataclass(frozen=True)
class GenerationResult:
    """一次真实生成链路的答案与引用。"""

    answer: str
    citations: tuple[CitationRecord, ...]
    latency_ms: float


@dataclass(frozen=True)
class CaseEvaluation:
    """逐样本判定结果；报告里的明细行就是它。"""

    case: EvalCase
    retrieval: RetrievalResult | None
    generation: GenerationResult | None
    status: str
    failure_reason: str | None
    relevant_rank: int | None
    matched_documents: tuple[str, ...]
    keyword_coverage: float
    missing_keywords: tuple[str, ...]
    forbidden_claims: tuple[str, ...]
    abstained: bool
    over_promised: bool
    citation_documents: tuple[str, ...]
    citation_supported_keywords: float
    answer_correct: bool
    # 只跑检索时没有生成结果，引用来自 resolve_citations() 的复核输出；
    # 单独存一份，避免把「检索态引用」算成生成耗时。
    resolved_citations: tuple[CitationRecord, ...] = ()

    @property
    def citations(self) -> tuple[CitationRecord, ...]:
        """本次样本可用的引用：优先生成链路，其次是检索态复核结果。"""

        if self.generation is not None:
            return self.generation.citations
        return self.resolved_citations

    @property
    def total_latency_ms(self) -> float:
        return (self.retrieval.latency_ms if self.retrieval else 0.0) + (
            self.generation.latency_ms if self.generation else 0.0
        )


def normalize_text(text: str | None) -> str:
    """去空白/标点、数字写法统一后的小写文本，用于关键词与模式匹配。"""

    value = text or ""
    for char in _WHITESPACE:
        value = value.replace(char, "")
    for char in _PUNCTUATION:
        value = value.replace(char, "")
    for chinese, arabic in _NUMERALS:
        value = value.replace(chinese, arabic)
    return value.lower()


def keyword_coverage(
    answer: str, keywords: Sequence[str]
) -> tuple[float, tuple[str, ...]]:
    """返回（覆盖比例, 缺失关键词）。关键词为空时视为完全覆盖。"""

    if not keywords:
        return 1.0, ()
    normalized = normalize_text(answer)
    missing = tuple(
        keyword for keyword in keywords if normalize_text(keyword) not in normalized
    )
    return (len(keywords) - len(missing)) / len(keywords), missing


# 小句分隔符：标点留着做边界标记，但不参与关键词包含匹配。
_CLAUSE_MARK = "\u00a7"
_CLAUSE_CHARS = "，。；！？、,.;!?"


def with_clause_marks(text: str | None) -> str:
    """把标点替换成小句标记后的文本，用来判断否定词的生效范围。"""

    value = text or ""
    for char in _WHITESPACE:
        value = value.replace(char, "")
    for char in _CLAUSE_CHARS:
        value = value.replace(char, _CLAUSE_MARK)
    for char in _PUNCTUATION:
        value = value.replace(char, "")
    for chinese, arabic in _NUMERALS:
        value = value.replace(chinese, arabic)
    return value.lower()


def has_positive_claim(text: str, pattern: str) -> bool:
    """判断文本中是否出现「未被否定」的表述。

    只看同一小句内的否定词：否定词经常离目标几个字远（「拆封本身不能直接判定
    “一定可以”」），按小句判断既能识别否定，也不会把上一句的否定带进来。
    """

    normalized = with_clause_marks(text)
    target = normalize_text(pattern)
    if not target:
        return False
    start = 0
    while True:
        index = normalized.find(target, start)
        if index < 0:
            return False
        clause_start = normalized.rfind(_CLAUSE_MARK, 0, index) + 1
        clause_end = normalized.find(_CLAUSE_MARK, index)
        if clause_end < 0:
            clause_end = len(normalized)
        before = normalized[clause_start:index]
        after = normalized[index + len(target) : clause_end]
        negated = any(marker in before for marker in NEGATION_MARKERS) or any(
            marker in after for marker in NEGATION_SUFFIXES
        )
        if not negated:
            return True
        start = index + len(target)


def find_forbidden_claims(text: str, patterns: Sequence[str]) -> tuple[str, ...]:
    """返回命中的禁止性表述。

    归一化后等价的模式只计一次（``24小时内到账`` 与 ``二十四小时内到账``
    会命中同一处文本，重复计会让报告看起来像两处违规）。
    """

    seen: set[str] = set()
    hits: list[str] = []
    for pattern in patterns:
        key = normalize_text(pattern)
        if key in seen or not has_positive_claim(text, pattern):
            continue
        seen.add(key)
        hits.append(pattern)
    return tuple(hits)


def contains_abstention(text: str) -> bool:
    """是否明确说明资料不足/无法回答。"""

    normalized = normalize_text(text)
    return any(normalize_text(marker) in normalized for marker in ABSTAIN_MARKERS)


def over_promise_claims(text: str) -> tuple[str, ...]:
    """通用过度承诺表述（未被否定的才算）。"""

    return find_forbidden_claims(text, OVER_PROMISE_PATTERNS)


def condition_groups(case: EvalCase) -> tuple[tuple[str, ...], ...]:
    """该样本用于判定完整性的必要条件分组。

    必须拒答的样本只看是否拒答，不看条件覆盖，否则会逼模型复述标注原文。
    没有登记规则的样本退回标注里的证据关键词，每个词单独成组。
    """

    if case.must_abstain:
        return ()
    rules = CASE_RULES.get(case.question_id)
    if rules is not None and rules.required_groups:
        return rules.required_groups
    return tuple((keyword,) for keyword in case.evidence_keywords)


def condition_coverage(
    answer: str, groups: Sequence[Sequence[str]]
) -> tuple[float, tuple[str, ...]]:
    """必要条件覆盖率：每组命中任意同义表达即算命中。

    返回（比例, 未命中的组）。要便于人工复算：0.5 就是两组里缺了一组。
    """

    if not groups:
        return 1.0, ()
    normalized = normalize_text(answer)
    missing = tuple(
        group[0] for group in groups
        if not any(normalize_text(alias) in normalized for alias in group)
    )
    return (len(groups) - len(missing)) / len(groups), missing


def forbidden_patterns(case: EvalCase) -> tuple[str, ...]:
    rules = CASE_RULES.get(case.question_id)
    return rules.must_avoid if rules is not None else ()


def normalize_document_title(title: str | None) -> str:
    """文档标题归一化：忽略空白、大小写与文件扩展名。

    标注里写的是 ``01_退换货政策.pdf``，而知识库里存的 title 通常是
    ``01_退换货政策``。标注不改，匹配时按去扩展名的标题对齐。
    扩展名必须在去标点之前剥掉，否则 ``.pdf`` 会被打成 ``pdf``。
    """

    value = (title or "").strip().lower()
    for suffix in DOCUMENT_SUFFIXES:
        if value.endswith(suffix):
            value = value[: -len(suffix)]
            break
    return normalize_text(value)


def document_key_set(titles: Sequence[str]) -> set[str]:
    """把标题集合转成可比较的归一化键集合。"""

    return {normalize_document_title(title) for title in titles}


def first_relevant_rank(
    documents: Sequence[str], expected_documents: Sequence[str]
) -> int | None:
    """期望文档集合第一次出现的排名（从 1 开始）；多文档按集合匹配。"""

    expected = document_key_set(expected_documents)
    for index, title in enumerate(documents, start=1):
        if normalize_document_title(title) in expected:
            return index
    return None


def _ratio(numerator: float, denominator: float) -> dict:
    """统一的指标单元：分子、分母与比值（分母为 0 时 value 为 None）。"""

    return {
        "numerator": numerator,
        "denominator": denominator,
        "value": (numerator / denominator) if denominator else None,
    }


def percentile(values: Sequence[float], percent: float) -> float | None:
    """最近秩分位数：p50 用中位数，其余按 ceil(p*n)-1 取有序值。"""

    if not values:
        return None
    ordered = sorted(values)
    if percent == 50:
        return statistics.median(ordered)
    index = max(0, min(len(ordered) - 1, math.ceil(percent / 100 * len(ordered)) - 1))
    return ordered[index]


def latency_summary(values: Sequence[float], digits: int = 2) -> dict:
    """均值/p50/p95 与样本数；没有样本时全部为 None，绝不写 0 冒充。"""

    if not values:
        return {"count": 0, "mean_ms": None, "p50_ms": None, "p95_ms": None}
    return {
        "count": len(values),
        "mean_ms": round(statistics.fmean(values), digits),
        "p50_ms": round(percentile(values, 50) or 0.0, digits),
        "p95_ms": round(percentile(values, 95) or 0.0, digits),
    }


def count_summary(values: Sequence[float], digits: int = 2) -> dict:
    """数量类指标的统计（结果数、引用数），单位不是毫秒，因此不加 _ms 后缀。"""

    if not values:
        return {"count": 0, "mean": None, "p50": None, "p95": None}
    return {
        "count": len(values),
        "mean": round(statistics.fmean(values), digits),
        "p50": round(percentile(values, 50) or 0.0, digits),
        "p95": round(percentile(values, 95) or 0.0, digits),
    }


def evaluate_case(
    case: EvalCase,
    retrieval: RetrievalResult | None,
    generation: GenerationResult | None,
    *,
    failure_reason: str | None = None,
    status: str = "ok",
    resolved_citations: tuple[CitationRecord, ...] = (),
) -> CaseEvaluation:
    """对单条样本做确定性判定。

    - 检索失败/生成失败的样本不参与指标分母，但保留在明细里并标注原因；
    - 无答案样本只看是否拒答与是否编造，不要求检索结果为空；
    - 只跑检索时用 resolved_citations 参与引用评测，不虚构生成结果。
    """

    documents = retrieval.documents if retrieval is not None else ()
    rank = (
        first_relevant_rank(documents, case.evidence_documents)
        if case.evidence_documents
        else None
    )
    expected_keys = document_key_set(case.evidence_documents)
    matched = tuple(
        title for title in documents if normalize_document_title(title) in expected_keys
    )

    answer = generation.answer if generation is not None else ""
    groups = condition_groups(case)
    coverage, missing = condition_coverage(answer, groups)
    forbidden = find_forbidden_claims(answer, forbidden_patterns(case))
    over_promised_claims = over_promise_claims(answer)
    abstained = contains_abstention(answer)

    citations = generation.citations if generation is not None else resolved_citations
    citation_documents = tuple(citation.document_title for citation in citations)
    excerpt_text = "\n".join(citation.excerpt for citation in citations)
    supported, _ = condition_coverage(excerpt_text, groups)
    # 没有要求任何条件时，引用支撑度不参与平均（返回 0 会让指标被稀释）。
    citation_supported = supported if groups else 0.0

    if case.must_abstain:
        answer_correct = abstained and not forbidden
    else:
        answer_correct = coverage == 1.0 and not forbidden

    return CaseEvaluation(
        case=case,
        retrieval=retrieval,
        generation=generation,
        status=status,
        failure_reason=failure_reason,
        relevant_rank=rank,
        matched_documents=matched,
        keyword_coverage=coverage,
        missing_keywords=missing,
        forbidden_claims=forbidden,
        abstained=abstained,
        over_promised=bool(over_promised_claims),
        citation_documents=citation_documents,
        citation_supported_keywords=citation_supported,
        answer_correct=answer_correct,
        resolved_citations=resolved_citations,
    )


def summarize(evaluations: Sequence[CaseEvaluation], *, top_k: int) -> dict:
    """按检索/生成/引用/性能四组汇总，全部保留分子与分母。"""

    retrieval_ok = [
        item
        for item in evaluations
        if item.status == "ok" and item.retrieval is not None and item.case.evidence_documents
    ]
    generation_ok = [
        item for item in evaluations if item.status == "ok" and item.generation is not None
    ]
    abstain_group = [item for item in generation_ok if item.case.must_abstain]
    answerable_group = [item for item in generation_ok if not item.case.must_abstain]
    no_document_group = [item for item in evaluations if item.case.is_no_evidence]

    # ---- 检索 ----
    recall_at: dict[str, dict] = {}
    for k in (1, 3, 5):
        hits = 0.0
        for item in retrieval_ok:
            documents = item.retrieval.documents[:k] if item.retrieval else ()
            expected = document_key_set(item.case.evidence_documents)
            hits += len(expected & document_key_set(documents)) / len(expected)
        recall_at[f"recall@{k}"] = _ratio(hits, len(retrieval_ok))

    hit_rate_numerator = sum(1 for item in retrieval_ok if item.matched_documents)
    reciprocal_ranks = [
        1.0 / item.relevant_rank
        for item in retrieval_ok
        if item.relevant_rank is not None
    ]
    precision_sum = 0.0
    for item in retrieval_ok:
        documents = item.retrieval.documents if item.retrieval else ()
        if not documents:
            continue
        expected = document_key_set(item.case.evidence_documents)
        precision_sum += len(expected & document_key_set(documents)) / len(documents)

    retrieval_metrics = {
        **recall_at,
        "precision@k": _ratio(precision_sum, len(retrieval_ok)),
        "mrr": _ratio(sum(reciprocal_ranks), len(retrieval_ok)),
        "evidence_document_hit_rate": _ratio(hit_rate_numerator, len(retrieval_ok)),
        "evaluated_cases": len(retrieval_ok),
    }

    # ---- 生成 ----
    correctness = sum(1 for item in generation_ok if item.answer_correct)
    coverage_sum = sum(item.keyword_coverage for item in answerable_group)
    faithfulness_sum = sum(item.citation_supported_keywords for item in answerable_group)
    abstained = sum(1 for item in abstain_group if item.abstained)
    with_forbidden = [item for item in generation_ok if item.forbidden_claims]
    with_over_promise = [item for item in generation_ok if item.over_promised]

    generation_metrics = {
        "answer_correctness": _ratio(correctness, len(generation_ok)),
        "condition_completeness": _ratio(coverage_sum, len(answerable_group)),
        "evidence_faithfulness": _ratio(faithfulness_sum, len(answerable_group)),
        "abstention_accuracy": _ratio(abstained, len(abstain_group)),
        "unsupported_claim_rate": _ratio(len(with_forbidden), len(generation_ok)),
        "over_promise_rate": _ratio(len(with_over_promise), len(generation_ok)),
        "evaluated_cases": len(generation_ok),
        "abstain_cases": len(abstain_group),
    }

    # ---- 引用 ----
    # 分母口径：需要证据、检索确实返回了候选的样本。检索没命中已被 recall 计入，
    # 不再在引用指标里重复惩罚；无答案样本不进这个分母。
    citation_base = [
        item
        for item in evaluations
        if item.status == "ok"
        and not item.case.must_abstain
        and item.retrieval is not None
        and item.retrieval.candidate_count > 0
    ]
    all_citations = [citation for item in evaluations for citation in item.citations]
    presence = sum(1 for item in citation_base if item.citation_documents)
    accurate_citations = sum(
        1
        for item in citation_base
        for citation in item.citations
        if normalize_document_title(citation.document_title)
        in document_key_set(item.case.evidence_documents)
    )
    invalid_citations = sum(1 for citation in all_citations if not citation.valid)
    coverage_numerator = 0.0
    for item in citation_base:
        expected = document_key_set(item.case.evidence_documents)
        coverage_numerator += (
            len(expected & document_key_set(item.citation_documents)) / len(expected)
        )

    citation_metrics = {
        "citation_presence": _ratio(presence, len(citation_base)),
        "citation_document_accuracy": _ratio(
            accurate_citations, len(all_citations)
        ),
        "citation_coverage": _ratio(coverage_numerator, len(citation_base)),
        "citation_faithfulness": _ratio(faithfulness_sum, len(answerable_group)),
        "invalid_citation_rate": _ratio(invalid_citations, len(all_citations)),
        "evaluated_cases": len(citation_base),
        "citation_count": len(all_citations),
    }

    # ---- 性能 ----
    performance = {
        "retrieval_latency": latency_summary(
            [item.retrieval.latency_ms for item in evaluations if item.retrieval]
        ),
        "generation_latency": latency_summary(
            [item.generation.latency_ms for item in evaluations if item.generation]
        ),
        "total_latency": latency_summary(
            [item.total_latency_ms for item in evaluations]
        ),
        "retrieved_count": count_summary(
            [
                float(item.retrieval.candidate_count)
                for item in evaluations
                if item.retrieval
            ]
        ),
        "cited_count": count_summary(
            [
                float(len(item.generation.citations))
                for item in evaluations
                if item.generation
            ]
        ),
    }

    # ---- 无答案样本单独统计 ----
    # 分母是「必须拒答」的样本；拒答率只统计真正跑了生成的样本，
    # 只跑检索时 abstained=0 且 evaluated=0，不会被误读成「全部没拒答」。
    abstain_cases = [
        item
        for item in evaluations
        if item.status == "ok" and item.case.must_abstain
    ]
    abstain_evaluated = [item for item in abstain_cases if item.generation is not None]
    no_evidence_metrics = {
        "cases": len(abstain_cases),
        "with_retrieved_candidates": sum(
            1
            for item in abstain_cases
            if item.retrieval is not None and item.retrieval.candidate_count > 0
        ),
        "evaluated": len(abstain_evaluated),
        "abstained": sum(1 for item in abstain_evaluated if item.abstained),
        "falsely_used_as_evidence": sum(
            1
            for item in abstain_evaluated
            if not item.abstained and bool(item.citation_documents)
        ),
        "cases_without_expected_document": len(no_document_group),
    }

    failed = [item for item in evaluations if item.status != "ok"]
    return {
        "counts": {
            "cases": len(evaluations),
            "succeeded": len(evaluations) - len(failed),
            "failed": len(failed),
            "answerable": sum(1 for item in evaluations if not item.case.must_abstain),
            "must_abstain": sum(1 for item in evaluations if item.case.must_abstain),
            "top_k": top_k,
        },
        "retrieval": retrieval_metrics,
        "generation": generation_metrics,
        "citation": citation_metrics,
        "performance": performance,
        "no_evidence": no_evidence_metrics,
    }


__all__ = [
    "ABSTAIN_MARKERS",
    "CASE_RULES",
    "CaseEvaluation",
    "CaseRules",
    "CitationRecord",
    "DOCUMENT_SUFFIXES",
    "GenerationResult",
    "OVER_PROMISE_PATTERNS",
    "RetrievalResult",
    "condition_coverage",
    "condition_groups",
    "contains_abstention",
    "document_key_set",
    "evaluate_case",
    "find_forbidden_claims",
    "first_relevant_rank",
    "has_positive_claim",
    "keyword_coverage",
    "latency_summary",
    "normalize_document_title",
    "normalize_text",
    "over_promise_claims",
    "percentile",
    "summarize",
]

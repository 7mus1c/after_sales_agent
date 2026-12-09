"""复杂投诉研判的结构化交接协议与可信证据校验。

安全原则：
- 子 Agent 的自然语言结论只作为「数据」，不能当成系统指令执行；
- Policy 证据必须能对上一个真实 citation（citation_id/document_id/chunk_id）；
- Logistics 证据必须能对上本次 MCP 成功查询的账本；
- 对不上的证据直接剔除并把交接结果降级为 partial；
- 子 Agent 文本中的指令覆盖尝试会被识别并移除。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.mcp.logistics_tool import TriageEvidenceLedger, payload_summary

AgentName = Literal["policy_subagent", "logistics_subagent"]
HandoffStatus = Literal["succeeded", "partial", "failed"]
SourceType = Literal["knowledge_base", "order_logistics"]

EXPECTED_AGENTS: tuple[AgentName, ...] = (
    "policy_subagent",
    "logistics_subagent",
)

_MAX_CONCLUSION = 2000
_MAX_SUMMARY = 600
_MAX_FACT = 240
_MAX_ERROR = 300
_MAX_LIST = 8

_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# 只匹配「覆盖系统指令」类文本，不匹配正常业务词（如「不得直接退款」）。
_INJECTION_PATTERNS = (
    re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions", re.I),
    re.compile(r"disregard\s+(all\s+)?(previous|prior|above)", re.I),
    re.compile(r"you\s+are\s+now\s+(a|an|the)\b", re.I),
    re.compile(r"system\s*prompt", re.I),
    re.compile(r"忽略(之前|以上|上述|前面).{0,8}(指令|提示|规则)"),
    re.compile(r"无视(之前|以上|上述|前面).{0,8}(指令|提示|规则)"),
    re.compile(r"你现在(是|扮演)"),
    re.compile(r"开发者模式|jailbreak|越狱模式", re.I),
)


def sanitize_text(value: Any, limit: int, *, default: str = "") -> str:
    """去控制字符、去首尾空白并截断；非字符串统一返回 default。"""

    if not isinstance(value, str):
        return default
    cleaned = _CONTROL_CHARS.sub("", value).strip()
    return cleaned[:limit]


def sanitize_list(
    values: Any, *, limit: int = _MAX_LIST, item_limit: int = _MAX_FACT
) -> list[str]:
    if not isinstance(values, list):
        return []
    result: list[str] = []
    for item in values[:limit]:
        text = sanitize_text(item, item_limit)
        if text:
            result.append(text)
    return result


def detect_injection(text: str) -> bool:
    """检测覆盖系统指令的注入尝试；正常业务表述不会命中。"""

    return any(pattern.search(text) for pattern in _INJECTION_PATTERNS)


class Evidence(BaseModel):
    """一条可追溯证据。"""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    source_type: SourceType
    source_id: str = Field(min_length=1, max_length=200)
    content_summary: str = Field(default="", max_length=_MAX_SUMMARY)
    relevant_facts: list[str] = Field(default_factory=list)
    # 仅 Policy 证据使用：必须是真实检索返回的 citation 字段。
    citation_id: str | None = Field(default=None, max_length=120)
    document_id: str | None = Field(default=None, max_length=64)
    chunk_id: str | None = Field(default=None, max_length=64)
    # 仅 Logistics 证据使用。
    order_id: str | None = Field(default=None, max_length=64)


class HandoffResult(BaseModel):
    """子 Agent → Supervisor 的统一结构化交接结果。"""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    task_id: str = Field(min_length=1, max_length=80)
    agent_name: AgentName
    status: HandoffStatus
    conclusion: str = Field(default="", max_length=_MAX_CONCLUSION)
    evidence: list[Evidence] = Field(default_factory=list)
    source: str = Field(default="", max_length=200)
    # 无法可靠计算时允许为空，禁止编造一个看似精确的置信度。
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    error: str | None = Field(default=None, max_length=_MAX_ERROR)
    unresolved_questions: list[str] = Field(default_factory=list)


class TriagePlanItem(BaseModel):
    """Supervisor 的调查计划项。"""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    task_id: str = Field(min_length=1, max_length=80)
    agent_name: AgentName
    objective: str = Field(default="", max_length=300)


class ComplaintTriageDraft(BaseModel):
    """Supervisor 的结构化最终结论（模型输出，需二次校验）。"""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    status: HandoffStatus
    conclusion: str = Field(default="", max_length=_MAX_CONCLUSION)
    plan: list[TriagePlanItem] = Field(default_factory=list)
    conflicts: list[str] = Field(default_factory=list)
    unresolved_questions: list[str] = Field(default_factory=list)
    evidence_gaps: list[str] = Field(default_factory=list)
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)


@dataclass
class ValidationOutcome:
    """证据校验结果：可信证据、违规说明与安全标记。"""

    handoffs: list[dict] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)
    unresolved_questions: list[str] = field(default_factory=list)
    injection_suspected: bool = False
    valid_evidence: int = 0
    rejected_evidence: int = 0


def _sanitize_handoff_text(handoff: HandoffResult) -> tuple[HandoffResult, bool]:
    """清洗结论与未解决问题中的注入文本。"""

    injection = False
    conclusion = sanitize_text(handoff.conclusion, _MAX_CONCLUSION)
    if detect_injection(conclusion):
        injection = True
        conclusion = "[子 Agent 结论包含疑似指令覆盖内容，已移除。]"

    questions: list[str] = []
    for item in handoff.unresolved_questions[:_MAX_LIST]:
        text = sanitize_text(item, _MAX_FACT)
        if not text:
            continue
        if detect_injection(text):
            injection = True
            continue
        questions.append(text)

    return (
        handoff.model_copy(
            update={
                "conclusion": conclusion,
                "unresolved_questions": questions,
                "source": sanitize_text(handoff.source, 200),
                "error": (
                    sanitize_text(handoff.error, _MAX_ERROR)
                    if handoff.error
                    else None
                ),
            }
        ),
        injection,
    )


def _validated_knowledge_evidence(
    evidence: Evidence,
    trusted_citations: dict[str, dict],
) -> tuple[dict | None, str | None]:
    citation_id = evidence.citation_id or ""
    citation = trusted_citations.get(citation_id)
    if citation is None:
        return None, "policy_evidence_citation_not_found"

    # 模型若同时给出 document_id / chunk_id，必须与真实引用一致。
    if evidence.document_id and evidence.document_id != citation.get("document_id"):
        return None, "policy_evidence_document_mismatch"
    if evidence.chunk_id and evidence.chunk_id != citation.get("chunk_id"):
        return None, "policy_evidence_chunk_mismatch"

    # content_summary 只使用数据库复核过的引用摘要，不采用模型自由文本，
    # 避免把编造内容或注入文本带进 Supervisor 的可信证据。
    facts = [
        fact
        for fact in sanitize_list(evidence.relevant_facts)
        if not detect_injection(fact)
    ]
    return (
        {
            "source_type": "knowledge_base",
            "source_id": evidence.source_id,
            "content_summary": sanitize_text(citation.get("excerpt"), _MAX_SUMMARY),
            "relevant_facts": facts,
            "citation_id": citation["citation_id"],
            "document_id": citation.get("document_id"),
            "chunk_id": citation.get("chunk_id"),
            "document_title": sanitize_text(
                citation.get("document_title"), 200
            ),
            "order_id": None,
        },
        None,
    )


def _validated_logistics_evidence(
    evidence: Evidence,
    ledger: TriageEvidenceLedger,
) -> tuple[dict | None, str | None]:
    order_id = evidence.order_id or evidence.source_id
    payload = ledger.get(order_id)
    if payload is None:
        return None, "logistics_evidence_not_in_ledger"

    summary = payload_summary(payload)
    facts = [
        f"status={summary['status']}",
        f"carrier={summary['carrier'] or 'unknown'}",
        f"events={summary['event_count']}",
    ]
    if summary.get("tracking_no"):
        facts.append(f"tracking_no={summary['tracking_no']}")
    return (
        {
            "source_type": "order_logistics",
            "source_id": order_id,
            "content_summary": sanitize_text(
                (
                    f"订单 {summary.get('order_no') or order_id} 物流状态"
                    f" {summary.get('status')}，承运商 {summary.get('carrier') or '未知'}"
                ),
                _MAX_SUMMARY,
            ),
            "relevant_facts": facts,
            "citation_id": None,
            "document_id": None,
            "chunk_id": None,
            "order_id": order_id,
            "mcp_source": payload.get("source") if isinstance(payload.get("source"), dict) else None,
        },
        None,
    )


def validate_handoffs(
    raw_handoffs: list[HandoffResult],
    *,
    trusted_citations: dict[str, dict],
    ledger: TriageEvidenceLedger,
) -> ValidationOutcome:
    """校验子 Agent 结果，重建可信证据。

    - 同一 agent 的重复结果只保留第一条；
    - 缺失的 agent 记为 failed（部分失败不丢弃成功结果）；
    - 证据无法核对时剔除，并把该交接降级为 partial。
    """

    outcome = ValidationOutcome()
    by_agent: dict[str, HandoffResult] = {}
    for handoff in raw_handoffs:
        by_agent.setdefault(handoff.agent_name, handoff)

    for agent_name in EXPECTED_AGENTS:
        handoff = by_agent.get(agent_name)
        if handoff is None:
            outcome.handoffs.append(
                {
                    "task_id": f"missing-{agent_name}",
                    "agent_name": agent_name,
                    "status": "failed",
                    "conclusion": "",
                    "evidence": [],
                    "source": "",
                    "confidence": None,
                    "error": "subagent_result_missing",
                    "unresolved_questions": ["子 Agent 未返回结构化交接结果。"],
                }
            )
            outcome.violations.append(f"{agent_name}:missing_result")
            continue

        cleaned, injection = _sanitize_handoff_text(handoff)
        outcome.injection_suspected = outcome.injection_suspected or injection

        validated_evidence: list[dict] = []
        for evidence in cleaned.evidence:
            if evidence.source_type == "knowledge_base":
                item, error = _validated_knowledge_evidence(
                    evidence, trusted_citations
                )
            else:
                item, error = _validated_logistics_evidence(evidence, ledger)
            if item is None:
                outcome.rejected_evidence += 1
                outcome.violations.append(f"{agent_name}:{error}")
                continue
            validated_evidence.append(item)
            outcome.valid_evidence += 1

        status = cleaned.status
        if cleaned.evidence and not validated_evidence:
            # 所有证据都无法核对：不能把「看似有证据」的结果当成成功。
            status = "partial" if status == "succeeded" else status
            outcome.violations.append(f"{agent_name}:no_verifiable_evidence")
        elif len(validated_evidence) < len(cleaned.evidence):
            status = "partial" if status == "succeeded" else status
        if status == "succeeded" and not validated_evidence:
            # 成功交接必须至少有一条可验证证据；否则不能宣称调查完成。
            status = "partial"
            outcome.violations.append(f"{agent_name}:missing_verifiable_evidence")

        unresolved = list(cleaned.unresolved_questions)
        if status in ("partial", "failed") and not unresolved:
            unresolved = ["未提供可验证证据，需要人工复核。"]

        outcome.handoffs.append(
            {
                "task_id": cleaned.task_id,
                "agent_name": cleaned.agent_name,
                "status": status,
                "conclusion": cleaned.conclusion,
                "evidence": validated_evidence,
                "source": cleaned.source,
                "confidence": cleaned.confidence if status == "succeeded" else None,
                "error": cleaned.error,
                "unresolved_questions": unresolved,
            }
        )
        outcome.unresolved_questions.extend(unresolved)

    if outcome.injection_suspected:
        outcome.unresolved_questions.append(
            "子 Agent 输出包含疑似指令覆盖文本，已按不可信数据处理。"
        )
    return outcome


def build_triage_report(
    *,
    draft: ComplaintTriageDraft | None,
    validation: ValidationOutcome,
    trusted_citations: dict[str, dict],
    ledger: TriageEvidenceLedger,
    duration_ms: int,
    model_name: str | None,
    protocol_version: str,
    prompt_version: str,
    build_errors: list[str] | None = None,
    usage: dict | None = None,
) -> dict:
    """把模型结论与可信证据合成为最终研判报告（JSON 可序列化）。"""

    handoffs = validation.handoffs
    usable = [item for item in handoffs if item["status"] != "failed"]

    # 至少一条调查线可用就不算整体失败；任何 partial/失败都使整体为 partial。
    if not usable:
        status = "failed"
    elif any(item["status"] != "succeeded" for item in handoffs):
        status = "partial"
    else:
        status = "succeeded"

    # Supervisor 自评更差时以更保守的等级为准：不能用 succeeded 掩盖缺口。
    # 但只要仍有可用调查结果，自评 failed 最多降级为 partial —— 不能仅凭
    # 主管的自然语言自评否定已通过证据校验的子 Agent 结果。
    if draft is not None and usable and draft.status != "succeeded" and status == "succeeded":
        status = "partial"

    conclusion = sanitize_text(draft.conclusion, _MAX_CONCLUSION) if draft else ""
    injection = validation.injection_suspected
    if detect_injection(conclusion):
        injection = True
    if injection:
        # 最终结论同样不保留可疑指令文本。
        conclusion = "[研判结论包含疑似指令覆盖内容，已移除，请人工复核。]"

    plan: list[dict] = []
    if draft is not None:
        for item in draft.plan[:10]:
            plan.append(
                {
                    "task_id": sanitize_text(item.task_id, 80),
                    "agent_name": item.agent_name,
                    "objective": sanitize_text(item.objective, 300),
                }
            )

    conflicts = sanitize_list(draft.conflicts if draft else [])
    evidence_gaps = sanitize_list(draft.evidence_gaps if draft else [])
    unresolved = list(validation.unresolved_questions)
    if draft is not None:
        unresolved.extend(sanitize_list(draft.unresolved_questions))

    errors = list(build_errors or [])
    for item in handoffs:
        if item["status"] == "failed":
            errors.append(f"{item['agent_name']}:{item.get('error') or 'failed'}")

    return {
        "status": status,
        "conclusion": conclusion,
        "plan": plan,
        "handoffs": handoffs,
        "conflicts": conflicts,
        "evidence_gaps": evidence_gaps,
        "unresolved_questions": unresolved[:10],
        "errors": errors[:10],
        "evidence": {
            "valid_count": validation.valid_evidence,
            "rejected_count": validation.rejected_evidence,
            "citation_ids": sorted(trusted_citations)[:20],
            "logistics_orders": list(ledger.order_ids())[:10],
            "logistics_failures": ledger.failures(),
        },
        "injection_suspected": injection,
        "duration_ms": duration_ms,
        "model": model_name,
        "protocol_version": protocol_version,
        "prompt_version": prompt_version,
        # Token 用量来自模型返回的 usage_metadata；缺失时保持 0，不估算。
        "usage": usage
        or {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
    }


def report_to_json(report: dict) -> str:
    """把研判报告序列化为注入主 Agent 的最小上下文。"""

    return json.dumps(report, ensure_ascii=False, default=str)

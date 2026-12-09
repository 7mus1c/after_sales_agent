"""8.18 LangSmith 调用树与隐私脱敏测试。

测试使用 LangSmith 官方能力捕获真实调用树，不依赖网络：
- 本地 RunTree（enabled="local"）验证父子关系；
- 带 ``anonymizer`` 的 Client 记录 ``_create_run`` / ``_update_run`` 载荷，
  用于证明敏感数据在真正上传之前已被白名单脱敏。
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from typing import Any
from uuid import uuid4

import langsmith as ls
import pytest
from langsmith import client as ls_client_module
from langchain_core.messages import AIMessage
from langsmith.run_trees import RunTree

from app.agents.complaint_triage.supervisor import run_complaint_triage
from app.agents.ticket_agent.application import run_ticket_agent
from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.core.trace_privacy import (
    REDACTED_ERROR,
    TASK_ID_HMAC_ENV,
    PrivacyClient,
    sanitize_trace_payload,
)
from app.mcp import logistics_tool
from tests.agents.ticket_agent.conftest import FakeChatModel
from tests.test_chapter18_complaint_triage import (
    ScriptedModel,
    _draft_call,
    _structured_handoff,
    _task_call,
)

COMPLEX_MESSAGE = "商品破损，已经投诉三次，一直没人处理，我要维权"
SIMPLE_MESSAGE = "退货政策是什么"

# 合成敏感数据：只用于验证它们不会出现在上传载荷中。
SENSITIVE_NAME = "张三丰合成"
SENSITIVE_PHONE = "13800001111"
SENSITIVE_ADDRESS = "上海市徐汇区合成路 88 号 6 单元 601"
SENSITIVE_ORDER_NO = "SO-TRACE-SECRET-9527"
SENSITIVE_TOKEN = "Bearer sk-live-SYNTHETIC-SECRET-0001"
SENSITIVE_API_KEY = "sk-live-SYNTHETICAPIKEY0001"
SENSITIVE_MCP_TEXT = "已签收，签收人张三丰合成，电话 13800001111，地址上海市徐汇区合成路 88 号"

# 独立 HMAC 密钥只存在于测试进程；上传载荷里一旦出现即为泄漏。
HMAC_KEY = "synthetic-hmac-key-only-for-tests-0001"
HMAC_KEY_OTHER = "another-synthetic-hmac-key-only-for-tests-0002"

FORBIDDEN_MARKERS = (
    HMAC_KEY,
    HMAC_KEY_OTHER,
    SENSITIVE_NAME,
    SENSITIVE_PHONE,
    SENSITIVE_ADDRESS,
    SENSITIVE_ORDER_NO,
    SENSITIVE_API_KEY,
    "sk-live-synthetic",
    "authorization",
    "bearer sk-",
    "已签收",
    "签收人",
)


@pytest.fixture(autouse=True)
def trace_upload_recorder(monkeypatch: pytest.MonkeyPatch):
    """捕获真正发往 LangSmith 的载荷，同时禁止任何网络请求。

    记录的是 ``Client._create_run`` / ``_update_run`` 的入参：它已经过 SDK
    的匿名化阶段，是压缩上传前的最终数据，因此可以证明「发送前已脱敏」。
    """

    monkeypatch.setenv(TASK_ID_HMAC_ENV, HMAC_KEY)
    client = PrivacyClient(
        api_key="test-key",
        api_url="http://127.0.0.1:9",
        anonymizer=sanitize_trace_payload,
        info={},
    )
    uploaded: list[dict] = []

    def record(self, run_create, **kwargs):  # noqa: ANN001 - SDK 内部签名
        uploaded.append(copy.deepcopy(run_create))

    # Client 使用 __slots__，只能在类级别替换发送入口；匿名化在更早的
    # _run_transform 中完成，因此这里拿到的就是即将发送的最终载荷。
    monkeypatch.setattr(ls.Client, "_create_run", record)
    monkeypatch.setattr(ls.Client, "_update_run", record)
    # 全局 Client 会被 LangChainTracer / RunTree 通过 get_cached_client 复用，
    # 因此模型、工具、子 Agent 的 Run 同样走脱敏 Client。
    ls.configure(client=client, enabled=True)
    try:
        yield uploaded
    finally:
        ls.configure(client=None, enabled=None)


def _assert_no_sensitive(payload, context: str) -> None:
    text = json.dumps(payload, ensure_ascii=False, default=str).lower()
    for marker in FORBIDDEN_MARKERS:
        assert marker.lower() not in text, f"{context} 泄漏敏感数据：{marker}"


def _uploaded_by_name(uploaded: list[dict], name: str) -> list[dict]:
    return [payload for payload in uploaded if payload.get("name") == name]


def _upload_probe(
    uploaded: list[dict],
    payload: dict,
    *,
    name: str = "privacy_probe",
    run_type: str = "chain",
    location: str = "inputs",
    extra: dict | None = None,
    tags: list[str] | None = None,
    dotted_order: str | None = None,
    run_id: Any = None,
    parent_run_id: Any = None,
    expected_name: str | None = None,
) -> dict:
    """走完整 SDK create_run → anonymizer → 上传边界，返回最终载荷。"""

    client = ls.run_trees.get_cached_client()
    run_extra = {} if extra is None else extra
    if location == "metadata":
        run_extra["metadata"] = payload
        payload = {}
    kwargs: dict[str, Any] = {
        "project_name": "test",
        "extra": run_extra,
    }
    if tags is not None:
        kwargs["tags"] = tags
    if dotted_order is not None:
        kwargs["dotted_order"] = dotted_order
    # 传 id / parent_run_id 才能证明 dotted_order 与 Run 身份一致。
    if run_id is not None:
        kwargs["id"] = run_id
    if parent_run_id is not None:
        kwargs["parent_run_id"] = parent_run_id
    client.create_run(name, payload, run_type, **kwargs)
    matches = _uploaded_by_name(uploaded, expected_name or name)
    assert matches, "探针 Run 没有经过上传边界"
    return matches[-1]


def _upload_probe_update(
    uploaded: list[dict],
    *,
    outputs: dict | None = None,
    extra: dict | None = None,
    name: str | None = None,
    run_type: str | None = None,
    tags: list[str] | None = None,
    dotted_order: str | None = None,
    run_id: Any = None,
    parent_run_id: Any = None,
) -> dict:
    """同样覆盖 update_run：它没有经过 _run_transform，单独验证。"""

    client = ls.run_trees.get_cached_client()
    before = len(uploaded)
    kwargs: dict[str, Any] = {
        "outputs": outputs or {"success": True},
        "extra": {} if extra is None else extra,
    }
    for key, value in (
        ("name", name),
        ("run_type", run_type),
        ("tags", tags),
        ("dotted_order", dotted_order),
        ("parent_run_id", parent_run_id),
    ):
        if value is not None:
            kwargs[key] = value
    client.update_run(run_id or uuid4(), **kwargs)
    assert len(uploaded) > before, "探针 update 没有经过上传边界"
    return uploaded[-1]


def _uploaded_metadata(uploaded: list[dict], run_id: Any) -> dict:
    """取某个 Run 在上传边界上的最终 metadata（忽略空的 update 载荷）。"""

    for item in reversed(uploaded):
        if str(item.get("id")) != str(run_id):
            continue
        metadata = (item.get("extra") or {}).get("metadata") or {}
        if metadata:
            return metadata
    pytest.fail(f"Run {run_id} 没有上传任何 metadata")


def _walk(run: RunTree, depth: int = 0) -> list[tuple[int, RunTree]]:
    nodes: list[tuple[int, RunTree]] = [(depth, run)]
    for child in run.child_runs:
        nodes.extend(_walk(child, depth + 1))
    return nodes


def _by_name(run: RunTree, name: str) -> list[RunTree]:
    return [item for _, item in _walk(run) if item.name == name]


def _path_to(run: RunTree, name: str, prefix: list[str] | None = None) -> list[str] | None:
    """返回 root → 目标节点的真实名称链；不存在时返回 None。"""

    path = [*(prefix or []), run.name]
    if run.name == name:
        return path
    for child in run.child_runs:
        found = _path_to(child, name, path)
        if found is not None:
            return found
    return None


def _with_usage(message: AIMessage) -> AIMessage:
    """给模拟模型响应补充 token 用量，用于验证脱敏后诊断信息仍然保留。"""

    message.usage_metadata = {
        "input_tokens": 20,
        "output_tokens": 8,
        "total_tokens": 28,
    }
    return message


def _scripted_models(order_id):
    policy_handoff = _structured_handoff(
        "policy_subagent", [], "知识库不可用，未取得可引用依据。"
    )
    # 真实场景中 task_id 可能由订单号拼成，必须在上传前被假名化。
    policy_handoff.tool_calls[0]["args"]["task_id"] = f"policy-{SENSITIVE_ORDER_NO}"
    logistics_handoff = _structured_handoff(
        "logistics_subagent",
        [
            {
                "source_type": "order_logistics",
                "source_id": str(order_id),
                "order_id": str(order_id),
                "content_summary": "模型编造",
                "relevant_facts": ["编造"],
            }
        ],
        "物流在途。",
    )
    logistics_handoff.tool_calls[0]["args"]["task_id"] = (
        f"logistics-{SENSITIVE_ORDER_NO}"
    )
    policy_model = ScriptedModel(
        responses=[
            _with_usage(
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "search_after_sales_knowledge",
                            "args": {"query": "破损 换货 政策"},
                            "id": "kb-1",
                        }
                    ],
                )
            ),
            _with_usage(policy_handoff),
        ]
    )
    logistics_model = ScriptedModel(
        responses=[
            _with_usage(
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "get_order_logistics",
                            "args": {"order_id": str(order_id)},
                            "id": "mcp-1",
                        }
                    ],
                )
            ),
            _with_usage(logistics_handoff),
        ]
    )
    supervisor_model = ScriptedModel(
        responses=[
            _with_usage(_task_call("t-policy", "policy_subagent", "调查政策")),
            _with_usage(
                _task_call("t-logistics", "logistics_subagent", f"查询 {order_id}")
            ),
            _with_usage(_draft_call(status="partial")),
        ]
    )
    return supervisor_model, policy_model, logistics_model


def _fake_mcp(order_id, *, sensitive: bool = False):
    async def fake_call(**kwargs):
        logistics = {
            "order_id": str(kwargs["order_id"]),
            "order_no": "SO-TRACE-1",
            "carrier": "SF",
            "tracking_no": "SF-TRACE-1",
            "status": "in_transit",
            "raw_status": "shipping",
            "status_recognized": True,
            "events": [],
        }
        if sensitive:
            logistics.update(
                {
                    "order_no": SENSITIVE_ORDER_NO,
                    "tracking_no": SENSITIVE_ORDER_NO,
                    "receiver_name": SENSITIVE_NAME,
                    "receiver_phone": SENSITIVE_PHONE,
                    "receiver_address": SENSITIVE_ADDRESS,
                    "raw_status": SENSITIVE_MCP_TEXT,
                    "events": [
                        {"at": "2026-01-01", "status": "signed", "remark": SENSITIVE_MCP_TEXT}
                    ],
                }
            )
        return {
            "success": True,
            "source": {
                "server": "after-sales-logistics-mcp",
                "tool": "get_order_logistics",
                "order_id": str(kwargs["order_id"]),
            },
            "logistics": logistics,
        }

    return fake_call


def _sensitive_message() -> str:
    return (
        f"客户{SENSITIVE_NAME}，电话 {SENSITIVE_PHONE}，地址 {SENSITIVE_ADDRESS}，"
        f"订单号 {SENSITIVE_ORDER_NO}。已经投诉三次，一直没人处理，我要维权。"
        f"Authorization: {SENSITIVE_TOKEN}；API Key: {SENSITIVE_API_KEY}。"
        f"{SENSITIVE_MCP_TEXT}"
    )


async def _run_full_trace(
    monkeypatch: pytest.MonkeyPatch,
    *,
    message: str = COMPLEX_MESSAGE,
    sensitive_mcp: bool = False,
):
    order_id = uuid4()
    monkeypatch.setattr(
        logistics_tool,
        "call_get_order_logistics",
        _fake_mcp(order_id, sensitive=sensitive_mcp),
    )
    supervisor_model, policy_model, logistics_model = _scripted_models(order_id)

    async def triage_runner(message, context, model=None):
        return await run_complaint_triage(
            message,
            context,
            model=supervisor_model,
            policy_model=policy_model,
            logistics_model=logistics_model,
        )

    graph = build_ticket_agent_graph(
        FakeChatModel(
            [
                _with_usage(
                    AIMessage(content="已受理投诉。")
                )
            ]
        )
    )
    context = TicketAgentContext(
        tenant_id=uuid4(), user_id=uuid4(), run_id=uuid4(), attempt=2
    )
    root = ls.RunTree(
        name="ticket_agent_run", run_type="chain", inputs={}, project_name="test"
    )
    with ls.tracing_context(parent=root, enabled=True):
        state = await run_ticket_agent(
            graph,
            message,
            context,
            triage_runner=triage_runner,
        )
    return root, state


async def test_ticket_agent_trace_is_single_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """一次 Run 只产生一个根 Trace，Supervisor 与原图都是它的子节点。"""

    root, state = await _run_full_trace(monkeypatch)

    assert state["task_status"] == "completed"
    assert [child.name for child in root.child_runs] == ["ticket_agent"]

    ticket_agent = root.child_runs[0]
    child_names = [child.name for child in ticket_agent.child_runs]
    assert "complaint_triage_supervisor" in child_names
    assert "complaint_triage_aggregation" in child_names
    # 原 Ticket Agent 图仍然是同一条 Trace 的子节点，而非另一个根。
    assert any(
        "langgraph" in name.lower() or "ticket" in name.lower()
        for name in child_names
    )


async def test_subagent_trees_are_nested_and_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两个 Subagent 子树挂在同一个 Supervisor 下，工具调用不串线。"""

    root, _ = await _run_full_trace(monkeypatch)

    supervisor = _by_name(root, "complaint_triage_supervisor")
    assert len(supervisor) == 1
    supervisor = supervisor[0]
    policy = _by_name(root, "policy_subagent")
    logistics = _by_name(root, "logistics_subagent")
    assert len(policy) == 1 and len(logistics) == 1

    # 真实父子关系：Deep Agents 通过 task 工具拉起子 Agent，
    # 两个子 Agent 必须处在同一个 Supervisor 子树内。
    policy_path = _path_to(root, "policy_subagent")
    logistics_path = _path_to(root, "logistics_subagent")
    assert policy_path is not None and logistics_path is not None
    assert "complaint_triage_supervisor" in policy_path
    assert "complaint_triage_supervisor" in logistics_path
    assert "task" in policy_path and "task" in logistics_path
    supervisor_index = policy_path.index("complaint_triage_supervisor")
    assert policy_path[: supervisor_index + 1] == logistics_path[
        : supervisor_index + 1
    ]

    # 知识库工具只在 Policy 子树；MCP 物流工具只在 Logistics 子树。
    all_knowledge = _by_name(root, "search_after_sales_knowledge")
    all_mcp = _by_name(root, "get_order_logistics")
    assert all_knowledge
    assert all_mcp
    assert {id(run) for run in all_knowledge} == {
        id(run) for run in _by_name(policy[0], "search_after_sales_knowledge")
    }
    assert {id(run) for run in all_mcp} == {
        id(run) for run in _by_name(logistics[0], "get_order_logistics")
    }

    knowledge_path = _path_to(root, "search_after_sales_knowledge")
    mcp_path = _path_to(root, "get_order_logistics")
    assert knowledge_path is not None and mcp_path is not None
    assert "policy_subagent" in knowledge_path
    assert "logistics_subagent" not in knowledge_path
    assert "logistics_subagent" in mcp_path
    assert "policy_subagent" not in mcp_path


async def test_trace_metadata_identifies_run_attempt_architecture_and_task(
    monkeypatch: pytest.MonkeyPatch,
    trace_upload_recorder: list[dict],
) -> None:
    """上传后的 Metadata 能识别 Run / Attempt / 架构 / 组件 / task_id。"""

    root, _ = await _run_full_trace(monkeypatch)
    ticket_agent = root.child_runs[0]
    supervisor = _by_name(root, "complaint_triage_supervisor")[0]
    aggregation = _by_name(root, "complaint_triage_aggregation")[0]

    ticket_metadata = _uploaded_metadata(trace_upload_recorder, ticket_agent.id)
    supervisor_metadata = _uploaded_metadata(
        trace_upload_recorder, supervisor.id
    )
    aggregation_metadata = _uploaded_metadata(
        trace_upload_recorder, aggregation.id
    )

    assert ticket_metadata["architecture"] == "multi_agent"
    assert ticket_metadata["agent_name"] == "ticket_agent"
    assert ticket_metadata["protocol_version"]
    assert supervisor_metadata["agent_name"] == "complaint_triage_supervisor"
    assert supervisor_metadata["architecture"] == "multi_agent"
    # 直接调用研判时 context 已带 Run/Attempt，Supervisor Metadata 必须可识别。
    assert supervisor_metadata["agent_run_id"]
    assert supervisor_metadata["agent_attempt"] == 2

    task_ids = aggregation_metadata["task_ids"]
    assert len(task_ids) == 2
    # task_id 可能由订单号拼成：上传前已被替换为稳定假名。
    assert all(str(task_id).startswith("task-") for task_id in task_ids)
    assert {
        item["agent_name"] for item in aggregation_metadata["handoffs"]
    } == {"policy_subagent", "logistics_subagent"}

    text = json.dumps(trace_upload_recorder, ensure_ascii=False, default=str).lower()
    for forbidden in ("secret", "password", "api_key", "authorization", "bearer"):
        assert forbidden not in text


async def test_single_agent_trace_has_no_triage_nodes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """普通请求不进入多 Agent：Trace 中不能出现 Supervisor / Subagent。"""

    called: list[str] = []

    async def runner(message, context, model=None):
        called.append(message)
        return {"status": "succeeded"}

    graph = build_ticket_agent_graph(FakeChatModel([AIMessage(content="政策如下。")]))
    root = ls.RunTree(
        name="ticket_agent_run", run_type="chain", inputs={}, project_name="test"
    )
    with ls.tracing_context(parent=root, enabled="local"):
        state = await run_ticket_agent(
            graph,
            SIMPLE_MESSAGE,
            TicketAgentContext(tenant_id=uuid4(), user_id=uuid4()),
            triage_runner=runner,
        )

    assert state["task_status"] == "completed"
    assert called == []
    assert [child.name for child in root.child_runs] == ["ticket_agent"]
    names = [run.name for _, run in _walk(root)]
    assert "complaint_triage_supervisor" not in names
    assert "policy_subagent" not in names
    assert "logistics_subagent" not in names
    assert root.child_runs[0].metadata["architecture"] == "single_agent"


async def test_trace_context_propagates_into_worker_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Worker 形态（asyncio.create_task）下子任务仍归属同一条 Trace。"""

    async def runner(message, context, model=None):
        return {"status": "succeeded", "conclusion": "ok"}

    graph = build_ticket_agent_graph(FakeChatModel([AIMessage(content="已处理。")]))
    root = ls.RunTree(
        name="worker_run", run_type="chain", inputs={}, project_name="test"
    )
    with ls.tracing_context(parent=root, enabled="local"):
        task = asyncio.create_task(
            run_ticket_agent(
                graph,
                COMPLEX_MESSAGE,
                TicketAgentContext(tenant_id=uuid4(), user_id=uuid4()),
                triage_runner=runner,
            )
        )
        state = await task

    assert state["task_status"] == "completed"
    # 子任务没有脱离父上下文另起根 Trace。
    assert [child.name for child in root.child_runs] == ["ticket_agent"]


async def test_triage_failure_keeps_single_trace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """研判失败降级为单 Agent 时，Trace 仍是同一条根树。"""

    async def broken_runner(message, context, model=None):
        raise RuntimeError("supervisor down")

    graph = build_ticket_agent_graph(FakeChatModel([AIMessage(content="人工处理。")]))
    root = ls.RunTree(
        name="ticket_agent_run", run_type="chain", inputs={}, project_name="test"
    )
    with ls.tracing_context(parent=root, enabled="local"):
        state = await run_ticket_agent(
            graph,
            COMPLEX_MESSAGE,
            TicketAgentContext(tenant_id=uuid4(), user_id=uuid4()),
            triage_runner=broken_runner,
        )

    assert state["task_status"] == "completed"
    assert state["complaint_triage_status"] == "failed"
    assert [child.name for child in root.child_runs] == ["ticket_agent"]


async def test_supervisor_metadata_mentions_protocol_and_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """直接调用研判时，Supervisor Trace Metadata 仍带协议与模型版本。"""

    from app.agents.complaint_triage.supervisor import _trace_metadata

    context = TicketAgentContext(
        tenant_id=uuid4(), user_id=uuid4(), run_id=uuid4(), attempt=3
    )
    metadata = _trace_metadata(context, ScriptedModel())
    assert metadata["agent_name"] == "complaint_triage_supervisor"
    assert metadata["architecture"] == "multi_agent"
    assert metadata["agent_run_id"] == str(context.run_id)
    assert metadata["agent_attempt"] == 3
    assert metadata["protocol_version"]
    assert metadata["prompt_version"]


# ---------------------------------------------------------------------------
# 隐私脱敏：整棵调用树 + 上传边界
# ---------------------------------------------------------------------------


async def test_entire_trace_is_redacted_before_upload(
    monkeypatch: pytest.MonkeyPatch,
    trace_upload_recorder: list[dict],
) -> None:
    """所有 Run 的完整上传载荷都不含合成敏感数据，且结构完整。"""

    root, state = await _run_full_trace(
        monkeypatch, message=_sensitive_message(), sensitive_mcp=True
    )
    assert state["task_status"] == "completed"

    uploaded = trace_upload_recorder
    assert uploaded, "没有捕获到任何上传载荷"

    # 脱敏不能导致节点丢失：本地真实调用树中的每个 Run 都要经过上传路径。
    local_runs = [node for _, node in _walk(root) if node.name != "ticket_agent_run"]
    uploaded_ids = {str(item["id"]) for item in uploaded if item.get("id")}
    for node in local_runs:
        assert str(node.id) in uploaded_ids, f"{node.name} 未经过上传脱敏"

    create_payloads = [item for item in uploaded if item.get("name")]
    assert any(item.get("run_type") == "llm" for item in create_payloads)
    assert any(item.get("run_type") == "tool" for item in create_payloads)

    # 先证明本地原始 Trace 确实包含敏感数据（订单号出现在 task_id 与证据里）。
    local_text = json.dumps(
        [
            {"inputs": node.inputs, "outputs": node.outputs, "metadata": node.metadata}
            for _, node in _walk(root)
        ],
        ensure_ascii=False,
        default=str,
    )
    assert SENSITIVE_ORDER_NO in local_text

    # 递归检查上传边界上的完整载荷：inputs / outputs / metadata / error
    # 以及 serialized、events 等所有字段。
    for payload in uploaded:
        assert "serialized" not in payload
        assert "attachments" not in payload
        _assert_no_sensitive(
            payload, f"{payload.get('name')}({payload.get('run_type')})"
        )

    ticket_agent_payloads = [
        item
        for item in uploaded
        if str(item["id"]) == str(root.child_runs[0].id)
    ]
    assert ticket_agent_payloads
    ticket_metadata = next(
        item["extra"]["metadata"]
        for item in ticket_agent_payloads
        if (item.get("extra") or {}).get("metadata", {}).get("architecture")
    )
    assert ticket_metadata["architecture"] == "multi_agent"
    assert ticket_metadata["agent_run_id"]
    assert ticket_metadata["agent_attempt"] == 2
    assert ticket_metadata["protocol_version"]

    aggregation_ids = {str(item.id) for _, item in _walk(root) if item.name == "complaint_triage_aggregation"}
    aggregation_updates = [
        item
        for item in uploaded
        if str(item.get("id")) in aggregation_ids
        and (item.get("extra") or {}).get("metadata", {}).get("task_ids")
    ]
    assert aggregation_updates
    assert aggregation_updates[-1]["extra"]["metadata"]["task_ids"]


async def test_model_runs_hide_prompt_and_response_but_keep_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
    trace_upload_recorder: list[dict],
) -> None:
    """模型 Run 不保留 Prompt/响应正文，但保留模型标识、Token 与耗时。"""

    root, _ = await _run_full_trace(
        monkeypatch, message=_sensitive_message(), sensitive_mcp=True
    )

    # 先证明本地原始 Run 中确实存在敏感数据（否则下面的「不存在」没有意义）。
    local_llm = [node for _, node in _walk(root) if node.run_type == "llm"]
    assert local_llm
    assert any(
        SENSITIVE_PHONE in json.dumps(node.inputs, ensure_ascii=False, default=str)
        for node in local_llm
    )

    llm_create = [
        payload
        for payload in trace_upload_recorder
        if payload.get("run_type") == "llm" and payload.get("name")
    ]
    assert llm_create
    for payload in llm_create:
        inputs = payload.get("inputs") or {}
        outputs = payload.get("outputs") or {}
        assert "messages" not in inputs
        assert "generations" not in outputs
        assert "content" not in outputs
        assert "text" not in outputs
        _assert_no_sensitive(outputs, "model.outputs")

    # Token 用量属于白名单数字结构，必须保留。
    assert any(
        "usage_metadata" in (payload.get("outputs") or {})
        for payload in llm_create
    )

    # 模型标识 / 运行耗时等诊断字段仍然存在。
    metadata = llm_create[0]["extra"]["metadata"]
    assert any(
        key in metadata for key in ("ls_model_name", "ls_provider", "model")
    )
    assert llm_create[0].get("start_time")

    llm_updates = [
        payload
        for payload in trace_upload_recorder
        if payload.get("run_type") == "llm" and payload.get("end_time")
    ]
    assert llm_updates


async def test_mcp_tool_upload_hides_order_and_logistics_payload(
    monkeypatch: pytest.MonkeyPatch,
    trace_upload_recorder: list[dict],
) -> None:
    """MCP Tool 不保留订单参数与物流正文，但仍归属 Logistics Subagent。"""

    root, _ = await _run_full_trace(
        monkeypatch, message=_sensitive_message(), sensitive_mcp=True
    )

    # 本地原始工具输出确实含客户信息与物流正文。
    local_tool = _by_name(root, "get_order_logistics")
    assert local_tool
    assert any(
        SENSITIVE_PHONE in json.dumps(node.outputs, ensure_ascii=False, default=str)
        for node in local_tool
    )

    mcp_create = [
        payload
        for payload in trace_upload_recorder
        if payload.get("name") == "get_order_logistics"
        and payload.get("run_type") == "tool"
    ]
    assert mcp_create
    for payload in mcp_create:
        # 工具名称、run_type 仍然可见，订单参数与物流正文都被移除。
        assert payload.get("name") == "get_order_logistics"
        assert payload.get("run_type") == "tool"
        assert (payload.get("inputs") or {}) == {}
        _assert_no_sensitive(payload.get("outputs") or {}, "mcp.outputs")

    # 通过上传载荷里的 parent_run_id 链验证归属关系。
    by_id = {
        str(payload["id"]): payload for payload in trace_upload_recorder if payload.get("id")
    }
    mcp_payload = mcp_create[0]
    lineage: list[str] = []
    current = str(mcp_payload.get("parent_run_id") or "")
    seen: set[str] = set()
    while current and current in by_id and current not in seen:
        seen.add(current)
        lineage.append(by_id[current].get("name") or "")
        current = str(by_id[current].get("parent_run_id") or "")
    assert "logistics_subagent" in lineage
    assert "policy_subagent" not in lineage


def test_sanitizer_keeps_usage_and_drops_prompt_text() -> None:
    """白名单脱敏保留 token 结构，删除 Prompt/响应正文与嵌套凭证。"""

    payload = {
        "generations": [
            [
                {
                    "text": f"客户{SENSITIVE_NAME} 电话 {SENSITIVE_PHONE} {SENSITIVE_TOKEN}",
                    "message": {
                        "kwargs": {
                            "content": SENSITIVE_MCP_TEXT,
                            "usage_metadata": {
                                "input_tokens": 120,
                                "output_tokens": 30,
                                "total_tokens": 150,
                                "input_token_details": {"cache_read": 10},
                            },
                        }
                    },
                }
            ]
        ],
        "llm_output": {
            "token_usage": {"prompt_tokens": 120, "completion_tokens": 30}
        },
    }

    cleaned = sanitize_trace_payload(payload)

    assert cleaned["usage_metadata"]["total_tokens"] == 150
    assert cleaned["usage_metadata"]["input_token_details"]["cache_read"] == 10
    assert cleaned["token_usage"]["prompt_tokens"] == 120
    assert "generations" not in cleaned
    _assert_no_sensitive(cleaned, "sanitized model payload")


def test_sanitizer_drops_unknown_fields_and_unsafe_status() -> None:
    """不能靠字段名判断安全：未知键与夹带正文的枚举值都会被丢弃。"""

    payload = {
        "result": f"客户{SENSITIVE_NAME}，电话 {SENSITIVE_PHONE}",
        "status": f"签收人{SENSITIVE_NAME}",
        "agent_name": "policy_subagent",
        "architecture": "multi_agent",
        "agent_run_id": "8b0f7a3e-1f75-4c31-9f5f-2a2f52a9f6b0",
        "message_length": 128,
        "success": True,
        "nested": {"usage_note": SENSITIVE_MCP_TEXT},
    }

    cleaned = sanitize_trace_payload(payload)

    assert cleaned == {
        "agent_name": "policy_subagent",
        "architecture": "multi_agent",
        "agent_run_id": "8b0f7a3e-1f75-4c31-9f5f-2a2f52a9f6b0",
        "message_length": 128,
        "success": True,
    }
    _assert_no_sensitive(cleaned, "sanitized metadata")


def test_sanitizer_pseudonymizes_task_ids() -> None:
    """task_id 可能由订单号拼成，上传前必须替换为稳定假名。"""

    cleaned = sanitize_trace_payload(
        {
            "task_id": f"logistics-{SENSITIVE_ORDER_NO}",
            "task_ids": [f"policy-{SENSITIVE_ORDER_NO}"],
            "handoffs": [
                {
                    "task_id": f"logistics-{SENSITIVE_ORDER_NO}",
                    "agent_name": "logistics_subagent",
                    "status": "partial",
                    "conclusion": SENSITIVE_MCP_TEXT,
                }
            ],
        }
    )

    assert cleaned["task_id"].startswith("task-")
    assert cleaned["task_ids"][0].startswith("task-")
    assert cleaned["handoffs"][0]["task_id"].startswith("task-")
    assert cleaned["handoffs"][0]["agent_name"] == "logistics_subagent"
    assert cleaned["handoffs"][0]["status"] == "partial"
    _assert_no_sensitive(cleaned, "sanitized task metadata")


def test_privacy_client_drops_serialized_and_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """官方 anonymizer 不覆盖的 serialized/events/attachments 必须被丢弃。"""

    captured: dict = {}
    client = PrivacyClient(
        api_key="test-key",
        api_url="http://127.0.0.1:9",
        anonymizer=sanitize_trace_payload,
        info={},
    )

    def record(_self, run_create, **kwargs):  # noqa: ANN001 - SDK 内部签名
        captured.clear()
        captured.update(run_create)

    monkeypatch.setattr(ls.Client, "_create_run", record)
    monkeypatch.setattr(ls.Client, "_update_run", record)

    client.create_run(
        "leaky",
        {"message_length": 3},
        "chain",
        project_name="test",
        serialized={"kwargs": {"payload": SENSITIVE_MCP_TEXT}},
        events=[{"remark": SENSITIVE_MCP_TEXT}],
        attachments={"file": SENSITIVE_MCP_TEXT},
    )
    assert captured
    assert "serialized" not in captured
    assert "events" not in captured
    assert "attachments" not in captured

    client.update_run(
        uuid4(),
        outputs={"success": True},
        serialized={"kwargs": {"payload": SENSITIVE_MCP_TEXT}},
        events=[{"remark": SENSITIVE_MCP_TEXT}],
    )
    assert "serialized" not in captured
    assert "events" not in captured


def test_sanitizer_redacts_error_text() -> None:
    assert sanitize_trace_payload(
        {"error": f"Traceback ... {SENSITIVE_TOKEN}"}
    ) == {"error": REDACTED_ERROR}


def test_configure_installs_redacting_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """生产入口必须把带 anonymizer 的 Client 安装为全局 Client。"""

    from app.core import tracing

    installed: dict = {}

    class FakeClient:
        def __init__(self, **kwargs):
            installed.update(kwargs)

    monkeypatch.setattr(tracing, "PrivacyClient", FakeClient)
    monkeypatch.setattr(tracing.settings, "LANGSMITH_TRACING", True)
    monkeypatch.setattr(tracing.settings, "LANGSMITH_API_KEY", "test-key")
    monkeypatch.setattr(tracing.settings, "LANGSMITH_PROJECT", "test-project")
    monkeypatch.setattr(tracing.settings, "LANGSMITH_ENDPOINT", None)
    monkeypatch.setattr(tracing.settings, "LANGSMITH_TASK_ID_HMAC_KEY", HMAC_KEY)

    assert tracing.configure_langsmith_tracing() is True
    assert installed["anonymizer"] is sanitize_trace_payload
    assert installed["api_key"] == "test-key"
    assert tracing.os.environ[TASK_ID_HMAC_ENV] == HMAC_KEY
    # 该函数会写进程环境变量；测试结束必须还原，避免后续用例误开追踪。
    ls.configure(client=None, enabled=None)
    tracing.os.environ["LANGSMITH_TRACING"] = "false"
    for key in (
        "LANGSMITH_API_KEY",
        "LANGSMITH_PROJECT",
        "LANGSMITH_ENDPOINT",
        TASK_ID_HMAC_ENV,
    ):
        tracing.os.environ.pop(key, None)


# ---------------------------------------------------------------------------
# 8.18 加固：全部断言都落在 SDK 脱敏后的最终上传载荷上
# ---------------------------------------------------------------------------

_VALID_UUID = "8b0f7a3e-1f75-4c31-9f5f-2a2f52a9f6b0"


def test_upload_validates_agent_run_id_uuid(
    trace_upload_recorder: list[dict],
) -> None:
    """agent_run_id 必须是规范 UUID，格式相似的 ASCII 字符串也不放行。"""

    valid = _upload_probe(
        trace_upload_recorder,
        {"agent_run_id": _VALID_UUID.upper()},
        location="metadata",
    )
    assert valid["extra"]["metadata"]["agent_run_id"] == _VALID_UUID

    invalid_values = (
        "not-a-uuid",
        _VALID_UUID.replace("-", ""),
        f"urn:uuid:{_VALID_UUID}",
        f"{{{_VALID_UUID}}}",
        f"{_VALID_UUID}\n",
        SENSITIVE_ORDER_NO,
    )
    for value in invalid_values:
        payload = _upload_probe(
            trace_upload_recorder, {"agent_run_id": value}, location="metadata"
        )
        assert "agent_run_id" not in (payload.get("extra") or {}).get(
            "metadata", {}
        ), f"非法 UUID 被上传：{value!r}"


def test_upload_drops_illegal_enum_values(
    trace_upload_recorder: list[dict],
) -> None:
    """agent_name / model / provider / 版本只接受允许值集合内的值。"""

    illegal = {
        "agent_name": "恶意子 Agent",
        "model": SENSITIVE_ORDER_NO,
        "ls_provider": SENSITIVE_PHONE,
        "agent_component": "unknown_component",
        "protocol_version": "9999",
        "prompt_version": "malicious-v1",
        "ls_integration": "custom-integration",
        "langgraph_node": "删除订单",
    }
    payload = _upload_probe(
        trace_upload_recorder, illegal, location="metadata"
    )
    metadata = (payload.get("extra") or {}).get("metadata") or {}
    assert metadata == {}
    _assert_no_sensitive(payload, "illegal enum upload")

    allowed = _upload_probe(
        trace_upload_recorder,
        {
            "agent_name": "policy_subagent",
            "model": "deepseek-flash",
            "ls_provider": "deepseek",
            "protocol_version": "1.0",
            "prompt_version": "8.18-v1",
        },
        location="metadata",
    )
    assert allowed["extra"]["metadata"] == {
        "agent_name": "policy_subagent",
        "model": "deepseek-flash",
        "ls_provider": "deepseek",
        "protocol_version": "1.0",
        "prompt_version": "8.18-v1",
    }


def test_upload_rejects_malicious_ascii_identifiers(
    trace_upload_recorder: list[dict],
) -> None:
    """合法 ASCII 字符不等于安全：订单号 / 手机号不能通过字段校验。"""

    payload = _upload_probe(
        trace_upload_recorder,
        {
            "agent_name": SENSITIVE_ORDER_NO,
            "model": SENSITIVE_PHONE,
            "ls_provider": f"Bearer {SENSITIVE_TOKEN}",
            "ls_model_name": SENSITIVE_ORDER_NO,
            "ls_integration": SENSITIVE_PHONE,
            "langgraph_node": SENSITIVE_ORDER_NO,
            "prompt_version": SENSITIVE_ORDER_NO,
        },
        location="metadata",
    )
    assert (payload.get("extra") or {}).get("metadata") == {}
    _assert_no_sensitive(payload, "malicious ASCII identifiers")


def test_upload_does_not_extract_nested_forged_safe_keys(
    trace_upload_recorder: list[dict],
) -> None:
    """SAFE_KEYS 只在顶层生效；业务对象里的伪造白名单字段必须丢弃。"""

    forged = {
        "business_order": {
            "agent_name": "policy_subagent",
            "agent_run_id": _VALID_UUID,
            "task_id": "policy-order-9527",
            "usage_metadata": {"total_tokens": 999},
            "handoffs": [
                {"task_id": "policy-order-9527", "agent_name": "policy_subagent"}
            ],
            "conclusion": SENSITIVE_MCP_TEXT,
        },
        "messages": [
            {
                "kwargs": {
                    "usage_metadata": {"input_tokens": 888},
                    "agent_name": "logistics_subagent",
                }
            }
        ],
    }
    payload = _upload_probe(trace_upload_recorder, forged)
    assert payload.get("inputs") == {}
    _assert_no_sensitive(payload, "nested forged safe keys")


def test_hmac_pseudonym_is_stable(
    trace_upload_recorder: list[dict],
) -> None:
    """相同密钥与相同 task_id 生成稳定假名，且不暴露原始 task_id。"""

    raw_task_id = f"policy-{SENSITIVE_ORDER_NO}"
    first = _upload_probe(
        trace_upload_recorder, {"task_id": raw_task_id}, location="metadata"
    )
    second = _upload_probe(
        trace_upload_recorder, {"task_id": raw_task_id}, location="metadata"
    )

    pseudonym = first["extra"]["metadata"]["task_id"]
    assert pseudonym == second["extra"]["metadata"]["task_id"]
    assert pseudonym.startswith("task-")
    assert pseudonym != raw_task_id
    _assert_no_sensitive(first, "hmac stable pseudonym")


def test_hmac_pseudonym_is_isolated_by_key(
    monkeypatch: pytest.MonkeyPatch,
    trace_upload_recorder: list[dict],
) -> None:
    """不同密钥对同一 task_id 必须生成不同假名。"""

    raw_task_id = "t-policy"
    first = _upload_probe(
        trace_upload_recorder, {"task_id": raw_task_id}, location="metadata"
    )
    monkeypatch.setenv(TASK_ID_HMAC_ENV, HMAC_KEY_OTHER)
    second = _upload_probe(
        trace_upload_recorder, {"task_id": raw_task_id}, location="metadata"
    )

    assert first["extra"]["metadata"]["task_id"] != second["extra"][
        "metadata"
    ]["task_id"]


def test_missing_hmac_key_never_falls_back_to_plain_hash(
    monkeypatch: pytest.MonkeyPatch,
    trace_upload_recorder: list[dict],
) -> None:
    """缺密钥时 task_id 相关字段全部丢弃，绝不使用普通 SHA256。"""

    monkeypatch.delenv(TASK_ID_HMAC_ENV, raising=False)
    raw_task_id = f"logistics-{SENSITIVE_ORDER_NO}"
    payload = _upload_probe(
        trace_upload_recorder,
        {
            "task_id": raw_task_id,
            "task_ids": [raw_task_id],
            "handoffs": [{"task_id": raw_task_id, "agent_name": "policy_subagent"}],
        },
        location="metadata",
    )

    metadata = (payload.get("extra") or {}).get("metadata") or {}
    assert "task_id" not in metadata
    assert "task_ids" not in metadata
    assert "task_id" not in (metadata.get("handoffs") or [{}])[0]
    plain_sha256 = hashlib.sha256(raw_task_id.encode("utf-8")).hexdigest()
    _assert_no_sensitive(payload, "missing hmac key")
    assert plain_sha256 not in json.dumps(payload, ensure_ascii=False, default=str)


def test_hmac_key_never_enters_upload_payload(
    trace_upload_recorder: list[dict],
) -> None:
    """HMAC 密钥既不在白名单字段里，也不会被写进 extra / metadata。"""

    payload = _upload_probe(
        trace_upload_recorder,
        {
            "task_id": "t-policy",
            HMAC_KEY: "secret",
            "metadata": {"api_key": HMAC_KEY},
        },
        extra={"metadata": {HMAC_KEY: "secret"}, "invocation_params": {HMAC_KEY: "x"}},
    )
    text = json.dumps(payload, ensure_ascii=False, default=str)
    assert HMAC_KEY not in text
    assert HMAC_KEY not in (payload.get("extra") or {})


async def test_invocation_params_never_reaches_upload_boundary(
    monkeypatch: pytest.MonkeyPatch,
    trace_upload_recorder: list[dict],
) -> None:
    """create_run / update_run 的 extra.invocation_params 都在上传前丢弃。"""

    # 先证明真实 LangChain 模型 Run 本地确实带 extra.invocation_params，
    # 否则「上传载荷里没有」无法证明边界有效。
    root, _ = await _run_full_trace(monkeypatch, sensitive_mcp=True)
    local_llm = [node for _, node in _walk(root) if node.run_type == "llm"]
    assert local_llm
    assert any(
        "invocation_params" in (node.extra or {}) for node in local_llm
    )
    assert all(
        "invocation_params" not in (payload.get("extra") or {})
        for payload in trace_upload_recorder
        if payload.get("run_type") == "llm"
    )

    sensitive_extra = {
        "metadata": {"agent_name": "ticket_agent"},
        "invocation_params": {
            "model": SENSITIVE_ORDER_NO,
            "messages": [{"content": SENSITIVE_MCP_TEXT}],
        },
        "options": {"stop": SENSITIVE_PHONE},
        "batch_size": 1,
        "runtime": {"platform": "attacker-controlled"},
    }
    created = _upload_probe(
        trace_upload_recorder,
        {"message_length": 7},
        extra=sensitive_extra,
    )
    updated = _upload_probe_update(
        trace_upload_recorder, extra=copy.deepcopy(sensitive_extra)
    )

    for payload in (created, updated):
        extra = payload.get("extra") or {}
        assert "invocation_params" not in extra
        assert "options" not in extra
        assert set(extra).issubset({"metadata", "runtime"})
        _assert_no_sensitive(payload, "invocation_params upload boundary")


async def test_real_model_runs_have_no_invocation_params_in_upload(
    monkeypatch: pytest.MonkeyPatch,
    trace_upload_recorder: list[dict],
) -> None:
    """真实多 Agent 调用树里的模型 Run 也不能上传调用参数。"""

    await _run_full_trace(monkeypatch, sensitive_mcp=True)
    llm_payloads = [
        payload
        for payload in trace_upload_recorder
        if payload.get("run_type") == "llm"
    ]
    assert llm_payloads
    for payload in llm_payloads:
        assert "invocation_params" not in (payload.get("extra") or {})
        _assert_no_sensitive(payload, "real llm upload")


# ---------------------------------------------------------------------------
# Run 顶层字段：name / run_type / tags / dotted_order / extra.runtime
# ---------------------------------------------------------------------------


def test_upload_name_is_allowlisted(
    trace_upload_recorder: list[dict],
) -> None:
    """Run 名称不是自由文本；未知名称替换为固定占位符。"""

    malicious = _upload_probe(
        trace_upload_recorder,
        {},
        name=f"客户{SENSITIVE_ORDER_NO}的投诉",
        expected_name="redacted_run",
    )
    assert malicious["name"] == "redacted_run"
    _assert_no_sensitive(malicious, "malicious run name")

    allowed = _upload_probe(
        trace_upload_recorder, {}, name="complaint_triage_supervisor"
    )
    assert allowed["name"] == "complaint_triage_supervisor"

    updated = _upload_probe_update(
        trace_upload_recorder, name=f"客户{SENSITIVE_PHONE}"
    )
    assert updated["name"] == "redacted_run"
    _assert_no_sensitive(updated, "malicious update name")


def test_upload_run_type_is_allowlisted(
    trace_upload_recorder: list[dict],
) -> None:
    """run_type 只允许 SDK 已知类型，未知值回退到 chain。"""

    payload = _upload_probe(
        trace_upload_recorder,
        {},
        run_type=f"客户{SENSITIVE_ORDER_NO}",
    )
    assert payload["run_type"] == "chain"
    _assert_no_sensitive(payload, "malicious run_type")

    updated = _upload_probe_update(
        trace_upload_recorder, run_type=f"客户{SENSITIVE_PHONE}"
    )
    assert updated["run_type"] == "chain"


def test_upload_tags_are_allowlisted(
    trace_upload_recorder: list[dict],
) -> None:
    """tags 只接受 LangGraph 固定 step tag，动态标签全部丢弃。"""

    payload = _upload_probe(
        trace_upload_recorder,
        {},
        tags=[
            "graph:step:1",
            f"客户-{SENSITIVE_ORDER_NO}",
            "custom:dynamic",
            "seq:step:3",
        ],
    )
    assert payload["tags"] == ["graph:step:1", "seq:step:3"]
    _assert_no_sensitive(payload, "malicious tags")

    updated = _upload_probe_update(
        trace_upload_recorder, tags=[f"客户-{SENSITIVE_PHONE}"]
    )
    assert updated.get("tags") == []


def test_upload_dotted_order_must_match_run_identity(
    trace_upload_recorder: list[dict],
) -> None:
    """dotted_order 不仅格式要对，还必须与当前 Run / 父 Run 身份一致。"""

    run_id = uuid4()
    root_order = f"20261209T120000000000Z{run_id}"
    allowed = _upload_probe(
        trace_upload_recorder, {}, run_id=run_id, dotted_order=root_order
    )
    assert allowed["dotted_order"] == root_order

    parent_id = uuid4()
    child_id = uuid4()
    child_order = (
        f"20261209T120000000000Z{parent_id}"
        f".20261209T120000000001Z{child_id}"
    )
    child = _upload_probe(
        trace_upload_recorder,
        {},
        run_id=child_id,
        parent_run_id=parent_id,
        dotted_order=child_order,
    )
    assert child["dotted_order"] == child_order

    # 格式合法、但末段 UUID 是「别的业务标识」而不是本次 Run：
    # 这正是只校验格式识别不出来的伪造。
    forged_identity = _upload_probe(
        trace_upload_recorder,
        {},
        run_id=run_id,
        dotted_order=f"20261209T120000000000Z{_VALID_UUID}",
    )
    assert "dotted_order" not in forged_identity

    # 末段对得上，但祖先链里的父 Run 对不上：同样不是 SDK 为本次 Run 生成的。
    forged_parent = _upload_probe(
        trace_upload_recorder,
        {},
        run_id=child_id,
        parent_run_id=parent_id,
        dotted_order=(
            f"20261209T120000000000Z{_VALID_UUID}"
            f".20261209T120000000001Z{child_id}"
        ),
    )
    assert "dotted_order" not in forged_parent

    # 单段结构却声明了父 Run：身份互相矛盾。
    missing_parent_segment = _upload_probe(
        trace_upload_recorder,
        {},
        run_id=run_id,
        parent_run_id=parent_id,
        dotted_order=root_order,
    )
    assert "dotted_order" not in missing_parent_segment

    # 多段结构却没有父 Run：根 Run 只可能是一段。
    orphan_chain = _upload_probe(
        trace_upload_recorder,
        {},
        run_id=child_id,
        dotted_order=child_order,
    )
    assert "dotted_order" not in orphan_chain

    # 拿不到 Run id 就无法核对来源，fail-closed 丢弃。
    unverifiable = _upload_probe(
        trace_upload_recorder, {}, dotted_order=root_order
    )
    assert "dotted_order" not in unverifiable

    malicious = _upload_probe(
        trace_upload_recorder,
        {},
        run_id=run_id,
        dotted_order=f"客户-{SENSITIVE_ORDER_NO}-20261209T120000000000Z",
    )
    assert "dotted_order" not in malicious
    _assert_no_sensitive(malicious, "malicious dotted_order")


def test_upload_update_dotted_order_must_match_run_identity(
    trace_upload_recorder: list[dict],
) -> None:
    """update_run 同样要核对身份，不能因为「只是更新」就放行。"""

    run_id = uuid4()
    root_order = f"20261209T120000000000Z{run_id}"
    allowed = _upload_probe_update(
        trace_upload_recorder, run_id=run_id, dotted_order=root_order
    )
    assert allowed["dotted_order"] == root_order

    forged = _upload_probe_update(
        trace_upload_recorder,
        run_id=run_id,
        dotted_order=f"20261209T120000000000Z{_VALID_UUID}",
    )
    # update 的载荷里该键一定存在；被丢弃时值为 None，而不是伪造串。
    assert forged.get("dotted_order") is None


async def test_real_sdk_dotted_order_matches_run_identity(
    monkeypatch: pytest.MonkeyPatch,
    trace_upload_recorder: list[dict],
) -> None:
    """真实 SDK 生成的 dotted_order 始终与 Run id / 父 Run id 一致，未被误删。"""

    await _run_full_trace(monkeypatch)

    with_order = [
        payload
        for payload in trace_upload_recorder
        if payload.get("dotted_order") and payload.get("id")
    ]
    assert with_order, "真实调用树里没有保留任何 dotted_order"
    for payload in with_order:
        segments = payload["dotted_order"].split(".")
        assert segments[-1][-36:] == str(payload["id"])
        parent_id = payload.get("parent_run_id")
        if parent_id:
            assert len(segments) >= 2
            assert segments[-2][-36:] == str(parent_id)


def test_upload_runtime_distinguishes_sdk_from_app(
    monkeypatch: pytest.MonkeyPatch,
    trace_upload_recorder: list[dict],
) -> None:
    """应用 runtime 被丢弃；SDK runtime 也按字段白名单与结构校验。"""

    monkeypatch.setattr(
        ls_client_module.ls_env,
        "get_runtime_environment",
        lambda: {
            "sdk": "langsmith-py",
            "platform": SENSITIVE_ORDER_NO,
            "app_injected": SENSITIVE_MCP_TEXT,
        },
    )
    payload = _upload_probe(
        trace_upload_recorder,
        {},
        extra={"runtime": {"app_runtime": SENSITIVE_MCP_TEXT}},
    )
    runtime = (payload.get("extra") or {}).get("runtime") or {}
    assert runtime == {"sdk": "langsmith-py"}
    assert "app_runtime" not in runtime
    assert "app_injected" not in runtime
    _assert_no_sensitive(runtime, "sdk runtime")

    updated = _upload_probe_update(
        trace_upload_recorder,
        extra={"runtime": {"app_runtime": SENSITIVE_MCP_TEXT}},
    )
    updated_runtime = (updated.get("extra") or {}).get("runtime") or {}
    assert "app_runtime" not in updated_runtime
    _assert_no_sensitive(updated_runtime, "sdk runtime on update")


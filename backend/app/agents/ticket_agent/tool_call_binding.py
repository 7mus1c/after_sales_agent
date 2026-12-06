"""把单次 Tool 调用的 tool_call_id 注入到该调用的 config.metadata。

LangGraph 的 on_tool_start 事件只带 tool_id（Runnable run_id），不带
tool_call_id；而工具事务内只拿得到 tool_call_id。ToolNode 会为每个
tool_call 生成独立的 config 副本，因此在这里注入元数据既不会跨调用
串扰，也能让事件流与工具事务用同一个身份（tool_call_id）完成关联。
"""

TOOL_CALL_ID_METADATA_KEY = "tool_call_id"


async def bind_tool_call_id(request, execute):
    """ToolNode 的 awrap_tool_call 钩子：注入 tool_call_id 后继续执行。"""

    runtime = getattr(request, "runtime", None)
    config = getattr(runtime, "config", None)
    tool_call = getattr(request, "tool_call", None) or {}
    tool_call_id = tool_call.get("id")
    if (
        isinstance(config, dict)
        and isinstance(tool_call_id, str)
        and tool_call_id
    ):
        metadata = dict(config.get("metadata") or {})
        metadata[TOOL_CALL_ID_METADATA_KEY] = tool_call_id
        config["metadata"] = metadata
    return await execute(request)

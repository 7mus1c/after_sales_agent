"""MCP 调用的稳定错误语义。

所有异常只暴露固定的错误类型与安全文案：不携带供应商报文、数据库地址、
签名密钥或异常堆栈。上层（Tool / Subagent / 研判报告）只根据 error_type
决定是否重试、如何向模型描述失败，绝不把异常文本当成业务成功。
"""


class MCPError(RuntimeError):
    """MCP 相关错误的基类。"""

    # 稳定的机器可读错误类型，写入 Tool 结果与 Run Event。
    error_type: str = "mcp_error"
    # 只读工具是否允许有限重试：仅瞬时故障为 True。
    retryable: bool = False
    # 允许展示给模型/用户的固定文案。
    public_message: str = "MCP 服务调用失败，请稍后重试。"

    def __init__(self, detail: str | None = None) -> None:
        # detail 只用于服务端日志，不进入 public_message。
        super().__init__(detail or self.public_message)


class MCPConfigurationError(MCPError):
    """内部令牌密钥等必要配置缺失。"""

    error_type = "mcp_configuration_error"
    public_message = "MCP 服务未完成安全配置，本次调用被拒绝。"


class MCPTokenError(MCPError):
    """内部令牌缺失、过期、签名错误或声明不合法。

    error_type 由构造方传入稳定的细分类型（token_missing / token_expired /
    token_invalid / scope_invalid / claims_invalid）。
    """

    error_type = "token_invalid"
    public_message = "服务间身份令牌无效。"

    def __init__(self, error_type: str, detail: str | None = None) -> None:
        self.error_type = error_type
        super().__init__(detail)


class MCPUnavailable(MCPError):
    """MCP Server 不可达或连接失败。"""

    error_type = "mcp_unavailable"
    retryable = True
    public_message = "物流服务暂时不可用，请稍后重试。"


class MCPTimeout(MCPError):
    """连接或工具调用超时。

    超时不能推断服务端一定没有执行，只读查询可以有限重试，
    但不得据此伪造成功结果。
    """

    error_type = "mcp_timeout"
    retryable = True
    public_message = "物流服务响应超时，请稍后重试。"


class MCPProtocolError(MCPError):
    """MCP 协议层错误（握手失败、会话异常、方法调用失败）。"""

    error_type = "mcp_protocol_error"
    public_message = "物流服务协议异常，本次查询失败。"


class MCPInvalidResponse(MCPError):
    """返回内容不符合约定结构。"""

    error_type = "mcp_invalid_response"
    public_message = "物流服务返回了无法解析的结果，本次查询失败。"


class MCPAuthError(MCPError):
    """内部令牌无效、过期或被伪造。"""

    error_type = "mcp_auth_failed"
    public_message = "物流服务身份校验失败，本次查询被拒绝。"


class MCPPermissionError(MCPError):
    """身份有效但缺少业务权限。"""

    error_type = "permission_denied"
    public_message = "你没有权限执行此工单操作。"


class MCPInvalidArgument(MCPError):
    """参数校验失败（例如 order_id 不是合法 UUID）。"""

    error_type = "invalid_argument"
    public_message = "订单参数不合法，本次查询未执行。"


class MCPToolExecutionError(MCPError):
    """MCP 工具在服务端执行失败。"""

    error_type = "mcp_tool_error"
    public_message = "物流服务执行查询失败，本次查询未完成。"

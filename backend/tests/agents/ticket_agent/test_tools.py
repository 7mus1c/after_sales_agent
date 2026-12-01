import pytest
from app.agents.ticket_agent.tools.ticket_tools import (
    TICKET_TOOLS,
    ChangeTicketStatusInput,
    CreateTicketInput,
    GetTicketInput,
    ListTicketsInput,
    UpdateTicketInput,
)
from pydantic import ValidationError


def test_ticket_tools_are_registered():
    """
    验证 Agent 注册了预期的五个工单工具。
    """
    tool_names = {tool.name for tool in TICKET_TOOLS}

    assert tool_names == {
        "get_ticket_tool",
        "list_tickets_tool",
        "create_ticket_tool",
        "update_ticket_tool",
        "change_ticket_status_tool",
    }


def test_get_ticket_input_accepts_uuid():
    """
    查询工单参数必须使用合法 UUID。
    """
    ticket_input = GetTicketInput(ticket_id="30d53e49-55c3-4008-b6f3-ed962a622b86")

    assert str(ticket_input.ticket_id) == ("30d53e49-55c3-4008-b6f3-ed962a622b86")


def test_get_ticket_input_rejects_invalid_uuid():
    """
    非法工单 ID 应被 Pydantic 拒绝。
    """
    with pytest.raises(ValidationError):
        GetTicketInput(ticket_id="not-a-valid-uuid")


def test_list_tickets_input_defaults():
    """
    验证工单列表查询的默认分页参数。

    默认值必须与项目实际的 ListTicketsInput 保持一致。
    """

    ticket_input = ListTicketsInput()

    assert ticket_input.page == 1
    assert ticket_input.page_size == 20


def test_list_tickets_input_rejects_invalid_page_size():
    """
    page_size 必须在 1 到 100 之间。
    """
    with pytest.raises(ValidationError):
        ListTicketsInput(
            page=1,
            page_size=101,
        )


def test_create_ticket_input_defaults_priority():
    """
    创建工单时，未指定优先级应默认为 medium。
    """
    ticket_input = CreateTicketInput(
        title="测试工单",
        description="这是自动化测试工单",
    )

    assert ticket_input.priority == "medium"


def test_create_ticket_input_rejects_empty_title():
    """
    工单标题不能为空。
    """
    with pytest.raises(ValidationError):
        CreateTicketInput(
            title="",
            description="测试描述",
        )


def test_update_ticket_input_accepts_partial_update():
    """
    更新工单允许只传入需要修改的字段。
    """
    ticket_input = UpdateTicketInput(
        ticket_id="30d53e49-55c3-4008-b6f3-ed962a622b86",
        title="修改后的标题",
    )

    assert ticket_input.title == "修改后的标题"
    assert ticket_input.description is None


def test_change_ticket_status_input_accepts_valid_status():
    """
    状态变更参数只能使用系统定义的状态。
    """
    ticket_input = ChangeTicketStatusInput(
        ticket_id="30d53e49-55c3-4008-b6f3-ed962a622b86",
        new_status="in_progress",
    )

    assert ticket_input.new_status == "in_progress"


def test_change_ticket_status_input_rejects_invalid_status():
    """
    不允许传入系统未定义的工单状态。
    """
    with pytest.raises(ValidationError):
        ChangeTicketStatusInput(
            ticket_id="30d53e49-55c3-4008-b6f3-ed962a622b86",
            new_status="processing",
        )

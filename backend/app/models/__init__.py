"""
统一导入所有 ORM 模型。

这样 Alembic 加载 Base.metadata 时，
业务表都会注册到 Metadata 中。
"""

from app.models.agent_run import AgentRun
from app.models.approval import Approval
from app.models.permission import Permission
from app.models.recovery_task import RecoveryTask
from app.models.role import Role
from app.models.role_permission import RolePermission
from app.models.run_event import RunEvent
from app.models.tenant import Tenant
from app.models.ticket import Ticket
from app.models.tool_execution import ToolExecution
from app.models.user import User
from app.models.user_role import UserRole

__all__ = [
    "AgentRun",
    "Approval",
    "Permission",
    "RecoveryTask",
    "Role",
    "RolePermission",
    "RunEvent",
    "Tenant",
    "Ticket",
    "ToolExecution",
    "User",
    "UserRole",
]

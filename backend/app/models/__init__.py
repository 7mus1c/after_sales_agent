"""
统一导入所有 ORM 模型。

这样 Alembic 加载 Base.metadata 时，
业务表都会注册到 Metadata 中。
"""

from app.models.agent_run import AgentRun
from app.models.approval import Approval
from app.models.audit_log import AuditLog
from app.models.complaint import Complaint, ComplaintAction
from app.models.exchange import Exchange
from app.models.external_operation import ExternalOperation, OutboxEvent
from app.models.inventory import InventoryReservation, InventoryStock
from app.models.knowledge import (
    Document,
    DocumentChunk,
    DocumentVersion,
    KnowledgeIngestionTask,
)
from app.models.model_call import ModelCall
from app.models.order import Order, OrderItem
from app.models.permission import Permission
from app.models.recovery_task import RecoveryTask
from app.models.refund import Refund
from app.models.role import Role
from app.models.role_permission import RolePermission
from app.models.run_event import RunEvent
from app.models.tenant import Tenant
from app.models.ticket import Ticket
from app.models.tool_execution import ToolExecution
from app.models.user import User
from app.models.user_role import UserRole
from app.models.workflow import AfterSalesWorkflow

__all__ = [
    "AfterSalesWorkflow",
    "AgentRun",
    "Approval",
    "AuditLog",
    "Complaint",
    "ComplaintAction",
    "Document",
    "DocumentChunk",
    "DocumentVersion",
    "Exchange",
    "ExternalOperation",
    "InventoryReservation",
    "InventoryStock",
    "KnowledgeIngestionTask",
    "ModelCall",
    "Order",
    "OrderItem",
    "OutboxEvent",
    "Permission",
    "RecoveryTask",
    "Refund",
    "Role",
    "RolePermission",
    "RunEvent",
    "Tenant",
    "Ticket",
    "ToolExecution",
    "User",
    "UserRole",
]

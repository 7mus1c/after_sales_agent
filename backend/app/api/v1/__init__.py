from app.api.v1.agent import router as agent_router
from app.api.v1.approvals import approval_router
from app.api.v1.auth import router as auth_router
from app.api.v1.tickets import router as tickets_router
from app.api.v1.users import router as users_router
from fastapi import APIRouter

api_router = APIRouter()

api_router.include_router(auth_router)
api_router.include_router(users_router)
api_router.include_router(tickets_router)
api_router.include_router(agent_router)
api_router.include_router(approval_router)

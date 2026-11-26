from typing import Annotated

from app.db.session import get_db
from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

# 公共依赖注入类型别名：所有路由统一从这里导入
DBSession = Annotated[AsyncSession, Depends(get_db)]

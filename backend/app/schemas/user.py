from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field


class UserRegisterRequest(BaseModel):
    """用户注册请求数据。"""

    tenant_code: str = Field(min_length=1, max_length=50, description="租户业务编码")

    username: str = Field(min_length=1, max_length=50, description="用户登录密码")

    email: EmailStr = Field(description="用户邮箱")

    password: str = Field(
        min_length=8, max_length=128, description="用户原始密码，仅用于注册请求"
    )


class UserRegisterResponse(BaseModel):
    """用户注册响应数据。"""

    id: UUID
    tenant_id: UUID
    username: str
    email: EmailStr
    is_active: bool

    # 配置模型属性，使模型字段与数据库字段保持一致
    # 这样可以避免在查询数据库时，模型字段与数据库字段不一致的问题
    # 把数据库对象直接作为返回值时，框架会自动将其转换为这个响应模型：
    model_config = ConfigDict(from_attributes=True)


class UserLoginRequest(BaseModel):
    """用户登录请求数据。"""

    tenant_code: str = Field(min_length=1, max_length=50, description="租户业务编码")

    username: str = Field(min_length=3, max_length=50, description="用户登录密码")

    password: str = Field(
        min_length=8, max_length=128, description="用户原始密码，仅用于登录请求"
    )


class UserLoginResponse(BaseModel):
    """用户登录响应数据。"""

    id: UUID
    tenant_id: UUID
    username: str
    email: EmailStr
    is_active: bool

    model_config = ConfigDict(from_attributes=True)


class TokenResponse(BaseModel):
    """JWT 访问令牌响应数据。"""

    access_token: str = Field(description="JWT 访问令牌")
    token_type: str = Field(default="bearer", description="令牌类型，固定为 bearer")


class UserInfoResponse(BaseModel):
    """当前登录用户信息"""

    id: UUID
    tenant_id: UUID
    username: str
    email: EmailStr
    is_active: bool
    # 允许 Pydantic 从 SQLAlchemy ORM 对象的属性读取数据。
    model_config = ConfigDict(from_attributes=True)

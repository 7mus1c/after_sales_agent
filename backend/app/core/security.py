from datetime import UTC, datetime, timedelta

import jwt
from pwdlib import PasswordHash

from app.core.config import settings

# 创建推荐的密码哈希器，使用 Argon2 算法
password_hash = PasswordHash.recommended()


def hash_password(plain_password: str) -> str:
    """
    将用户提交的原始密码转换为密码哈希值。

    注意：返回值不是原始密码，也不是可解密的密文。
    """
    return password_hash.hash(plain_password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """
    验证用户提交的原始密码是否与数据库存储的哈希值匹配。

    注意：此函数不返回原始密码，也不返回密文。
    """
    return password_hash.verify(plain_password, hashed_password)


def create_access_token(user_id: str, tenant_id: str) -> str:
    """创建 JWT 访问令牌。"""

    # 获取当前 UTC 时间
    now = datetime.now(UTC)

    # 计算 Token 过期时间
    expires = now + timedelta(minutes=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES)

    # 构建 JWT 数据
    payload = {
        "sub": user_id,
        "tenant_id": tenant_id,
        "exp": expires,
    }

    #  使用密钥和指定算法生成 JWT
    return jwt.encode(
        payload,
        settings.JWT_SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )


def decode_access_token(token: str) -> dict:
    """解码 JWT 访问令牌。"""

    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM],
            options={"require": ["sub", "tenant_id", "exp"]},
        )

        return payload
    except jwt.InvalidTokenError:
        return None

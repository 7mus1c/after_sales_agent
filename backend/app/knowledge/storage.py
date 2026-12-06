"""本地文件存储适配器。

设计要求：
1. 原始文件不放进静态目录，只能通过后端权限校验后下载；
2. 数据库只保存 storage_key，不保存用户传入的路径；
3. storage_key 由服务端生成（租户 UUID + 随机文件名），彻底避免路径穿越；
4. 读取/删除前再次校验 key 形状与最终路径必须位于存储根目录内。

该接口刻意保持很小，后续可替换为 S3/OSS Adapter，而不用改业务代码。
"""

import asyncio
import os
import re
import uuid
from pathlib import Path

from app.core.config import settings

# storage_key 只允许 `租户UUID/32位十六进制.扩展名`，扩展名来自白名单。
_KEY_RE = re.compile(
    r"^[0-9a-fA-F-]{36}/[0-9a-f]{32}\.(pdf|docx|txt|md)$"
)

# 与解析器支持的格式保持一致。
ALLOWED_EXTENSIONS = frozenset({"pdf", "docx", "txt", "md"})


class StorageError(RuntimeError):
    """文件存储层的可预期错误。"""


class LocalFileStorage:
    """存储根目录下的本地文件实现。"""

    def __init__(self, root: str | Path | None = None) -> None:
        if root is None:
            # 相对路径按 backend 目录解析，避免依赖进程启动目录。
            raw = Path(settings.KNOWLEDGE_STORAGE_ROOT)
            root = raw if raw.is_absolute() else Path(__file__).resolve().parents[2] / raw
        self.root = Path(root).resolve()
        self.tmp_root = self.root / ".tmp"

    def _ensure_dirs(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.tmp_root.mkdir(parents=True, exist_ok=True)

    def _resolve(self, storage_key: str) -> Path:
        """把 storage_key 解析为绝对路径，并阻止路径穿越。"""

        if not storage_key or "\\" in storage_key or "\x00" in storage_key:
            raise StorageError("非法存储键。")
        if Path(storage_key).is_absolute() or ".." in Path(storage_key).parts:
            raise StorageError("非法存储键。")
        if not _KEY_RE.match(storage_key):
            raise StorageError("非法存储键。")

        path = (self.root / storage_key).resolve()
        try:
            # 最终路径必须仍在根目录内，防止符号链接或异常拼接逃逸。
            path.relative_to(self.root)
        except ValueError as exc:
            raise StorageError("存储键越界。") from exc
        return path

    def new_key(self, tenant_id: uuid.UUID, extension: str) -> str:
        """生成不可猜测的存储键；扩展名必须在白名单内。"""

        extension = extension.lower().lstrip(".")
        if extension not in ALLOWED_EXTENSIONS:
            raise StorageError("不支持的文件类型。")
        return f"{tenant_id}/{uuid.uuid4().hex}.{extension}"

    async def save(self, storage_key: str, data: bytes) -> None:
        """原子写入：先写临时文件再 rename，避免读到半截文件。"""

        self._ensure_dirs()
        target = self._resolve(storage_key)
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = self.tmp_root / f"{uuid.uuid4().hex}.tmp"

        def _write() -> None:
            with temp.open("wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, target)

        try:
            await asyncio.to_thread(_write)
        except Exception as exc:  # noqa: BLE001 - 统一转换为存储错误
            temp.unlink(missing_ok=True)
            raise StorageError("文件写入失败。") from exc

    async def read_bytes(self, storage_key: str) -> bytes:
        """读取文件内容；不存在时抛出 StorageError。"""

        path = self._resolve(storage_key)

        def _read() -> bytes:
            return path.read_bytes()

        try:
            return await asyncio.to_thread(_read)
        except FileNotFoundError as exc:
            raise StorageError("原始文件不存在。") from exc
        except OSError as exc:
            raise StorageError("原始文件读取失败。") from exc

    async def delete(self, storage_key: str) -> None:
        """删除文件；文件已不存在时视为成功（幂等）。"""

        try:
            path = self._resolve(storage_key)
        except StorageError:
            return

        def _delete() -> None:
            path.unlink(missing_ok=True)

        await asyncio.to_thread(_delete)

    def path_for_download(self, storage_key: str) -> Path:
        """下载时返回真实路径；权限校验由 API 层在调用前完成。"""

        path = self._resolve(storage_key)
        if not path.is_file():
            raise StorageError("原始文件不存在。")
        return path


_storage: LocalFileStorage | None = None


def get_storage() -> LocalFileStorage:
    """返回进程级本地存储实例。"""

    global _storage
    if _storage is None:
        _storage = LocalFileStorage()
    return _storage

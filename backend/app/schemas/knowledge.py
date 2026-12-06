"""知识库 API 的请求/响应模型。"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class Citation(BaseModel):
    """一条可追溯引用，字段全部来自后端真实检索结果。"""

    citation_id: str = Field(description="引用稳定标识，由真实 chunk_id 派生")
    document_id: UUID
    document_version_id: UUID
    chunk_id: UUID
    document_title: str
    page_number: int | None = None
    section_title: str | None = None
    excerpt: str = Field(description="引用片段摘要")


class DocumentSummary(BaseModel):
    """知识库列表项。"""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    title: str
    filename: str
    mime_type: str
    file_size: int
    category: str
    description: str | None
    status: str
    active_version_id: UUID | None
    active_version_number: int | None = None
    chunk_count: int = 0
    created_by: UUID
    created_at: datetime
    updated_at: datetime


class DocumentListResponse(BaseModel):
    items: list[DocumentSummary]
    total: int
    page: int
    page_size: int


class VersionSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    version_number: int
    status: str
    error_message: str | None
    chunk_count: int
    file_hash: str
    embedding_model: str | None
    embedding_dimension: int | None
    created_at: datetime
    processed_at: datetime | None


class ChunkSummary(BaseModel):
    """详情页展示的切片（不返回向量本身）。"""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    chunk_index: int
    content: str
    page_number: int | None
    section_title: str | None
    start_offset: int
    end_offset: int


class DocumentDetailResponse(BaseModel):
    document: DocumentSummary
    versions: list[VersionSummary]
    active_version: VersionSummary | None
    chunks: list[ChunkSummary]


class DocumentUploadResponse(BaseModel):
    """上传返回：强调「已排队」，不把 HTTP 成功当作 Embedding 完成。"""

    document: DocumentSummary
    version: VersionSummary
    message: str = "文件已保存，后台正在解析与生成向量。"

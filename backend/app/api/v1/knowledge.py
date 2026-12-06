"""知识库 API：上传、列表、详情、版本、下载、归档与重新处理。

所有接口先经过 RBAC 权限校验，再按当前用户的 tenant_id 查询；
跨租户的 document_id 一律返回 404，不暴露记录是否存在。
"""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse

from app.api.dependencies.auth import CurrentUser
from app.api.dependencies.permission import require_permission
from app.api.deps import DBSession
from app.core.config import settings
from app.knowledge.parsing import UploadValidationError
from app.knowledge.storage import StorageError, get_storage
from app.models.knowledge import Document
from app.schemas.knowledge import (
    ChunkSummary,
    DocumentDetailResponse,
    DocumentListResponse,
    DocumentSummary,
    DocumentUploadResponse,
    VersionSummary,
)
from app.services import knowledge_service

router = APIRouter(
    prefix="/knowledge",
    tags=["Knowledge"],
    dependencies=[Depends(require_permission(knowledge_service.READ_PERMISSION))],
)

MANAGE = Depends(require_permission(knowledge_service.MANAGE_PERMISSION))


def _summary(
    document: Document,
    *,
    version_number: int | None = None,
    chunk_count: int = 0,
) -> DocumentSummary:
    """把 ORM 文档转成对外的列表/详情结构。"""

    return DocumentSummary(
        id=document.id,
        title=document.title,
        filename=document.filename,
        mime_type=document.mime_type,
        file_size=document.file_size,
        category=document.category,
        description=document.description,
        status=document.status,
        active_version_id=document.active_version_id,
        active_version_number=version_number,
        chunk_count=chunk_count,
        created_by=document.created_by,
        created_at=document.created_at,
        updated_at=document.updated_at,
    )


async def _read_upload(file: UploadFile, max_size: int) -> bytes:
    """读取上传内容，超过上限立即拒绝（多读 1 字节用于判断越界）。"""

    data = await file.read(max_size + 1)
    if len(data) > max_size:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"文件超过大小限制（{max_size // (1024 * 1024)} MB）。",
        )
    return data


@router.get("/documents", response_model=DocumentListResponse)
async def list_documents(
    db: DBSession,
    current_user: CurrentUser,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    status_filter: Annotated[
        Literal["pending", "processing", "active", "failed", "archived"] | None,
        Query(alias="status"),
    ] = None,
    category: Annotated[
        Literal["policy", "faq", "manual", "other"] | None, Query()
    ] = None,
    keyword: Annotated[str | None, Query(max_length=100)] = None,
):
    """分页列出当前租户的知识库文档。"""

    rows, total = await knowledge_service.list_documents(
        db,
        current_user.tenant_id,
        page=page,
        page_size=page_size,
        status=status_filter,
        category=category,
        keyword=keyword,
    )
    return DocumentListResponse(
        items=[
            _summary(document, version_number=number, chunk_count=count)
            for document, number, count in rows
        ],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/documents",
    response_model=DocumentUploadResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MANAGE],
)
async def upload_document(
    db: DBSession,
    current_user: CurrentUser,
    file: Annotated[UploadFile, File(description="PDF/DOCX/TXT/Markdown 文件")],
    title: Annotated[str | None, Form(max_length=300)] = None,
    category: Annotated[
        Literal["policy", "faq", "manual", "other"], Form()
    ] = "policy",
    description: Annotated[str | None, Form(max_length=2000)] = None,
):
    """上传文档并排队处理；返回 201 只表示任务已创建。"""

    max_size = settings.KNOWLEDGE_MAX_FILE_SIZE_MB * 1024 * 1024
    data = await _read_upload(file, max_size)
    final_title = (title or "").strip() or (file.filename or "未命名文档")[:300]
    try:
        document, version = await knowledge_service.upload_new_document(
            db,
            get_storage(),
            tenant_id=current_user.tenant_id,
            user_id=current_user.id,
            title=final_title,
            filename=file.filename or "document",
            mime_type=file.content_type,
            data=data,
            category=category,
            description=(description or "").strip() or None,
        )
    except (UploadValidationError, knowledge_service.KnowledgeConflict) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    except StorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="文件保存失败，请稍后重试。",
        ) from exc
    finally:
        await file.close()

    return DocumentUploadResponse(
        document=_summary(document),
        version=VersionSummary.model_validate(version),
    )


@router.get("/documents/{document_id}", response_model=DocumentDetailResponse)
async def get_document_detail(
    document_id: UUID,
    db: DBSession,
    current_user: CurrentUser,
):
    """文档详情、版本历史与生效版本切片。"""

    detail = await knowledge_service.get_document_detail(
        db, current_user.tenant_id, document_id
    )
    if detail is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="文档不存在"
        )
    document = detail.document
    active = detail.active_version
    return DocumentDetailResponse(
        document=_summary(
            document,
            version_number=active.version_number if active else None,
            chunk_count=active.chunk_count if active else 0,
        ),
        versions=[VersionSummary.model_validate(item) for item in detail.versions],
        active_version=VersionSummary.model_validate(active) if active else None,
        chunks=[ChunkSummary.model_validate(item) for item in detail.chunks],
    )


@router.post(
    "/documents/{document_id}/versions",
    response_model=DocumentUploadResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MANAGE],
)
async def upload_document_version(
    document_id: UUID,
    db: DBSession,
    current_user: CurrentUser,
    file: Annotated[UploadFile, File(description="新版本文件")],
):
    """上传新版本；新版本完成前旧版本继续参与检索。"""

    max_size = settings.KNOWLEDGE_MAX_FILE_SIZE_MB * 1024 * 1024
    data = await _read_upload(file, max_size)
    try:
        version = await knowledge_service.upload_new_version(
            db,
            get_storage(),
            tenant_id=current_user.tenant_id,
            document_id=document_id,
            filename=file.filename or "document",
            mime_type=file.content_type,
            data=data,
        )
    except knowledge_service.KnowledgeConflict as exc:
        # 文档不存在或已归档都按 404 处理，避免泄漏跨租户存在性。
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except (UploadValidationError, StorageError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    finally:
        await file.close()

    document = await knowledge_service.get_document(
        db, current_user.tenant_id, document_id
    )
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="文档不存在"
        )
    return DocumentUploadResponse(
        document=_summary(document),
        version=VersionSummary.model_validate(version),
    )


@router.post(
    "/documents/{document_id}/versions/{version_id}/retry",
    response_model=DocumentDetailResponse,
    dependencies=[MANAGE],
)
async def retry_document_version(
    document_id: UUID,
    version_id: UUID,
    db: DBSession,
    current_user: CurrentUser,
):
    """重新处理失败版本（不会创建新版本，也不会替换当前生效版本）。"""

    try:
        version = await knowledge_service.retry_version(
            db, current_user.tenant_id, document_id, version_id
        )
    except knowledge_service.KnowledgeConflict as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    if version is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="版本不存在"
        )
    detail = await knowledge_service.get_document_detail(
        db, current_user.tenant_id, document_id
    )
    if detail is None:  # pragma: no cover - 上面已确认存在
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="文档不存在"
        )
    active = detail.active_version
    return DocumentDetailResponse(
        document=_summary(
            detail.document,
            version_number=active.version_number if active else None,
            chunk_count=active.chunk_count if active else 0,
        ),
        versions=[VersionSummary.model_validate(item) for item in detail.versions],
        active_version=VersionSummary.model_validate(active) if active else None,
        chunks=[ChunkSummary.model_validate(item) for item in detail.chunks],
    )


@router.get("/documents/{document_id}/download")
async def download_document(
    document_id: UUID,
    db: DBSession,
    current_user: CurrentUser,
    version_id: Annotated[UUID | None, Query()] = None,
):
    """下载原始文件：必须经过权限校验，且只返回后端生成的安全文件名。"""

    target = await knowledge_service.get_version_for_download(
        db, current_user.tenant_id, document_id, version_id
    )
    if target is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="文件不存在"
        )
    document, version = target
    try:
        path = get_storage().path_for_download(version.storage_key)
    except StorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="文件不存在"
        ) from exc
    return FileResponse(
        path,
        media_type=document.mime_type,
        filename=document.filename,
    )


@router.delete(
    "/documents/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[MANAGE],
)
async def archive_document(
    document_id: UUID,
    db: DBSession,
    current_user: CurrentUser,
):
    """归档文档：立即退出检索，但保留文件与版本便于追溯。"""

    document = await knowledge_service.archive_document(
        db, current_user.tenant_id, document_id
    )
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="文档不存在"
        )
    return None

from datetime import datetime
from pydantic import BaseModel, Field


from app.core.signed_urls import SignedUrl, SignedUrlOpt
from app.schemas.tags import TagOut


class DocumentOut(BaseModel):
    id: int
    cabinet_id: int | None
    project_id: int | None
    title: str
    doc_type: str
    file_url: SignedUrl
    file_size_bytes: int
    mime_type: str
    requires_approval: bool
    is_internal: bool = False
    allow_telephony_answers: bool = False
    version: int
    tags: list[TagOut] = []
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class UserDocumentOut(BaseModel):
    id: int
    cabinet_id: int | None
    project_id: int | None
    title: str
    doc_type: str
    # null, если документ ограниченный (requires_approval): такие качаются
    # только через GET /documents/{id}/download с проверкой доступа, прямой
    # ссылки на /static/ у них нет вовсе — см. UserDocumentService.list_documents
    file_url: SignedUrlOpt
    file_size_bytes: int
    mime_type: str
    has_access: bool
    tags: list[TagOut] = []
    is_favorited: bool = False


class PhotoOut(BaseModel):
    id: int
    # ровно одно из двух заполнено
    cabinet_id: int | None = None
    project_id: int | None = None
    url: SignedUrl
    caption: str | None
    sort_order: int
    created_at: datetime

    model_config = {"from_attributes": True}


class PhotoUpdateIn(BaseModel):
    caption: str | None = Field(None, max_length=500)
    sort_order: int | None = Field(None, ge=0, le=9999)


class DocumentUpdateIn(BaseModel):
    requires_approval: bool | None = None
    is_internal: bool | None = None
    allow_telephony_answers: bool | None = None


class DocumentRequestCreateIn(BaseModel):
    user_message: str | None = Field(None, min_length=1, max_length=1000)


class DocumentRequestOut(BaseModel):
    id: int
    user_id: int
    user_full_name: str | None
    user_phone: str | None
    user_type: str | None
    organization_name: str | None
    user_is_verified: bool
    user_registered_at: datetime
    document_id: int | None
    cabinet_id: int | None
    project_id: int | None
    doc_type: str
    status: str
    user_message: str | None
    admin_response: str | None
    resolved_by_admin_id: int | None
    resolved_by_admin_name: str | None = None
    created_at: datetime
    resolved_at: datetime | None


class ApproveDocumentRequestIn(BaseModel):
    admin_response: str | None = Field(None, max_length=1000)


class RejectDocumentRequestIn(BaseModel):
    admin_response: str = Field(..., min_length=1, max_length=1000)

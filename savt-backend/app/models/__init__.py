from app.models.role import Role
from app.models.user import User
from app.models.refresh_token import RefreshToken
from app.models.phone_verification_code import PhoneVerificationCode
from app.models.cabinets import Cabinet
from app.models.cabinet_user_settings import CabinetUserSettings
from app.models.cabinet_block import CabinetBlock
from app.models.cabinet_photo import CabinetPhoto
from app.models.cabinet_addition_request import CabinetAdditionRequest
from app.models.user_cabinet import UserCabinet
from app.models.document import Document
from app.models.document_request import DocumentRequest
from app.models.document_access import DocumentAccess
from app.models.service_request import ServiceRequest
from app.models.chat import Chat
from app.models.message import Message
from app.models.message_attchment import MessageAttachment
from app.models.message_reaction import MessageReaction
from app.models.tag import Tag
from app.models.kbcategory import KbCategory
from app.models.kbarticle import KbArticle
from app.models.faq_category import FaqCategory
from app.models.faq_entry import FaqEntry
from app.models.device_token import DeviceToken
from app.models.notification_settings import NotificationSettings
from app.models.audit_log import AuditLog
from app.models.notification import Notification
from app.models.document_tag import DocumentTag
from app.models.kb_article_tag import KbArticleTag
from app.models.cabinet_tag import CabinetTag
from app.models.kb_article_attachment import KbArticleAttachment
from app.models.user_favorite import UserFavorite
from app.models.warranty_notif_log import ProjectWarrantyNotifLog, WarrantyNotifLog
from app.models.embedding import Embedding
from app.models.bot_reindex_job import BotReindexJob
from app.models.chat_user_settings import ChatUserSettings
from app.models.chat_pinned_message import ChatPinnedMessage
from app.models.pinned_chat import PinnedChat
from app.models.project import Project
from app.models.user_project import UserProject
from app.models.project_contact import ProjectContact
from app.models.messenger_link import MessengerLink
from app.models.phone_change_request import PhoneChangeRequest
from app.models.pending_registration import PendingRegistration
from app.models.registration_request import RegistrationRequest
from app.models.password_reset_request import PasswordResetRequest
from app.models.promo_message import PromoMessage
from app.models.promo_schedule_settings import PromoScheduleSettings
from app.models.register_definition import RegisterDefinition
from app.models.cabinet_register_override import CabinetRegisterOverride
from app.models.cabinet_telemetry_event import CabinetTelemetryEvent
from app.models.cabinet_register_state import CabinetRegisterState
from app.models.reclamation import Reclamation
from app.models.reclamation_attachment import ReclamationAttachment
from app.models.reclamation_bitrix_outbox import ReclamationBitrixOutbox
from app.models.upload_log import UploadLog
from app.models.bitrix_deal_sync_state import BitrixDealSyncState

__all__ = [
    "Role", "User", "RefreshToken", "PhoneVerificationCode",
    "Cabinet", "CabinetUserSettings", "CabinetBlock", "CabinetPhoto",
    "CabinetAdditionRequest", "UserCabinet",
    "Document", "DocumentRequest", "DocumentAccess", "ServiceRequest",
    "Chat", "Message", "MessageAttachment", "MessageReaction",
    "Tag", "KbCategory", "KbArticle", "FaqCategory", "FaqEntry",
    "DeviceToken", "NotificationSettings", "AuditLog", "Notification",
    "DocumentTag", "KbArticleTag", "CabinetTag", "KbArticleAttachment", "UserFavorite",
    "ProjectWarrantyNotifLog", "WarrantyNotifLog", "Embedding", "BotReindexJob",
    "ChatUserSettings", "ChatPinnedMessage", "PinnedChat",
    "Project", "UserProject", "ProjectContact",
    "MessengerLink", "PhoneChangeRequest", "PendingRegistration", "RegistrationRequest",
    "PasswordResetRequest", "PromoMessage", "PromoScheduleSettings",
    "RegisterDefinition", "CabinetRegisterOverride", "CabinetTelemetryEvent",
    "CabinetRegisterState", "Reclamation", "ReclamationAttachment", "ReclamationBitrixOutbox",
    "UploadLog", "BitrixDealSyncState",
]

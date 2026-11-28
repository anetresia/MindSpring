
from datetime import datetime
from typing import Literal, Optional

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    field_validator,
)


class ContactMessageCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    email: EmailStr
    subject: str = Field(min_length=1, max_length=150)
    message: str = Field(min_length=1, max_length=5000)

    @field_validator("name", "subject", "message")
    @classmethod
    def validate_text(cls, value: str) -> str:
        value = value.strip()

        if not value:
            raise ValueError("This field is required")

        return value


class ContactMessageResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    email: EmailStr
    subject: str
    message: str
    status: str
    created_at: datetime
    admin_reply: Optional[str] = None
    replied_at: Optional[datetime] = None


EmailStatus = Literal["not_applicable", "unknown", "sending", "accepted", "failed", "uncertain"]


class ContactReplyDelivery(BaseModel):
    reply_revision: int
    email_status: EmailStatus
    email_attempt_count: int
    last_email_attempt_at: AwareDatetime | None = None
    smtp_accepted_at: AwareDatetime | None = None
    can_resend: bool = False
    retry_available_at: AwareDatetime | None = None
    reason: str | None = None


class AdminContactMessageResponse(ContactMessageResponse, ContactReplyDelivery):
    pass


class ContactReplyResendRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reply_revision: int = Field(ge=0, le=4294967295)


class ContactReplyResendResponse(ContactReplyDelivery):
    contact_message_id: int
    attempt_id: int
    attempt_status: EmailStatus


class AdminContactReplyRequest(BaseModel):
    admin_reply: str = Field(min_length=1, max_length=5000)
    reply_revision: int | None = Field(default=None, ge=0, le=4294967295)


class AdminContactReplyResponse(ContactReplyDelivery):
    message: str
    contact_message_id: int
    status: str
    admin_reply: str
    replied_at: datetime | None
    notification_created: bool
    skipped: bool = False


from sqlalchemy import (
    Column, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text,
)
from sqlalchemy.dialects import mysql
from sqlalchemy.sql import func

from app.database import Base

_reply_revision_type = Integer().with_variant(mysql.INTEGER(unsigned=True), "mysql")
_attempt_timestamp_type = DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql")


class ContactMessage(Base):
    __tablename__ = "contact_messages"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)

    name = Column(String(100), nullable=False)
    email = Column(String(150), nullable=False, index=True)
    subject = Column(String(150), nullable=False)
    message = Column(Text, nullable=False)

    status = Column(String(20), nullable=False, default="Unread")

    # Admin reply details
    admin_reply = Column(Text, nullable=True)
    replied_at = Column(DateTime, nullable=True)
    reply_revision = Column(_reply_revision_type, nullable=False, server_default=text("0"))

    created_at = Column(
        DateTime,
        nullable=False,
        server_default=func.now()
    )


class ContactReplyEmailAttempt(Base):
    __tablename__ = "contact_reply_email_attempts"
    __table_args__ = (
        UniqueConstraint("contact_message_id", "reply_revision", "attempt_number"),
        UniqueConstraint("contact_message_id", "reply_revision", "idempotency_key"),
        Index("ix_contact_reply_email_attempts_contact_started", "contact_message_id", "started_at"),
        {"mysql_engine": "InnoDB"},
    )

    id = Column(
        Integer().with_variant(mysql.BIGINT(unsigned=True), "mysql"),
        primary_key=True,
    )
    contact_message_id = Column(
        Integer, ForeignKey("contact_messages.id", ondelete="CASCADE"), nullable=False
    )
    reply_revision = Column(_reply_revision_type, nullable=False)
    attempt_number = Column(Integer, nullable=False)
    status = Column(String(16), nullable=False)
    started_at = Column(_attempt_timestamp_type, nullable=False)
    expires_at = Column(_attempt_timestamp_type, nullable=False)
    finished_at = Column(_attempt_timestamp_type)
    smtp_accepted_at = Column(_attempt_timestamp_type)
    retry_available_at = Column(_attempt_timestamp_type)
    failure_code = Column(String(32))
    requested_by_admin_id = Column(Integer, nullable=False)
    idempotency_key = Column(String(36).with_variant(mysql.CHAR(36), "mysql"))

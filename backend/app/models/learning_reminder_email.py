from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint

from app.database import Base


class LearningReminderEmail(Base):
    __tablename__ = "learning_reminder_emails"
    __table_args__ = (
        UniqueConstraint("learning_session_id", "threshold", name="uq_learning_reminder_threshold"),
        Index("ix_learning_reminder_pending", "status", "available_at"),
        {"mysql_engine": "InnoDB"},
    )

    id = Column(Integer, primary_key=True)
    learning_session_id = Column(
        Integer, ForeignKey("learning_sessions.session_id", ondelete="CASCADE"), nullable=False
    )
    threshold = Column(Integer, nullable=False)
    status = Column(String(16), nullable=False)
    attempts = Column(Integer, nullable=False, default=0)
    available_at = Column(DateTime, nullable=False)
    expires_at = Column(DateTime, nullable=False)
    claimed_at = Column(DateTime)
    provider_message_id = Column(String(255))

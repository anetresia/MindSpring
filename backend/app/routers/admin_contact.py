import math
from collections import defaultdict
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.contact_message import ContactMessage
from app.models.user import User
from app.routers.auth import get_current_admin
from app.schemas.contact_message import (
    AdminContactMessageResponse,
    AdminContactReplyRequest,
    AdminContactReplyResponse,
    ContactMessageResponse,
    ContactReplyDelivery,
    ContactReplyResendRequest,
    ContactReplyResendResponse,
)
from app.services import contact_reply_delivery as delivery
from app.services import notification_service


router = APIRouter(
    prefix="/admin/contact-messages",
    tags=["Admin Contact Messages"],
)


@router.get("/", response_model=list[AdminContactMessageResponse])
def get_all_contact_messages(
    db: Session = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    messages = db.query(ContactMessage).order_by(ContactMessage.created_at.desc()).all()
    now = delivery.utc_now()
    attempts_by_contact = defaultdict(list)
    for attempt in delivery.tracked_attempts(db, now):
        attempts_by_contact[attempt.contact_message_id].append(attempt)

    return [
        {
            **ContactMessageResponse.model_validate(message).model_dump(),
            **delivery.delivery_summary(message, attempts_by_contact[message.id], now),
            "replied_at": delivery.as_utc(message.replied_at),
        }
        for message in messages
    ]


def _locked_contact(db, message_id):
    contact = delivery.lock_contact(db, message_id)
    if contact is None:
        raise HTTPException(404, "Contact message not found.")
    return contact


def _conflict(reason, summary=None):
    detail = {"reason": reason}
    if summary is not None:
        detail["delivery"] = ContactReplyDelivery(**summary).model_dump(mode="json")
    return HTTPException(409, detail)


def _database_unavailable(db):
    db.rollback()
    return HTTPException(503, {"reason": "database_outcome_unconfirmed"})


@router.put("/{message_id}/reply", response_model=AdminContactReplyResponse)
def reply_to_contact_message(
    message_id: int,
    reply_data: AdminContactReplyRequest,
    db: Session = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    admin_reply = reply_data.admin_reply.strip()
    if not admin_reply:
        raise HTTPException(400, "Reply cannot be empty.")

    try:
        contact = _locked_contact(db, message_id)
        now = delivery.utc_now()
        attempts = delivery.tracked_attempts(db, now, message_id, lock=True)
        summary = delivery.delivery_summary(contact, attempts, now)
        if reply_data.reply_revision is not None and reply_data.reply_revision != contact.reply_revision:
            raise _conflict("stale_reply_revision", summary)

        if contact.status == "Replied" and contact.admin_reply == admin_reply:
            return {
                **summary,
                "message": "This reply was already saved.",
                "contact_message_id": message_id,
                "status": contact.status,
                "admin_reply": contact.admin_reply,
                "replied_at": delivery.as_utc(contact.replied_at),
                "notification_created": False,
                "skipped": True,
            }
        if summary["email_status"] == "sending":
            raise _conflict("attempt_in_progress", summary)

        contact.admin_reply = admin_reply
        contact.replied_at = now
        contact.status = "Replied"
        contact.reply_revision += 1
        revision = contact.reply_revision
        recipient, name = contact.email, contact.name
        attempt_id = delivery.reserve_attempt(db, contact, 1, admin.user_id, now)
        parent = (
            db.query(User)
            .filter(func.lower(User.email) == recipient.lower(), User.role == "Parent")
            .first()
        )
        if parent:
            notification_service.create_notification(
                db=db,
                parent_id=parent.user_id,
                notification_type="CONTACT_REPLY",
                title="Reply to your contact message",
                message=f"Admin replied to your message '{contact.subject}': {admin_reply}",
                channel="DASHBOARD",
            )
            # The helper commits the reservation and opens a read transaction on refresh.
            db.rollback()
        else:
            db.commit()

        summary, _ = delivery.dispatch_attempt(
            db, message_id, attempt_id, recipient, name, admin_reply,
            now + delivery.ATTEMPT_TIMEOUT,
        )
    except SQLAlchemyError:
        raise _database_unavailable(db) from None

    if summary["reply_revision"] != revision:
        raise _conflict("stale_reply_revision", summary)
    return {
        **summary,
        "message": "Admin reply saved successfully.",
        "contact_message_id": message_id,
        "status": "Replied",
        "admin_reply": admin_reply,
        "replied_at": delivery.as_utc(now),
        "notification_created": parent is not None,
    }


@router.post("/{message_id}/reply/resend-email", response_model=ContactReplyResendResponse)
def resend_contact_reply_email(
    message_id: int,
    resend: ContactReplyResendRequest,
    response: Response,
    idempotency_key: UUID = Header(alias="Idempotency-Key"),
    db: Session = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    key = str(idempotency_key)
    try:
        contact = _locked_contact(db, message_id)
        now = delivery.utc_now()
        attempts = delivery.tracked_attempts(db, now, message_id, lock=True)
        summary = delivery.delivery_summary(contact, attempts, now)
        if resend.reply_revision != contact.reply_revision:
            raise _conflict("stale_reply_revision", summary)
        for attempt in attempts:
            if attempt.reply_revision == resend.reply_revision and attempt.idempotency_key == key:
                outcome = delivery.attempt_status(attempt, now)
                if outcome == "sending":
                    response.status_code = 202
                return {
                    **summary,
                    "contact_message_id": message_id,
                    "attempt_id": attempt.id,
                    "attempt_status": outcome,
                }

        if not summary["can_resend"]:
            reason = summary["reason"] or summary["email_status"]
            if reason == "sending":
                reason = "attempt_in_progress"
            retry_at = summary["retry_available_at"]
            if retry_at is not None:
                seconds = max(1, math.ceil((retry_at - delivery.as_utc(now)).total_seconds()))
                raise HTTPException(
                    429, {"reason": reason}, headers={"Retry-After": str(seconds)}
                )
            raise _conflict(reason, summary)

        recipient, name, reply = contact.email, contact.name, contact.admin_reply
        attempt_id = delivery.reserve_attempt(
            db, contact, summary["email_attempt_count"] + 1, admin.user_id, now, key
        )
        db.commit()
        summary, outcome = delivery.dispatch_attempt(
            db, message_id, attempt_id, recipient, name, reply,
            now + delivery.ATTEMPT_TIMEOUT,
        )
    except SQLAlchemyError:
        raise _database_unavailable(db) from None

    return {
        **summary,
        "contact_message_id": message_id,
        "attempt_id": attempt_id,
        "attempt_status": outcome,
    }

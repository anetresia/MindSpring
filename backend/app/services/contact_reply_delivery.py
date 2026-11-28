import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.models.contact_message import ContactMessage, ContactReplyEmailAttempt
from app.services.email_service import EmailDeliveryError, send_contact_reply_email


logger = logging.getLogger(__name__)
ATTEMPT_TIMEOUT = timedelta(minutes=5)
COOLDOWNS = (timedelta(minutes=1), timedelta(minutes=5))
RESEND_WINDOW = timedelta(days=1)
RESEND_LIMIT = 5


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def as_utc(value):
    return value.replace(tzinfo=timezone.utc) if value is not None else None


def attempt_status(attempt, now):
    if attempt.status == "sending" and attempt.expires_at <= now:
        return "uncertain"
    return attempt.status


def lock_contact(db: Session, message_id: int):
    return db.scalar(
        select(ContactMessage)
        .where(ContactMessage.id == message_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def tracked_attempts(db: Session, now, contact_id=None, *, lock=False):
    attempt = ContactReplyEmailAttempt
    query = select(attempt).join(ContactMessage).where(
        or_(
            attempt.reply_revision == ContactMessage.reply_revision,
            and_(
                attempt.idempotency_key.is_not(None),
                attempt.started_at > now - RESEND_WINDOW,
            ),
        )
    )
    if contact_id is not None:
        query = query.where(attempt.contact_message_id == contact_id)
    if lock:
        # A locking read sees commits newer than the authentication query's snapshot.
        query = query.with_for_update().execution_options(populate_existing=True)
    return db.scalars(query.order_by(attempt.id)).all()


def delivery_summary(contact, attempts, now):
    current = [item for item in attempts if item.reply_revision == contact.reply_revision]
    latest = current[-1] if current else None
    result = {
        "reply_revision": contact.reply_revision,
        "email_status": "unknown" if contact.admin_reply else "not_applicable",
        "email_attempt_count": len(current),
        "last_email_attempt_at": None,
        "smtp_accepted_at": None,
        "can_resend": False,
        "retry_available_at": None,
        "reason": None,
    }
    if latest is None:
        return result

    current_status = attempt_status(latest, now)
    result.update(
        email_status=current_status,
        last_email_attempt_at=as_utc(latest.started_at),
        smtp_accepted_at=as_utc(latest.smtp_accepted_at),
    )
    if current_status != "failed":
        return result

    if latest.retry_available_at is None:
        result["reason"] = latest.failure_code
        return result
    if len(current) > len(COOLDOWNS):
        result["reason"] = "attempt_limit"
        return result

    available_at = latest.retry_available_at
    recent_resends = sorted(
        item.started_at
        for item in attempts
        if item.idempotency_key is not None and item.started_at > now - RESEND_WINDOW
    )
    if len(recent_resends) >= RESEND_LIMIT:
        available_at = max(available_at, recent_resends[-RESEND_LIMIT] + RESEND_WINDOW)
        result["reason"] = "rate_limit"
    elif available_at > now:
        result["reason"] = "cooldown"

    result["can_resend"] = available_at <= now
    if not result["can_resend"]:
        result["retry_available_at"] = as_utc(available_at)
    return result


def reserve_attempt(db, contact, number, admin_id, now, key=None):
    attempt = ContactReplyEmailAttempt(
        contact_message_id=contact.id,
        reply_revision=contact.reply_revision,
        attempt_number=number,
        status="sending",
        started_at=now,
        expires_at=now + ATTEMPT_TIMEOUT,
        requested_by_admin_id=admin_id,
        idempotency_key=key,
    )
    db.add(attempt)
    db.flush()
    return attempt.id


def dispatch_attempt(db, message_id, attempt_id, recipient, name, reply, expires_at):
    outcome = "uncertain"
    failure = "outcome_unknown"
    retryable = False
    accepted_at = None
    if utc_now() < expires_at:
        try:
            accepted_at = send_contact_reply_email(recipient, name, reply)
            outcome, failure = "accepted", None
        except EmailDeliveryError as exc:
            outcome = "uncertain" if exc.uncertain else "failed"
            failure, retryable = exc.code, exc.retryable
        except Exception:
            # Unknown failures cannot establish that the provider did not accept the email.
            logger.warning("Unknown contact email outcome for attempt %s", attempt_id)

    now = utc_now()
    contact = lock_contact(db, message_id)
    attempt = db.scalar(
        select(ContactReplyEmailAttempt)
        .where(ContactReplyEmailAttempt.id == attempt_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    attempt.status = outcome
    attempt.finished_at = now
    attempt.smtp_accepted_at = accepted_at.replace(tzinfo=None) if accepted_at else None
    attempt.failure_code = failure
    if retryable:
        cooldown_index = min(attempt.attempt_number, len(COOLDOWNS)) - 1
        attempt.retry_available_at = now + COOLDOWNS[cooldown_index]
    db.flush()
    attempts = tracked_attempts(db, now, message_id, lock=True)
    result = delivery_summary(contact, attempts, now)
    db.commit()
    return result, outcome

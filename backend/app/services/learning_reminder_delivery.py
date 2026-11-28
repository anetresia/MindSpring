import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update

from app.database import SessionLocal
from app.models.learning_reminder_email import LearningReminderEmail
from app.models.learning_session import LearningSession
from app.models.user import User
from app.services.email_service import EmailDeliveryError, send_learning_reminder_email
from app.services.learning_session_service import REMINDER_THRESHOLDS


logger = logging.getLogger(__name__)
CLAIM_TIMEOUT = timedelta(minutes=1)
RETRY_DELAY = timedelta(seconds=15)
MAX_ATTEMPTS = 2


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def dispatch_one(sessions):
    now = utc_now()
    reminder = LearningReminderEmail
    with sessions.begin() as db:
        # A crashed claimant may already have submitted the message.
        for status, condition, outcome in (
            ("sending", reminder.claimed_at <= now - CLAIM_TIMEOUT, "uncertain"),
            ("pending", reminder.expires_at <= now, "expired"),
        ):
            ids = db.scalars(select(reminder.id).where(reminder.status == status, condition).limit(25))
            for id in ids:
                db.execute(update(reminder).where(
                    reminder.id == id, reminder.status == status, condition
                ).values(status=outcome))

        item = db.execute(
            select(reminder.id, reminder.threshold, reminder.attempts, reminder.expires_at, User.email)
            .join(LearningSession, LearningSession.session_id == reminder.learning_session_id)
            .join(User, User.user_id == LearningSession.parent_id)
            .where(reminder.status == "pending", reminder.available_at <= now, reminder.expires_at > now)
            .order_by(reminder.available_at, reminder.id)
            .limit(1)
        ).first()
        if item is None:
            return False
        id, threshold, attempts, expires_at, recipient = item
        claimed = db.execute(
            update(reminder)
            .where(
                reminder.id == id, reminder.status == "pending",
                reminder.attempts == attempts, reminder.available_at <= now, reminder.expires_at > now,
            )
            .values(status="sending", claimed_at=now, attempts=attempts + 1)
        )
        if claimed.rowcount != 1:
            return False

    result = {"status": "uncertain"}
    try:
        if utc_now() >= expires_at:
            result = {"status": "expired"}
        elif threshold in (300, 60):
            _, title, message = REMINDER_THRESHOLDS[threshold]
            _, message_id = send_learning_reminder_email(recipient, title, message)
            result = {"status": "accepted", "provider_message_id": message_id}
    except EmailDeliveryError as exc:
        if not exc.uncertain:
            result = {"status": "failed"}
            available_at = utc_now() + RETRY_DELAY
            if exc.retryable and attempts + 1 < MAX_ATTEMPTS and available_at < expires_at:
                result = {"status": "pending", "available_at": available_at, "claimed_at": None}
    except Exception:
        logger.warning("Unconfirmed learning reminder outcome for queue item %s", id)

    with sessions.begin() as db:
        db.execute(update(reminder).where(
            reminder.id == id, reminder.status == "sending", reminder.attempts == attempts + 1
        ).values(**result))
    return True


async def run_dispatcher(stop):
    while not stop.is_set():
        delay = 2
        try:
            if await asyncio.to_thread(dispatch_one, SessionLocal):
                continue
        except Exception:
            logger.warning("Learning reminder dispatcher is temporarily unavailable")
            delay = 30
        try:
            await asyncio.wait_for(stop.wait(), timeout=delay)
        except TimeoutError:
            pass


@asynccontextmanager
async def learning_reminder_lifespan(app):
    stop = asyncio.Event()
    worker = asyncio.create_task(run_dispatcher(stop))
    try:
        yield
    finally:
        stop.set()
        await worker

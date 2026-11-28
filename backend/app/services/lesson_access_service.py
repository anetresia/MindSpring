import hashlib
import hmac
import json

from fastapi import HTTPException

from app.models.child import Child
from app.models.child_selected_topic import ChildSelectedTopic
from app.models.learning_session import LearningSession
from app.models.lesson import Lesson
from app.models.subscription.subscription_credit import SubscriptionCredit
from app.models.subscription.subscription_payment import SubscriptionPayment
from app.models.subscription.video_history import VideoHistory
from app.models.user import User
from app.services import learning_session_service as learning
from app.services.subscription_service import get_active_subscription, lock_parent_subscriptions


def require_selected_topic(db, child_id, topic_id, *, lock=False):
    selection = db.query(ChildSelectedTopic.child_id).filter_by(
        child_id=child_id, topic_id=topic_id
    )
    if lock:
        selection = selection.with_for_update()
    selected = selection.first()
    if selected is None:
        raise HTTPException(403, "This lesson is not available for this child")


def require_child_lesson(db, parent_id, child_id, lesson_id):
    child = db.query(Child).filter_by(child_id=child_id, parent_id=parent_id).first()
    if child is None:
        raise HTTPException(404, "Child not found")
    lesson = db.get(Lesson, lesson_id)
    if lesson is None:
        raise HTTPException(404, "Lesson not found")
    require_selected_topic(db, child_id, lesson.topic_id)
    return child, lesson


def _require_learning_time(db, child, *, running, lock=False):
    now = learning.get_current_time()
    daily_session = db.query(LearningSession).filter_by(
        child_id=child.child_id, parent_id=child.parent_id, learning_date=now.date()
    )
    if lock:
        # Read current committed state and serialize with heartbeat updates
        # through the activity commit.
        daily_session = daily_session.populate_existing().with_for_update()
    session = daily_session.first()
    elapsed = 0
    active = bool(session and session.is_active and session.last_heartbeat_at)
    if active:
        elapsed = max(0, int((now - session.last_heartbeat_at).total_seconds()))
    limit = child.daily_learning_limit * 60
    used = (session.total_seconds if session else 0) + min(elapsed, learning.MAX_HEARTBEAT_GAP_SECONDS)
    if (session and session.limit_reached) or used >= limit:
        raise HTTPException(403, "Daily learning limit reached.")
    if running and (not active or elapsed > learning.MAX_HEARTBEAT_GAP_SECONDS):
        raise HTTPException(403, "Start or resume the learning session before continuing.")


def require_premium_access(db, child, *, lock=False, running=False, lock_learning_session=False):
    subscription = get_active_subscription(db, child.parent_id, lock=lock, mark_expired=False)
    if subscription is None or subscription.plan.plan_type not in {"INDIVIDUAL", "FAMILY"}:
        raise HTTPException(403, "An active paid subscription is required.")
    paid = db.query(SubscriptionPayment.payment_id).filter(
        SubscriptionPayment.parent_id == child.parent_id,
        SubscriptionPayment.subscription_id == subscription.subscription_id,
        SubscriptionPayment.status == "SUCCESS",
        SubscriptionPayment.amount_lkr > 0,
    )
    credits = db.query(SubscriptionCredit.remaining_credits).filter_by(
        subscription_id=subscription.subscription_id
    )
    if lock:
        paid = paid.with_for_update()
        credits = credits.with_for_update()
    if paid.first() is None:
        raise HTTPException(403, "An active paid subscription is required.")
    credit = credits.first()
    if credit is None or credit.remaining_credits < 1:
        raise HTTPException(403, "No video credits remain.")
    _require_learning_time(db, child, running=running, lock=lock_learning_session)
    return subscription.subscription_id


def validate_child_media(db, claims):
    parent_id, child_id, lesson_id, subscription_id = claims
    parent = db.get(User, parent_id)
    if parent is None or parent.role != "Parent":
        raise HTTPException(403, "Media access denied.")
    child, lesson = require_child_lesson(db, parent_id, child_id, lesson_id)
    current_subscription = require_premium_access(db, child, running=True) if lesson.is_premium else None
    if current_subscription != subscription_id:
        raise HTTPException(403, "Playback access changed. Request a new link.")
    return lesson.video_url


def _completion_history(db, child, lesson, key):
    if not key.strip() or len(key) > 255:
        raise HTTPException(400, "Invalid completion attempt key.")
    # Serialize premium completions with plan changes, including when a key is new.
    lock_parent_subscriptions(db, child.parent_id)
    history = db.query(VideoHistory).filter_by(idempotency_key=key).populate_existing().with_for_update().first()
    if history is not None and (
        history.parent_id, history.child_id, history.lesson_id
    ) != (child.parent_id, child.child_id, lesson.lesson_id):
        raise HTTPException(409, "Completion attempt key is already in use.")
    return history


def _require_current_attempt(db, child, history, *, lock_learning_session=False):
    subscription_id = require_premium_access(
        db, child, lock=True, running=True, lock_learning_session=lock_learning_session,
    )
    if history is not None and history.subscription_id != subscription_id:
        raise HTTPException(409, "This attempt belongs to a different subscription.")


def authorize_video_completion(db, child, lesson, key):
    require_selected_topic(db, child.child_id, lesson.topic_id)
    history = _completion_history(db, child, lesson, key)
    if history is None or not history.credit_deducted:
        _require_current_attempt(db, child, history)


def prepare_premium_activity(db, child, lesson, key, mode, answers):
    history = _completion_history(db, child, lesson, key)
    # A locking read sees committed removals even after the initial eligibility
    # check opened a snapshot, and holds the selection through activity commit.
    require_selected_topic(db, child.child_id, lesson.topic_id, lock=True)
    try:
        encoded = json.dumps([mode, answers], sort_keys=True, separators=(",", ":"), allow_nan=False)
    except ValueError:
        raise HTTPException(400, "Invalid activity answers.") from None
    fingerprint = hashlib.sha256(encoded.encode()).hexdigest()
    if history is not None and history.activity_completed_at is not None:
        if (
            history.activity_result is None
            or not history.activity_request_hash
            or not hmac.compare_digest(history.activity_request_hash, fingerprint)
        ):
            raise HTTPException(409, "The stored activity does not match this retry.")
        result = history.activity_result
        if mode == "voice":
            # The exact request was verified. Restore its display text without retaining
            # a second copy of a child's transcript in the database.
            transcripts = {int(answer["question_id"]): answer["transcript"].strip() for answer in answers}
            result = {
                **result,
                "results": [
                    {**item, "transcript": transcripts[item["question_id"]]}
                    for item in result["results"]
                ],
            }
        return fingerprint, result
    _require_current_attempt(db, child, history, lock_learning_session=True)
    return fingerprint, None


def save_premium_activity_result(db, history_id, fingerprint, result):
    if fingerprint is not None:
        history = db.get(VideoHistory, history_id)
        history.activity_request_hash = fingerprint
        history.activity_result = {
            **result,
            "results": [
                {key: value for key, value in item.items() if key != "transcript"}
                for item in result["results"]
            ],
        }

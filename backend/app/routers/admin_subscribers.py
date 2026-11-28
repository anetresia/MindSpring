
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends
from sqlalchemy import String, and_, case, cast, func, or_
from sqlalchemy.orm import Session, joinedload

from app.database import get_db
from app.models.user import User
from app.models.subscription.parent_subscription import ParentSubscription
from app.models.subscription.subscription_credit import SubscriptionCredit
from app.models.subscription.subscription_payment import SubscriptionPayment
from app.models.subscription.subscription_plan import SubscriptionPlan
from app.routers.auth import get_current_admin
from app.services.subscription_service import get_current_time


router = APIRouter(
    prefix="/admin/subscriptions",
    tags=["Admin - Subscribers"],
)


def _payment_totals(db: Session):
    payment = SubscriptionPayment
    return {
        row.status: (row.count, row.amount)
        for row in db.query(
            payment.status,
            func.count().label("count"),
            func.sum(payment.amount_lkr).label("amount"),
        ).group_by(payment.status)
    }


def _gross_revenue(totals):
    return str(totals.get("SUCCESS", (0, Decimal("0.00")))[1])


@router.get("/overview")
def get_subscription_overview(
    db: Session = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    payment = SubscriptionPayment
    subscription = ParentSubscription
    paid_parents = (
        db.query(func.count(func.distinct(payment.parent_id)))
        .filter(payment.status == "SUCCESS", payment.amount_lkr > 0)
    )
    active_paid_parents = paid_parents.join(
        subscription,
        and_(
            payment.subscription_id == subscription.subscription_id,
            payment.parent_id == subscription.parent_id,
        ),
    ).filter(
        subscription.status == "ACTIVE",
        or_(subscription.expires_at.is_(None), subscription.expires_at > get_current_time()),
    )
    return {
        "total_paid_subscribers": paid_parents.scalar(),
        "active_paid_subscribers": active_paid_parents.scalar(),
        "cancelled_subscriptions": db.query(func.count(subscription.subscription_id))
        .filter(subscription.status == "CANCELLED").scalar(),
        "total_revenue_lkr": _gross_revenue(_payment_totals(db)),
    }


@router.get("/subscribers")
def get_all_subscribers(
    db: Session = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    subscriptions = (
        db.query(ParentSubscription)
        .options(
            joinedload(ParentSubscription.parent),
            joinedload(ParentSubscription.plan),
            joinedload(ParentSubscription.subscription_credit),
            joinedload(ParentSubscription.payments),
        )
        .order_by(ParentSubscription.created_at.desc())
        .all()
    )

    subscribers = []
    now = get_current_time()

    for subscription in subscriptions:
        parent = subscription.parent
        plan = subscription.plan
        credit = subscription.subscription_credit

        payments = sorted(
            subscription.payments,
            key=lambda payment: payment.created_at,
            reverse=True,
        )

        payment_history = []

        for payment in payments:
            payment_history.append({
                "payment_id": payment.payment_id,
                "amount_lkr": payment.amount_lkr,
                "currency": payment.currency,
                "provider": payment.provider,
                "status": payment.status,
                "created_at": payment.created_at,
                "verified_at": payment.verified_at,
            })

        subscribers.append({
            "subscription_id": subscription.subscription_id,

            "parent": {
                "user_id": parent.user_id,
                "name": parent.name,
                "email": parent.email,
                "phone": parent.phone,
            } if parent else None,

            "plan": {
                "plan_id": plan.plan_id,
                "plan_code": plan.plan_code,
                "plan_name": plan.plan_name,
                "plan_type": plan.plan_type,
                "price_lkr": plan.price_lkr,
                "video_credits": plan.video_credits,
                "max_children": plan.max_children,
            } if plan else None,

            "credits": {
                "total": credit.total_credits,
                "used": credit.used_credits,
                "remaining": credit.remaining_credits,
            } if credit else {
                "total": 0,
                "used": 0,
                "remaining": 0,
            },

            "status": (
                "EXPIRED"
                if subscription.status == "ACTIVE"
                and subscription.expires_at is not None
                and subscription.expires_at <= now
                else subscription.status
            ),
            "starts_at": subscription.starts_at,
            "expires_at": subscription.expires_at,
            "created_at": subscription.created_at,

            "payments": payment_history,
            "latest_payment": payment_history[0] if payment_history else None,
        })

    return {
        "total": len(subscribers),
        "active": sum(1 for s in subscribers if s["status"] == "ACTIVE"),
        "pending": sum(1 for s in subscribers if s["status"] == "PENDING"),
        "expired": sum(1 for s in subscribers if s["status"] == "EXPIRED"),
        "cancelled": sum(1 for s in subscribers if s["status"] == "CANCELLED"),
        "subscribers": subscribers,
    }


@router.get("/transactions", tags=["Admin - Transactions"])
def get_transactions(
    search: str = "",
    status: Literal["SUCCESS", "FAILED", "PENDING", "CANCELLED"] | None = None,
    db: Session = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    payment = SubscriptionPayment
    payment_date = func.coalesce(payment.verified_at, payment.created_at)

    totals = _payment_totals(db)
    summary = {
        "total_transactions": sum(count for count, _ in totals.values()),
        "successful_transactions": totals.get("SUCCESS", (0, 0))[0],
        "failed_transactions": totals.get("FAILED", (0, 0))[0],
        "pending_transactions": totals.get("PENDING", (0, 0))[0],
        "cancelled_transactions": totals.get("CANCELLED", (0, 0))[0],
        "total_revenue_lkr": _gross_revenue(totals),
    }

    subscription = ParentSubscription
    transactions = (
        db.query(
            payment.payment_id,
            User.name.label("parent_name"),
            User.email.label("parent_email"),
            SubscriptionPlan.plan_name,
            payment.amount_lkr,
            payment.currency,
            payment.provider,
            payment.status,
            payment.created_at,
            payment.verified_at,
            payment_date.label("payment_date"),
            case(
                (
                    and_(subscription.status == "ACTIVE", subscription.expires_at <= get_current_time()),
                    "EXPIRED",
                ),
                else_=subscription.status,
            ).label("subscription_status"),
            subscription.expires_at,
            func.coalesce(SubscriptionCredit.total_credits, 0).label("total_credits"),
            func.coalesce(SubscriptionCredit.used_credits, 0).label("used_credits"),
            SubscriptionCredit.remaining_credits,
        )
        .select_from(payment)
        .outerjoin(User, payment.parent_id == User.user_id)
        .outerjoin(
            subscription,
            and_(
                payment.subscription_id == subscription.subscription_id,
                payment.parent_id == subscription.parent_id,
            ),
        )
        .outerjoin(SubscriptionPlan, ParentSubscription.plan_id == SubscriptionPlan.plan_id)
        .outerjoin(SubscriptionCredit, subscription.subscription_id == SubscriptionCredit.subscription_id)
    )

    term = search.strip().lower()
    if term:
        transactions = transactions.filter(or_(
            func.lower(User.name).contains(term, autoescape=True),
            func.lower(User.email).contains(term, autoescape=True),
            cast(payment.payment_id, String).contains(term, autoescape=True),
        ))
    if status:
        transactions = transactions.filter(payment.status == status)

    return {
        "summary": summary,
        "transactions": [
            {**row._mapping, "amount_lkr": str(row.amount_lkr)}
            for row in transactions.order_by(payment_date.desc(), payment.payment_id.desc())
        ],
    }

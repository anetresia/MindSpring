
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import and_, case, func, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.routers.parent import get_current_parent
from app.models.user import User
from app.models.subscription.parent_subscription import ParentSubscription
from app.models.subscription.subscription_credit import SubscriptionCredit
from app.models.subscription.subscription_payment import SubscriptionPayment
from app.models.subscription.subscription_plan import SubscriptionPlan
from app.schemas.subscription.subscription_payment import (
    ManageSubscriptionRequest,
    ParentTransactionResponse,
)

from app.services.subscription_service import (
    PaidSubscriptionNotFound,
    get_active_subscription,
    manage_paid_subscription,
)


router = APIRouter(
    prefix="/subscriptions",
    tags=["Parent Subscription"],
)


@router.get("/my-transactions/", response_model=list[ParentTransactionResponse])
def get_my_transactions(
    db: Session = Depends(get_db),
    current_parent: User = Depends(get_current_parent),
):
    payment = SubscriptionPayment
    subscription = ParentSubscription
    purchase_date = case(
        (payment.status == "SUCCESS", func.coalesce(payment.verified_at, payment.created_at)),
    )
    statement = (
        select(
            payment.payment_id,
            subscription.subscription_id,
            SubscriptionPlan.plan_name,
            purchase_date.label("purchase_date"),
            payment.created_at,
            payment.amount_lkr,
            payment.currency,
            payment.status.label("payment_status"),
            subscription.status.label("subscription_status"),
            subscription.expires_at,
            SubscriptionCredit.remaining_credits,
        )
        .select_from(payment)
        .outerjoin(
            subscription,
            and_(
                payment.subscription_id == subscription.subscription_id,
                payment.parent_id == subscription.parent_id,
            ),
        )
        .outerjoin(SubscriptionPlan, subscription.plan_id == SubscriptionPlan.plan_id)
        .outerjoin(SubscriptionCredit, subscription.subscription_id == SubscriptionCredit.subscription_id)
        .where(payment.parent_id == current_parent.user_id)
        .order_by(func.coalesce(purchase_date, payment.created_at).desc(), payment.payment_id.desc())
    )
    return db.execute(statement).mappings().all()


@router.post("/my-subscription/{subscription_id}/manage/")
def manage_my_subscription(
    subscription_id: int,
    request: ManageSubscriptionRequest,
    db: Session = Depends(get_db),
    current_parent: User = Depends(get_current_parent),
):
    try:
        updated_status = manage_paid_subscription(
            db,
            current_parent.user_id,
            subscription_id,
            request.action,
            request.expected_active_subscription_id,
        )
        db.commit()
    except PaidSubscriptionNotFound as exc:
        db.rollback()
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        db.rollback()
        raise HTTPException(409, str(exc)) from None

    return {"subscription_id": subscription_id, "status": updated_status}


# ==========================================
# GET CURRENT PARENT SUBSCRIPTION
# ==========================================

@router.get("/my-subscription/")
def get_my_subscription(
    db: Session = Depends(get_db),
    current_parent: User = Depends(get_current_parent),
):
    """
    Return the current parent's active subscription,
    plan details and video credit balance.
    """

    subscription = get_active_subscription(
        db=db,
        parent_id=current_parent.user_id,
    )

    if not subscription:
        return {
            "success": True,
            "has_subscription": False,
            "message": "No active subscription found.",
            "subscription": None,
        }

    # Get subscription plan details.
    plan = subscription.plan

    # Get credit balance.
    credit = (
        db.query(SubscriptionCredit)
        # filter endaa condition kudukuthu
        .filter(
            SubscriptionCredit.subscription_id
            == subscription.subscription_id
        )
        .first()
    )

    if not credit:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Subscription credit record not found.",
        )

    return {
        "success": True,
        "has_subscription": True,

        "subscription": {
            "subscription_id": subscription.subscription_id,
            "parent_id": subscription.parent_id,
            "plan_id": subscription.plan_id,
            "status": subscription.status,
            "starts_at": subscription.starts_at,
            "expires_at": subscription.expires_at,
            "created_at": subscription.created_at,

            "plan": {
                "plan_id": plan.plan_id,
                "plan_code": plan.plan_code,
                "plan_name": plan.plan_name,
                "plan_type": plan.plan_type,
                "video_credits": plan.video_credits,
                "max_children": plan.max_children,
                "price_lkr": str(plan.price_lkr),
                "billing_type": plan.billing_type,
                "validity_days": plan.validity_days,
            },

            "credits": {
                "total_credits": credit.total_credits,
                "used_credits": credit.used_credits,
                "remaining_credits": credit.remaining_credits,
            },
        },
    }

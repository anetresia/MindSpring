import importlib
import sys
import unittest
from datetime import datetime
from decimal import Decimal
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import Boolean, Column, Integer, String, create_engine
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import StaticPool


Base = declarative_base()
PATH = "/subscriptions/my-transactions/"


class User(Base):
    __tablename__ = "user"
    user_id = Column(Integer, primary_key=True)
    name = Column(String)
    email = Column(String)
    phone = Column(String)


class Child(Base):
    __tablename__ = "child"
    child_id = Column(Integer, primary_key=True)
    parent_id = Column(Integer, nullable=False)


class Notification(Base):
    __tablename__ = "test_subscription_notifications"
    notification_id = Column(Integer, primary_key=True)
    parent_id = Column(Integer)
    child_id = Column(Integer)
    subscription_id = Column(Integer)
    notification_type = Column(String)
    channel = Column(String)
    title = Column(String)
    message = Column(String)
    is_read = Column(Boolean)


def stub(name, **attributes):
    module = ModuleType(name)
    vars(module).update(attributes)
    return module


def fixture_identity(authorization: str | None = Header(default=None)):
    identities = {
        "parent-1": ("Parent", 1),
        "parent-2": ("Parent", 2),
        "parent-3": ("Parent", 3),
        "admin": ("Admin", 4),
    }
    if authorization not in identities:
        raise HTTPException(401)
    role, user_id = identities[authorization]
    return SimpleNamespace(role=role, user_id=user_id)


def fixture_admin(user=Depends(fixture_identity)):
    if user.role != "Admin":
        raise HTTPException(403)
    return user


class ParentTransactionsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Import the real role guard, router and payment models with no MySQL,
        # application startup, or Stripe integration.
        replacements = {
            "app.database": stub("app.database", Base=Base, get_db=lambda: None),
            "app.models.user": stub("app.models.user", User=User),
            "app.models.child": stub("app.models.child", Child=Child),
            "app.models.lesson": stub("app.models.lesson", Lesson=object),
            "app.models.lesson_attempt": stub("app.models.lesson_attempt", LessonAttempt=object),
            "app.routers.auth": stub(
                "app.routers.auth", get_current_user=fixture_identity, get_current_admin=fixture_admin
            ),
            "app.services.parent_service": stub("app.services.parent_service"),
            "app.models.subscription.video_history": stub(
                "app.models.subscription.video_history", VideoHistory=object
            ),
            "app.models.subscription.notification": stub(
                "app.models.subscription.notification", Notification=Notification
            ),
        }
        with patch.dict(sys.modules, replacements):
            cls.routes = importlib.import_module("app.routers.subscription.parent_subscription")
            cls.service = importlib.import_module("app.services.subscription_service")
            cls.admin_routes = importlib.import_module("app.routers.admin_subscribers")

    def setUp(self):
        engine = create_engine(
            "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
        )
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        sessions = sessionmaker(engine)
        self.sessions = sessions

        def get_db():
            with sessions() as db:
                yield db

        app = FastAPI()
        app.include_router(self.routes.router)
        app.include_router(self.admin_routes.router)
        app.dependency_overrides[self.routes.get_db] = get_db
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

        def day(number):
            return datetime(2025, 1, number)

        plan = self.routes.SubscriptionPlan.__table__
        subscription = self.routes.ParentSubscription.__table__
        payment = self.routes.SubscriptionPayment.__table__
        with engine.begin() as db:
            db.execute(User.__table__.insert(), [{"user_id": i} for i in (1, 2, 3, 4)])
            db.execute(Child.__table__.insert(), {"child_id": 1, "parent_id": 1})
            db.execute(plan.insert(), [
                dict(plan_id=i, plan_code=f"PLAN-{i}", plan_name=name, plan_type="INDIVIDUAL",
                     video_credits=10, max_children=1, price_lkr=Decimal("3000.00"),
                     billing_type="ONE_TIME")
                for i, name in [(1, "Learning Pack"), (2, "Other Parent Plan")]
            ])
            db.execute(subscription.insert(), [
                dict(subscription_id=i, parent_id=parent_id, plan_id=plan_id,
                     status=status, expires_at=expiry)
                for i, parent_id, plan_id, status, expiry in [
                    (1, 1, 1, "ACTIVE", None),
                    (2, 1, 1, "PENDING", None),
                    (3, 1, 1, "CANCELLED", None),
                    (4, 1, 1, "EXPIRED", day(9)),
                    (5, 2, 2, "ACTIVE", None),
                ]
            ])
            db.execute(payment.insert(), [
                dict(payment_id=i, parent_id=parent_id, subscription_id=subscription_id,
                     provider="STRIPE", idempotency_key=f"private-{i}",
                     amount_lkr=Decimal("1234.50"), currency="LKR", status=status,
                     created_at=day(created), verified_at=day(verified) if verified else None)
                for i, parent_id, subscription_id, status, created, verified in [
                    (1, 1, 1, "SUCCESS", 1, 6),
                    (2, 1, 2, "PENDING", 5, None),
                    (3, 1, 3, "FAILED", 5, None),
                    (4, 1, None, "CANCELLED", 4, None),
                    (5, 1, 4, "SUCCESS", 2, None),
                    (6, 2, 5, "SUCCESS", 7, None),
                    (7, 1, 5, "FAILED", 3, None),
                ]
            ])
            db.execute(self.routes.SubscriptionCredit.__table__.insert(), {
                "subscription_id": 1, "total_credits": 10, "used_credits": 6, "remaining_credits": 4,
            })

    def transactions(self, identity):
        return self.client.get(PATH, headers={"Authorization": identity})

    def test_parent_only_and_empty_history(self):
        self.assertEqual(self.client.get(PATH).status_code, 401)
        self.assertEqual(self.transactions("admin").status_code, 403)
        self.assertEqual(self.transactions("parent-3").json(), [])

    def test_all_payment_statuses_and_newest_first(self):
        response = self.transactions("parent-1")
        self.assertEqual(response.status_code, 200, response.text)
        rows = response.json()
        self.assertEqual([row["payment_id"] for row in rows], [1, 3, 2, 4, 7, 5])
        self.assertEqual(
            {row["payment_status"] for row in rows},
            {"SUCCESS", "PENDING", "FAILED", "CANCELLED"},
        )
        self.assertEqual(rows[0], {
            "payment_id": 1,
            "subscription_id": 1,
            "plan_name": "Learning Pack",
            "purchase_date": "2025-01-06T00:00:00",
            "created_at": "2025-01-01T00:00:00",
            "amount_lkr": "1234.50",
            "currency": "LKR",
            "payment_status": "SUCCESS",
            "subscription_status": "ACTIVE",
            "expires_at": None,
            "remaining_credits": 4,
        })
        self.assertIsNone(rows[1]["purchase_date"])
        self.assertEqual(rows[-1]["purchase_date"], "2025-01-02T00:00:00")
        self.assertEqual(rows[-1]["expires_at"], "2025-01-09T00:00:00")

    def test_transaction_and_linked_plan_isolation(self):
        parent_two = self.client.get(PATH, params={"parent_id": 1}, headers={
            "Authorization": "parent-2",
        })
        self.assertEqual([row["payment_id"] for row in parent_two.json()], [6])
        rows = self.transactions("parent-1").json()
        for payment_id in (4, 7):
            row = next(row for row in rows if row["payment_id"] == payment_id)
            self.assertIsNone(row["plan_name"])
            self.assertIsNone(row["subscription_status"])
            self.assertIsNone(row["expires_at"])

    def manage(self, subscription_id, action, *, identity="parent-1", expected=None):
        return self.client.post(
            f"/subscriptions/my-subscription/{subscription_id}/manage/",
            headers={"Authorization": identity},
            json={"action": action, "expected_active_subscription_id": expected},
        )

    def add_purchase(self, subscription_id, *, status="CANCELLED", remaining=3, expires=None):
        with self.sessions.begin() as db:
            db.add(self.routes.ParentSubscription(
                subscription_id=subscription_id, parent_id=1, plan_id=1,
                status=status, expires_at=expires,
            ))
            db.flush()
            db.add(self.routes.SubscriptionPayment(
                parent_id=1, subscription_id=subscription_id, amount_lkr=Decimal("100.00"),
                status="PENDING" if status == "PENDING" else "SUCCESS",
                provider="STRIPE", provider_payment_id=f"checkout-{subscription_id}",
                idempotency_key=f"extra-{subscription_id}", currency="LKR",
            ))
            if status != "PENDING":
                db.add(self.routes.SubscriptionCredit(
                    subscription_id=subscription_id, total_credits=10,
                    used_credits=10 - remaining, remaining_credits=remaining,
                ))

    def test_cancel_and_reactivate_preserve_payment_and_credits(self):
        result = self.manage(1, "cancel")
        self.assertEqual(result.json(), {"subscription_id": 1, "status": "CANCELLED"})
        self.assertEqual(self.manage(1, "cancel").status_code, 409)
        self.assertEqual(self.manage(1, "reactivate").json()["status"], "ACTIVE")
        self.assertEqual(self.manage(1, "reactivate").status_code, 409)
        row = next(row for row in self.transactions("parent-1").json() if row["payment_id"] == 1)
        self.assertEqual((row["payment_status"], row["remaining_credits"]), ("SUCCESS", 4))
        with self.sessions() as db:
            self.assertEqual(db.query(self.routes.SubscriptionPayment).count(), 7)
            credit = db.query(self.routes.SubscriptionCredit).filter_by(subscription_id=1).one()
            self.assertEqual((credit.total_credits, credit.used_credits, credit.remaining_credits), (10, 6, 4))

    def test_switch_rejects_stale_confirmation_and_preserves_one_active_plan(self):
        self.add_purchase(10)
        self.assertEqual(self.manage(10, "reactivate").status_code, 409)
        self.assertEqual(self.manage(10, "switch", expected=5).status_code, 409)
        self.assertEqual(self.manage(10, "switch", expected=1).json()["status"], "ACTIVE")
        with self.sessions() as db:
            active = db.query(self.routes.ParentSubscription).filter_by(parent_id=1, status="ACTIVE").one()
            self.assertEqual(active.subscription_id, 10)
            self.assertEqual(db.get(self.routes.ParentSubscription, 1).status, "CANCELLED")
            self.assertEqual(db.query(self.routes.SubscriptionCredit).count(), 2)
        self.assertEqual(self.manage(1, "switch", expected=10).status_code, 200)

    def test_management_rejects_other_parents_unpaid_expired_and_empty_plans(self):
        self.add_purchase(10, expires=datetime(2020, 1, 1))
        self.add_purchase(11, remaining=0)
        self.assertEqual(self.manage(1, "cancel", identity="admin").status_code, 403)
        self.assertEqual(self.manage(1, "cancel", identity="parent-2").status_code, 404)
        self.assertEqual(self.manage(3, "reactivate").status_code, 404)
        self.assertEqual(self.manage(10, "switch", expected=1).status_code, 409)
        self.assertEqual(self.manage(11, "switch", expected=1).status_code, 409)

    def test_stripe_activation_uses_shared_lock_and_does_not_duplicate_credits(self):
        self.add_purchase(10)
        self.add_purchase(11, status="PENDING")
        with patch.object(
            self.service, "lock_parent_subscriptions", wraps=self.service.lock_parent_subscriptions
        ) as lock:
            self.assertEqual(self.manage(10, "switch", expected=1).status_code, 200)
            for replay in (False, True):
                with self.sessions.begin() as db:
                    result = self.service.complete_stripe_payment(
                        db, checkout_session_id="checkout-11", amount_total=10000,
                        currency="lkr", payment_status="paid", parent_id=1,
                    )
                self.assertEqual(result["already_processed"], replay)
            self.assertEqual([call.args[1] for call in lock.call_args_list], [1, 1, 1])
        with self.sessions() as db:
            active = db.query(self.routes.ParentSubscription).filter_by(parent_id=1, status="ACTIVE").one()
            self.assertEqual(active.subscription_id, 11)
            self.assertEqual(db.get(self.routes.ParentSubscription, 10).status, "CANCELLED")
            credit = db.query(self.routes.SubscriptionCredit).filter_by(subscription_id=11).one()
            self.assertEqual(credit.remaining_credits, 10)
            self.assertEqual(db.query(Notification).count(), 1)

    def test_admin_overview_counts_distinct_paid_parents_and_excludes_expired_plans(self):
        path = "/admin/subscriptions/overview"
        self.assertEqual(self.client.get(path).status_code, 401)
        self.assertEqual(self.client.get(path, headers={"Authorization": "parent-1"}).status_code, 403)
        self.add_purchase(10)
        self.add_purchase(11, status="ACTIVE", expires=datetime(2000, 1, 1))
        with self.sessions.begin() as db:
            db.get(self.routes.ParentSubscription, 5).expires_at = datetime(2000, 1, 1)

        def overview():
            response = self.client.get(path, headers={"Authorization": "admin"})
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        self.assertEqual(overview(), {
            "total_paid_subscribers": 2,
            "active_paid_subscribers": 1,
            "cancelled_subscriptions": 2,
            "total_revenue_lkr": "3903.50",
        })
        self.assertEqual(self.manage(1, "cancel").status_code, 200)
        self.assertEqual(overview()["active_paid_subscribers"], 0)
        self.assertEqual(self.manage(10, "reactivate").status_code, 200)
        self.assertEqual(overview()["active_paid_subscribers"], 1)
        self.assertEqual(overview()["total_revenue_lkr"], "3903.50")

    def test_admin_history_includes_unlinked_payments_and_keeps_global_summary(self):
        path = "/admin/subscriptions/transactions"
        headers = {"Authorization": "admin"}
        self.assertEqual(self.client.get(path, headers={"Authorization": "parent-1"}).status_code, 403)
        self.assertEqual(self.manage(1, "cancel").status_code, 200)
        with self.sessions.begin() as db:
            db.get(self.routes.ParentSubscription, 5).expires_at = datetime(2000, 1, 1)
        response = self.client.get(path, headers=headers)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        rows = {row["payment_id"]: row for row in body["transactions"]}
        self.assertEqual(set(rows), set(range(1, 8)))
        self.assertEqual(rows[1]["status"], "SUCCESS")
        self.assertEqual(rows[1]["subscription_status"], "CANCELLED")
        self.assertEqual(rows[1]["remaining_credits"], 4)
        self.assertEqual(rows[6]["subscription_status"], "EXPIRED")
        self.assertEqual(rows[6]["expires_at"], "2000-01-01T00:00:00")
        self.assertEqual(rows[4]["status"], "CANCELLED")
        self.assertIsNone(rows[4]["subscription_status"])
        self.assertIsNone(rows[4]["remaining_credits"])
        self.assertEqual(rows[4]["currency"], "LKR")
        self.assertEqual(rows[4]["created_at"], "2025-01-04T00:00:00")
        self.assertIsNone(rows[4]["verified_at"])
        filtered = self.client.get(path, params={"status": "FAILED"}, headers=headers).json()
        self.assertEqual(filtered["summary"], body["summary"])
        self.assertEqual({row["payment_id"] for row in filtered["transactions"]}, {3, 7})

import requests
import sys
import unittest
from datetime import datetime, timedelta
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import Column, Integer, String, create_engine, select
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateTable


Base = declarative_base()


class User(Base):
    __tablename__ = "test_users"
    user_id = Column(Integer, primary_key=True)
    email = Column(String)
    role = Column(String)


class Notification(Base):
    __tablename__ = "test_notifications"
    id = Column(Integer, primary_key=True)
    parent_id = Column(Integer)
    child_id = Column(Integer)
    subscription_id = Column(Integer)
    notification_type = Column(String)
    channel = Column(String)
    title = Column(String)
    message = Column(String)


def module(name, **attributes):
    stub = ModuleType(name)
    vars(stub).update(attributes)
    return stub


def brevo_response(status=201):
    return Mock(status_code=status, json=lambda: {"messageId": "fixture-message"})


class ContactReplyEmailTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        def deny_admin():
            raise HTTPException(403, "Admin required")

        # The application's database and auth modules never load their configuration.
        with patch.dict(sys.modules, {
            "app.database": module("app.database", Base=Base, get_db=lambda: None),
            "app.routers.auth": module("app.routers.auth", get_current_admin=deny_admin),
            "app.models.user": module("app.models.user", User=User),
            "app.models.subscription.notification": module(
                "app.models.subscription.notification", Notification=Notification
            ),
        }), patch("dotenv.load_dotenv"):
            from app.models.contact_message import ContactMessage, ContactReplyEmailAttempt
            from app.routers import admin_contact
            from app.services import contact_reply_delivery, email_service

        cls.router = admin_contact
        cls.delivery = contact_reply_delivery
        cls.email_service = email_service
        cls.contact = ContactMessage
        cls.attempt = ContactReplyEmailAttempt

    def setUp(self):
        engine = create_engine(
            "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
        )
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.session = sessionmaker(engine)
        self.now = datetime(2026, 11, 24, 10)
        self.start_patch(self.delivery, "utc_now", side_effect=lambda: self.now)
        settings = {
            "BREVO_API_KEY": "fixture-token",
            "BREVO_SENDER_EMAIL": "sender@example.com",
            "BREVO_SENDER_NAME": "MindSpring",
        }
        self.start_patch(
            self.email_service.os, "getenv",
            side_effect=lambda name, default=None: settings.get(name, default),
        )
        self.send = self.start_patch(
            self.email_service.requests, "post", return_value=brevo_response()
        )
        self.app = FastAPI()
        self.app.include_router(self.router.router)

        def get_session():
            with self.session() as db:
                yield db

        self.app.dependency_overrides[self.router.get_db] = get_session
        self.app.dependency_overrides[self.router.get_current_admin] = (
            lambda: SimpleNamespace(user_id=9)
        )
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)
        with self.session.begin() as db:
            db.add(User(user_id=1, email="PARENT@example.com", role="Parent"))
            db.add_all([
                self.contact(name="Parent", email="parent@example.com", subject="Question", message="Body"),
                self.contact(name="Visitor", email="visitor@example.com", subject="Question", message="Body"),
                self.contact(
                    name="Historical", email="old@example.com", subject="Question",
                    message="Body", status="Replied", admin_reply="Old reply", replied_at=self.now,
                ),
            ])

    def start_patch(self, target, name, **kwargs):
        patcher = patch.object(target, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def save_reply(self, contact_id=1, reply="Saved reply", revision=0):
        return self.client.put(
            f"/admin/contact-messages/{contact_id}/reply",
            json={"admin_reply": reply, "reply_revision": revision},
        )

    def resend(self, contact_id=1, revision=1, key=None):
        return self.client.post(
            f"/admin/contact-messages/{contact_id}/reply/resend-email",
            json={"reply_revision": revision},
            headers={"Idempotency-Key": str(key or uuid4())},
        )

    def persisted(self, contact_id=1):
        response = self.client.get("/admin/contact-messages/")
        self.assertEqual(response.status_code, 200, response.text)
        return next(contact for contact in response.json() if contact["id"] == contact_id)

    def temporarily_reject(self):
        self.send.return_value = brevo_response(429)

    def test_parent_retry_does_not_change_reply_or_notify_again(self):
        def verify_commit(_, *, json, **kwargs):
            with self.session() as db:
                self.assertEqual(db.get(self.contact, 1).admin_reply, "Saved reply")
                self.assertEqual(db.query(Notification).count(), 1)
                self.assertEqual(db.scalar(select(self.attempt)).status, "sending")
            self.assertEqual(json["to"], [{"email": "parent@example.com"}])
            self.assertIn("Dear Parent,", json["textContent"])
            return brevo_response(429)

        self.send.side_effect = verify_commit
        response = self.save_reply()
        self.assertEqual(response.status_code, 200, response.text)
        before = self.persisted()
        self.assertEqual(before["email_status"], "failed")
        too_soon = self.resend()
        self.assertEqual(too_soon.status_code, 429)
        self.assertEqual(too_soon.headers["Retry-After"], "60")
        self.now += timedelta(minutes=1)
        self.assertTrue(self.persisted()["can_resend"])
        self.send.side_effect = None
        key = uuid4()
        accepted = self.resend(key=key)
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual(accepted.json()["attempt_status"], "accepted")
        self.assertEqual(self.resend(key=key).json(), accepted.json())
        self.assertEqual(self.resend().status_code, 409)
        after = self.persisted()
        self.assertEqual(after["email_attempt_count"], 2)
        self.assertIsNotNone(after["smtp_accepted_at"])
        for field in ("admin_reply", "replied_at", "reply_revision"):
            self.assertEqual(after[field], before[field])
        self.assertEqual(self.send.call_count, 2)
        with self.session() as db:
            notification = db.query(Notification).one()
            self.assertEqual(notification.notification_type, "CONTACT_REPLY")

    def test_repeated_failures_stop_at_attempt_limit(self):
        self.temporarily_reject()
        self.assertEqual(self.save_reply(2).json()["email_status"], "failed")
        self.now += timedelta(minutes=1)
        self.assertEqual(self.resend(2).json()["email_attempt_count"], 2)
        self.now += timedelta(minutes=4)
        self.assertEqual(self.resend(2).status_code, 429)
        self.now += timedelta(minutes=1)
        self.assertEqual(self.resend(2).json()["email_attempt_count"], 3)
        self.assertEqual(self.resend(2).json()["detail"]["reason"], "attempt_limit")
        self.assertEqual(self.send.call_count, 3)
        with self.session() as db:
            self.assertEqual(db.query(Notification).count(), 0)

    def test_daily_limit_spans_reply_revisions(self):
        self.temporarily_reject()
        for revision in range(1, 7):
            self.assertEqual(
                self.save_reply(2, f"Reply {revision}", revision - 1).status_code, 200
            )
            self.now += timedelta(minutes=1)
            result = self.resend(2, revision)
            if revision < 6:
                self.assertEqual(result.status_code, 200, result.text)
            else:
                self.assertEqual(result.status_code, 429)
                self.assertEqual(result.json()["detail"]["reason"], "rate_limit")
        self.now += timedelta(days=1)
        self.assertEqual(self.resend(2, 6).status_code, 200)

    def test_interleaved_requests_cannot_send_during_an_active_resend(self):
        self.temporarily_reject()
        self.save_reply()
        self.now += timedelta(minutes=1)
        key = uuid4()

        def check_active(*args, **kwargs):
            self.assertEqual(self.resend(key=key).status_code, 202)
            self.assertEqual(self.resend().status_code, 409)
            self.assertEqual(self.save_reply(reply="Edit", revision=1).status_code, 409)
            return brevo_response()

        self.send.side_effect = check_active
        self.assertEqual(self.resend(key=key).json()["email_status"], "accepted")
        self.assertEqual(self.send.call_count, 2)
        self.send.side_effect = None
        self.send.return_value = brevo_response()
        self.assertEqual(self.save_reply(reply="Edit", revision=1).status_code, 200)
        self.assertEqual(self.resend(revision=1, key=key).status_code, 409)

    def test_historical_and_uncertain_replies_are_ineligible(self):
        historical = self.persisted(3)
        self.assertEqual(historical["email_status"], "unknown")
        self.assertEqual(historical["email_attempt_count"], 0)
        self.assertEqual(self.resend(3, 0).status_code, 409)
        self.assertTrue(self.save_reply(3, "Old reply").json()["skipped"])
        self.send.side_effect = requests.ReadTimeout("fixture detail")
        result = self.save_reply(2).json()
        self.assertEqual(result["email_status"], "uncertain")
        self.assertEqual(self.resend(2).status_code, 409)
        self.assertEqual(self.send.call_count, 1)

    def test_finalization_failure_expires_without_retry(self):
        real_lock = self.delivery.lock_contact
        submission_accepted = False

        def accept_before_database_failure(*args, **kwargs):
            nonlocal submission_accepted
            submission_accepted = True
            return brevo_response()

        def lock_until_accepted(*args):
            if submission_accepted:
                raise SQLAlchemyError
            return real_lock(*args)

        self.send.side_effect = accept_before_database_failure
        with patch.object(self.delivery, "lock_contact", side_effect=lock_until_accepted):
            self.assertEqual(self.save_reply(2).status_code, 503)
        self.assertEqual(self.persisted(2)["email_status"], "sending")
        self.now += self.delivery.ATTEMPT_TIMEOUT
        self.assertEqual(self.persisted(2)["email_status"], "uncertain")
        self.assertEqual(self.resend(2).status_code, 409)
        self.send.assert_called_once()

    def test_late_outcome_does_not_replace_current_revision(self):
        self.temporarily_reject()
        self.save_reply(2)
        self.now += timedelta(minutes=1)

        def finish_old_after_edit(_, *, json, **kwargs):
            if "Saved reply" in json["textContent"]:
                self.now += self.delivery.ATTEMPT_TIMEOUT
                edited = self.save_reply(2, "Edited text", revision=1)
                self.assertEqual(edited.status_code, 200, edited.text)
                return brevo_response()
            return brevo_response(429)

        self.send.side_effect = finish_old_after_edit
        result = self.resend(2).json()
        self.assertEqual(result["attempt_status"], "accepted")
        self.assertEqual(result["reply_revision"], 2)
        self.assertEqual(result["email_status"], "failed")
        self.assertEqual(self.persisted(2)["email_attempt_count"], 1)

    def test_permanent_rejection_and_otp_transport(self):
        self.send.return_value = brevo_response(400)
        self.assertEqual(self.save_reply(2).json()["email_status"], "failed")
        self.assertFalse(self.persisted(2)["can_resend"])
        self.assertEqual(self.resend(2).status_code, 409)
        self.send.return_value = brevo_response()
        self.assertEqual(self.save_reply().json()["email_status"], "accepted")
        self.email_service.send_otp_email("recipient@example.com", "012345", expiry_minutes=5)
        body = self.send.call_args.kwargs["json"]["textContent"]
        self.assertTrue("012345" in body and "5 minutes" in body)

    def test_no_send_if_commit_fails_and_no_resend_for_non_admin(self):
        with patch("sqlalchemy.orm.Session.commit", side_effect=SQLAlchemyError):
            self.assertEqual(self.save_reply(2).status_code, 503)
        self.assertIsNone(self.persisted(2)["admin_reply"])
        self.app.dependency_overrides.pop(self.router.get_current_admin)
        self.assertEqual(self.resend(2).status_code, 403)
        self.send.assert_not_called()

    def test_mysql_model_ddl_and_public_schema(self):
        table = str(CreateTable(self.attempt.__table__).compile(dialect=mysql.dialect()))
        self.assertIn("BIGINT UNSIGNED", table)
        self.assertIn("DATETIME(6)", table)
        self.assertIn("ENGINE=InnoDB", table)
        self.assertNotIn("reply_revision", self.router.ContactMessageResponse.model_fields)

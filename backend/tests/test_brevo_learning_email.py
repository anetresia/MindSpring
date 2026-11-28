import os
import re
import unittest
from datetime import timedelta
from unittest.mock import Mock, patch

import requests
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from tests import test_premium_playback as fixture


class BrevoLearningEmailTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.PremiumPlaybackTests.setUpClass()
        cls.addClassCleanup(fixture.PremiumPlaybackTests.doClassCleanups)
        from app.models.learning_reminder_email import LearningReminderEmail
        from app.models.subscription.notification import Notification
        from app.services import email_service, learning_reminder_delivery

        cls.reminder = LearningReminderEmail
        cls.notification = Notification
        cls.email = email_service
        cls.worker = learning_reminder_delivery

    def setUp(self):
        t = fixture.PremiumPlaybackTests()
        self.addCleanup(t.doCleanups)
        t.setUp()
        self.fixture = t
        self.sessions = t.sessions
        self.client = t.client
        self.patch(t.auth, "get_current_time", side_effect=lambda: t.now)
        self.patch(t.learning, "get_current_date", side_effect=lambda: t.now.date())
        settings = patch.dict(os.environ, {
            "BREVO_API_KEY": "fixture-only",
            "BREVO_SENDER_EMAIL": "sender@example.com",
            "BREVO_SENDER_NAME": "MindSpring",
        })
        settings.start()
        self.addCleanup(settings.stop)
        self.send = self.patch(self.email.requests, "post", return_value=self.response())

    def patch(self, obj, name, **kwargs):
        patcher = patch.object(obj, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    @staticmethod
    def response(status=201, body=None):
        return Mock(status_code=status, json=lambda: {"messageId": "fixture-id"} if body is None else body)

    def last_otp(self):
        return re.search(r"(?m)^\d{6}$", self.send.call_args.kwargs["json"]["textContent"])[0]

    def test_registration_resend_and_password_reset(self):
        payload = {
            "name": "Fixture Parent", "email": "isolated@example.com", "password": "Fixture-Test-123!"
        }
        self.assertEqual(self.client.post("/auth/send-otp", json=payload).status_code, 200)
        resend = "/auth/resend-otp?email=isolated@example.com"
        self.assertEqual(self.client.post(resend).status_code, 429)
        self.fixture.now += timedelta(seconds=self.fixture.auth.OTP_RESEND_COOLDOWN_SECONDS)
        self.assertEqual(self.client.post(resend).status_code, 200)
        result = self.client.post("/auth/verify-otp", json={"email": payload["email"], "otp": self.last_otp()})
        self.assertEqual(result.status_code, 200)

        request = {"email": payload["email"]}
        result = self.client.post("/auth/forgot-password", json=request)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["expires_in"], 300)
        self.assertIn("valid for 5 minutes.", self.send.call_args.kwargs["json"]["textContent"])
        verified = self.client.post("/auth/verify-reset-otp", json={**request, "otp": self.last_otp()})
        self.assertEqual(verified.status_code, 200)
        password = "Updated-Fixture-123!"
        reset = {
            "email": payload["email"], "new_password": password, "confirm_password": password,
            "reset_token": verified.json()["reset_token"],
        }
        self.assertEqual(self.client.post("/auth/reset-password", json=reset).status_code, 200)
        self.assertEqual(self.client.post("/auth/login", json={**request, "password": password}).status_code, 200)
        self.assertEqual(self.send.call_count, 3)

    def test_transport_errors_and_recipient_validation(self):
        for response, expected in ((400, (False, False)), (429, (True, False)), (503, (False, True))):
            self.send.return_value = self.response(response)
            with self.assertRaises(self.email.EmailDeliveryError) as error:
                self.email.send_learning_reminder_email("parent@example.com", "Title", "Body")
            self.assertEqual((error.exception.retryable, error.exception.uncertain), expected)
        self.send.reset_mock()
        with self.assertRaises(self.email.EmailDeliveryError):
            self.email.send_contact_reply_email("one@example.com, two@example.com", None, "Reply")
        self.send.assert_not_called()
        self.send.return_value = self.response(body={})
        with self.assertRaises(self.email.EmailDeliveryError) as error:
            self.email.send_otp_email("parent@example.com", "123456")
        self.assertTrue(error.exception.uncertain)
        request = self.send.call_args.kwargs
        self.assertEqual(request["json"]["sender"], {"email": "sender@example.com", "name": "MindSpring"})
        self.assertFalse(request["allow_redirects"])
        self.assertEqual(request["timeout"], (3, 5))

    def test_thresholds_refresh_next_day_and_delivery_failure(self):
        t = self.fixture
        def heartbeat():
            result = self.client.post("/learning-session/heartbeat", headers=t.parent_headers, json={"child_id": 1})
            self.assertEqual(result.status_code, 200)
            return result.json()

        t.replace("learning_sessions", total_seconds=295)
        t.now += timedelta(seconds=5)
        heartbeat()
        heartbeat()
        self.assertEqual(self.client.get("/learning-session/status/1", headers=t.parent_headers).status_code, 200)
        self.send.assert_not_called()
        self.assertTrue(self.worker.dispatch_one(self.sessions))
        self.assertFalse(self.worker.dispatch_one(self.sessions))
        self.assertEqual(self.send.call_count, 1)

        t.replace("learning_sessions", total_seconds=535)
        t.now += timedelta(seconds=5)
        heartbeat()
        self.send.side_effect = requests.ReadTimeout("fixture-only")
        self.assertTrue(self.worker.dispatch_one(self.sessions))
        self.assertFalse(self.worker.dispatch_one(self.sessions))
        t.replace("learning_sessions", total_seconds=595)
        t.now += timedelta(seconds=5)
        self.assertTrue(heartbeat()["limit_reached"])
        with self.sessions() as db:
            self.assertEqual(
                [(x.threshold, x.status) for x in db.scalars(select(self.reminder).order_by(self.reminder.id))],
                [(300, "accepted"), (60, "uncertain")],
            )
            self.assertEqual(set(db.scalars(select(self.notification.notification_type))), {
                "LEARNING_TIME_5_MIN", "LEARNING_TIME_1_MIN", "LEARNING_TIME_LIMIT",
            })
        t.now += timedelta(days=1)
        self.assertEqual(self.client.post("/learning-session/start", headers=t.parent_headers, json={"child_id": 1}).status_code, 200)
        with self.sessions.begin() as db:
            session = t.tables["learning_sessions"]
            db.execute(session.update().where(session.c.learning_date == t.now.date()).values(total_seconds=295))
        t.now += timedelta(seconds=5)
        heartbeat()
        with self.sessions() as db:
            self.assertEqual(len(list(db.scalars(select(self.reminder)))), 3)

    def test_crashed_claim_is_never_resent(self):
        now = self.worker.utc_now()
        with self.sessions.begin() as db:
            db.add(self.reminder(
                learning_session_id=1, threshold=300, status="sending", attempts=1,
                claimed_at=now - self.worker.CLAIM_TIMEOUT, available_at=now,
                expires_at=now + timedelta(minutes=2),
            ))
        self.assertFalse(self.worker.dispatch_one(self.sessions))
        self.send.assert_not_called()
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(self.reminder.status)), "uncertain")

    def test_registration_delivery_failure_keeps_existing_cleanup(self):
        self.send.return_value = self.response(503)
        result = self.client.post("/auth/send-otp", json={
            "name": "Fixture Parent", "email": "isolated@example.com", "password": "Fixture-Test-123!",
        })
        self.assertEqual(result.status_code, 503)
        self.assertEqual(self.fixture.count("otp_verifications"), 0)

    def test_queue_failure_does_not_roll_back_timer_or_dashboard_notification(self):
        t = self.fixture
        t.replace("learning_sessions", total_seconds=295)
        t.now += timedelta(seconds=5)
        original_query = Session.query

        def fail_outbox_query(db, *entities, **kwargs):
            if len(entities) == 1 and entities[0] is self.reminder.id:
                raise SQLAlchemyError("fixture-only")
            return original_query(db, *entities, **kwargs)

        with patch.object(Session, "query", fail_outbox_query), self.assertLogs(t.learning.__name__, "WARNING"):
            response = self.client.post(
                "/learning-session/heartbeat", headers=t.parent_headers, json={"child_id": 1}
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total_seconds"], 300)
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(self.notification.notification_type)), "LEARNING_TIME_5_MIN")
            self.assertIsNone(db.scalar(select(self.reminder.id)))
        self.send.assert_not_called()

    def test_retry_only_before_deadline_and_within_attempt_limit(self):
        now = self.worker.utc_now()
        with self.sessions.begin() as db:
            db.add_all([
                self.reminder(learning_session_id=1, threshold=300, status="pending",
                              available_at=now, expires_at=now + timedelta(minutes=2)),
                self.reminder(learning_session_id=1, threshold=60, status="pending",
                              available_at=now, expires_at=now - timedelta(seconds=1)),
            ])
        self.send.return_value = self.response(429)
        self.assertTrue(self.worker.dispatch_one(self.sessions))
        self.assertFalse(self.worker.dispatch_one(self.sessions))
        with patch.object(self.worker, "utc_now", return_value=now + self.worker.RETRY_DELAY + timedelta(seconds=2)):
            self.assertTrue(self.worker.dispatch_one(self.sessions))
            self.assertFalse(self.worker.dispatch_one(self.sessions))
        self.assertEqual(self.send.call_count, 2)
        with self.sessions() as db:
            self.assertEqual(dict(db.execute(select(self.reminder.threshold, self.reminder.status)).all()), {
                300: "failed", 60: "expired",
            })

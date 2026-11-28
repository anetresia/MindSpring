import importlib
import os
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import jwt
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from sqlalchemy import MetaData, create_engine, inspect
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


class PremiumPlaybackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Other tests stub app modules. Use a clean import with all startup I/O blocked.
        original_modules = patch.dict(sys.modules)
        original_modules.start()
        cls.addClassCleanup(original_modules.stop)
        for name in tuple(sys.modules):
            if name == "app" or name.startswith("app."):
                sys.modules.pop(name)
        environment = patch.dict(os.environ, {
            "JWT_SECRET_KEY": "isolated-tests-only-not-a-deployed-key",
            "GOOGLE_CLIENT_ID": "fixture-client",
            "GROQ_API_KEY": "fixture-key",
        })
        environment.start()
        cls.addClassCleanup(environment.stop)
        with patch("dotenv.load_dotenv"), patch.object(MetaData, "create_all"), patch.object(Path, "mkdir"), \
             patch.object(Engine, "connect", side_effect=AssertionError("Startup DB access blocked")):
            from app import main
            from app import database
            from app.services import media_service, subscription_service, learning_session_service
            from app.routers import auth
        cls.app = main.app
        cls.database = database
        cls.auth = auth
        cls.media = media_service
        cls.subscriptions = subscription_service
        cls.learning = learning_session_service

    def setUp(self):
        engine = create_engine(
            "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
        )
        self.addCleanup(engine.dispose)
        metadata = self.database.Base.metadata
        metadata.create_all(engine)
        self.sessions = sessionmaker(engine)
        self.tables = metadata.tables
        self.now = datetime(2026, 11, 25, 12)
        self.reference = "cloudinary:video:" + "a" * 32 + ".mp4"

        def patch_clock(module):
            mock = patch.object(module, "get_current_time", side_effect=lambda: self.now)
            mock.start()
            self.addCleanup(mock.stop)

        patch_clock(self.learning)
        patch_clock(self.subscriptions)
        # SQLite does not implement SELECT FOR UPDATE. Keep each request transaction
        # isolated on the shared test connection while exercising simultaneous callers.
        serial = threading.Lock()
        def isolated_db():
            with serial, self.sessions() as db:
                yield db

        self.app.dependency_overrides[self.database.get_db] = isolated_db
        self.addCleanup(self.app.dependency_overrides.clear)
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)
        for operation in ("connect", "raw_connection"):
            mock = patch.object(self.database.engine, operation, side_effect=AssertionError("App DB blocked"))
            mock.start()
            self.addCleanup(mock.stop)

        self.upstream = Mock()
        self.upstream.status_code = 206
        self.upstream.headers = {"Content-Range": "bytes 0-3/12", "Content-Length": "4"}
        self.upstream.iter_content.side_effect = lambda **_: iter([b"data"])
        for target, name, value in (
            (self.media, "_cloudinary", ("test", None, SimpleNamespace(
                cloudinary_url=lambda *a, **kw: ("https://example.com/mock", {}),
            ))),
            (self.media.requests, "request", self.upstream),
        ):
            mock = patch.object(target, name, return_value=value)
            started = mock.start()
            self.addCleanup(mock.stop)
            if target is self.media.requests:
                self.mock_request = started

        with self.sessions.begin() as db:
            for user_id, role in ((1, "Parent"), (2, "Parent"), (3, "Admin")):
                self.insert(db, "user", user_id=user_id, role=role, name="Fixture",
                            email=f"user{user_id}@example.com", password_hash="fixture")
            self.insert(db, "child", child_id=1, parent_id=1, child_name="Fixture",
                        date_of_birth=date(2018, 1, 1), communication_method="voice", daily_learning_limit=10)
            self.insert(db, "life_skill_category", category_id=1, category_name="Fixture")
            self.insert(db, "life_skill_topic", topic_id=1, category_id=1, topic_name="Selected")
            self.insert(db, "child_selected_topic", child_id=1, topic_id=1)
            self.insert(db, "lesson", lesson_id=1, topic_id=1, title="Premium",
                        video_url=self.reference, is_premium=True)
            self.insert(db, "lesson", lesson_id=2, topic_id=1, title="Free",
                        video_url="/uploads/videos/free.mp4", is_premium=False)
            self.insert(db, "question", question_id=1, lesson_id=1, question_text="Fixture",
                        answer_options=[{"id": "A", "answer_text": "yes"}], correct_answer="A")
            self.insert(db, "learning_sessions", child_id=1, parent_id=1,
                        learning_date=self.now.date(), total_seconds=20, is_active=True,
                        last_heartbeat_at=self.now, limit_reached=False)
            for index, plan in enumerate(self.subscriptions.SUBSCRIPTION_PLANS, 1):
                self.insert(db, "subscription_plans", plan_id=index, **plan)
            self.add_subscription(db, 1, 2, 1)
        self.parent_headers = self.headers(1, "Parent")

    def insert(self, db, table_name, **values):
        db.execute(self.tables[table_name].insert().values(**values))

    def replace(self, name, **values):
        with self.sessions.begin() as db:
            db.execute(self.tables[name].update().values(**values))

    def add_subscription(self, db, subscription_id, plan_id, remaining):
        self.insert(db, "parent_subscriptions", subscription_id=subscription_id, parent_id=1,
                    plan_id=plan_id, status="ACTIVE")
        self.insert(db, "subscription_credits", subscription_id=subscription_id,
                    total_credits=remaining, used_credits=0, remaining_credits=remaining)
        self.insert(db, "subscription_payments", parent_id=1, subscription_id=subscription_id,
                    provider="STRIPE", idempotency_key=f"payment-{subscription_id}",
                    amount_lkr=200, status="SUCCESS")

    def headers(self, user_id, role):
        token = self.auth.create_access_token(SimpleNamespace(
            user_id=user_id, email=f"user{user_id}@example.com", role=role
        ))
        return {"Authorization": "Bearer " + token}

    def playback(self, lesson_id=1, headers=None):
        return self.client.get(
            f"/admin/lessons/child/1/lessons/{lesson_id}/playback",
            headers=self.parent_headers if headers is None else headers,
        )

    def video_complete(self, key):
        return self.client.post("/admin/lessons/child/1/lessons/1/video-complete",
                                headers={**self.parent_headers, "Idempotency-Key": key})

    def activity(self, key, *, answer="A", voice=False):
        mode = "voice-complete" if voice else "check-answers"
        field = "transcript" if voice else "selected_answer"
        return self.client.post(f"/child/lessons/1/1/{mode}",
                                headers={**self.parent_headers, "Idempotency-Key": key},
                                json=[{"question_id": 1, field: answer}])

    def count(self, name):
        with self.sessions() as db:
            return len(db.execute(self.tables[name].select()).all())

    def credits(self):
        with self.sessions() as db:
            return db.execute(self.tables["subscription_credits"].select()).first().remaining_credits

    def test_paid_packages_free_plan_and_unpaid_proof(self):
        for plan_id in (2, 3, 4, 5):
            with self.subTest(plan=plan_id):
                self.replace("parent_subscriptions", plan_id=plan_id)
                self.assertEqual(self.playback().status_code, 200)
        self.replace("parent_subscriptions", plan_id=1)
        self.assertEqual(self.playback().status_code, 403)
        self.assertEqual(self.playback(2).json()["video_url"], "/uploads/videos/free.mp4")
        self.replace("parent_subscriptions", plan_id=2)
        self.replace("subscription_payments", status="FAILED")
        self.assertEqual(self.playback().status_code, 403)

    def test_expired_cancelled_zero_credit_and_daily_limit(self):
        self.replace("parent_subscriptions", expires_at=self.now - timedelta(seconds=1))
        self.assertEqual(self.playback().status_code, 403)
        with self.sessions() as db:
            self.assertEqual(db.execute(self.tables["parent_subscriptions"].select()).first().status, "ACTIVE")
        self.replace("parent_subscriptions", status="CANCELLED", expires_at=None)
        self.assertEqual(self.playback().status_code, 403)
        self.replace("parent_subscriptions", status="ACTIVE")
        self.replace("subscription_credits", remaining_credits=0, used_credits=1)
        self.assertEqual(self.playback().status_code, 403)
        self.replace("subscription_credits", remaining_credits=1, used_credits=0)
        self.replace("learning_sessions", total_seconds=599, last_heartbeat_at=self.now - timedelta(seconds=1))
        self.assertEqual(self.playback().status_code, 403)

    def test_ownership_topic_and_read_only_issuance(self):
        self.assertIn(self.playback(headers={}).status_code, (401, 403))
        self.assertEqual(self.playback(headers=self.headers(2, "Parent")).status_code, 404)
        with self.sessions.begin() as db:
            db.execute(self.tables["learning_sessions"].delete())
        link = self.playback().json()["video_url"]
        self.assertEqual(self.playback().status_code, 200)
        self.assertEqual(self.client.get(link).status_code, 403)
        self.assertEqual(self.count("learning_sessions"), 0)
        self.assertEqual(self.count("video_history"), 0)
        self.assertEqual(self.credits(), 1)
        with self.sessions.begin() as db:
            db.execute(self.tables["child_selected_topic"].delete())
        self.assertEqual(self.playback().status_code, 403)
        self.assertEqual(self.client.get(link).status_code, 403)

    def test_proxy_range_renewal_and_revocation(self):
        path = self.playback().json()["video_url"]
        response = self.client.get(path, headers={"Range": "bytes=0-3"})
        self.assertEqual((response.status_code, response.content), (206, b"data"))
        self.assertEqual(self.mock_request.call_args.kwargs["headers"]["Range"], "bytes=0-3")
        self.assertEqual(response.headers["Content-Range"], "bytes 0-3/12")
        self.assertEqual(self.client.get("/auth/media/invalid").status_code, 404)
        claims = jwt.decode(
            path.rsplit("/", 1)[1], self.media._media_key(), algorithms=["HS256"],
            audience=self.media._MEDIA_AUDIENCE,
        )
        self.assertEqual(claims["child_context"], [1, 1, 1, 1])
        claims["exp"] = int(time.time()) - 1
        expired = jwt.encode(claims, self.media._media_key(), algorithm="HS256")
        self.assertEqual(self.client.get("/auth/media/" + expired).status_code, 404)
        self.assertEqual(self.client.get(self.playback().json()["video_url"]).status_code, 206)
        self.replace("learning_sessions", limit_reached=True)
        self.assertEqual(self.client.get(path, headers={"Range": "bytes=0-3"}).status_code, 403)
        self.assertEqual(self.mock_request.call_count, 2)
        self.assertEqual(self.credits(), 1)

    def test_switch_revokes_link_and_incomplete_attempt(self):
        path = self.playback().json()["video_url"]
        self.assertEqual(self.video_complete("old-attempt").status_code, 200)
        self.replace("parent_subscriptions", status="CANCELLED")
        with self.sessions.begin() as db:
            self.add_subscription(db, 2, 4, 1)
        self.assertEqual(self.client.get(path, headers={"Range": "bytes=0-3"}).status_code, 403)
        self.assertEqual(self.activity("old-attempt").status_code, 409)
        renewed = self.playback()
        self.assertEqual(renewed.status_code, 200, renewed.text)
        self.assertEqual(self.client.get(renewed.json()["video_url"]).status_code, 206)

    def test_premium_quiz_and_activity_use_entitlement(self):
        path = "/child/lessons/1/1/questions"
        self.assertEqual(self.client.get(path, headers=self.parent_headers).status_code, 200)
        self.replace("parent_subscriptions", plan_id=1)
        self.assertEqual(self.client.get(path, headers=self.parent_headers).status_code, 403)
        self.assertEqual(self.activity("new").status_code, 403)
        self.assertEqual(self.activity("voice", answer="yes", voice=True).status_code, 403)
        self.assertEqual(self.video_complete("new").status_code, 403)
        self.assertEqual(self.count("video_history"), 0)

    def test_concurrent_retry_and_new_replay_attempt(self):
        first = self.video_complete("first")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(self.credits(), 1)
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(self.activity, ("first", "first")))
        self.assertTrue(all(r.status_code == 200 for r in responses), [r.text for r in responses])
        self.assertEqual(responses[0].json(), responses[1].json())
        self.assertEqual(self.credits(), 0)
        self.assertEqual(self.count("activity_response"), 1)
        self.assertEqual(self.count("lesson_attempt"), 1)
        self.assertEqual(self.count("reward_transaction"), 1)
        self.assertEqual(self.activity("first", answer="B").status_code, 409)
        self.assertEqual(self.video_complete("first").status_code, 200)
        self.assertEqual(self.video_complete("second").status_code, 403)
        self.replace("parent_subscriptions", status="CANCELLED")
        with self.sessions.begin() as db:
            self.add_subscription(db, 2, 3, 1)
        self.assertEqual(self.video_complete("second").status_code, 200)
        self.assertEqual(self.activity("second").status_code, 200)
        with self.sessions() as db:
            rows = db.execute(self.tables["subscription_credits"].select()).all()
            self.assertEqual([row.remaining_credits for row in rows], [0, 0])
        self.assertEqual(self.count("lesson_attempt"), 2)
        self.assertEqual(self.count("reward_transaction"), 1)

    def test_voice_retry_keeps_result_without_storing_raw_transcript(self):
        self.replace("question", question_type="Voice")
        self.assertEqual(self.video_complete("voice").status_code, 200)
        response = self.activity("voice", answer=" yes ", voice=True)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.activity("voice", answer=" yes ", voice=True).json(), response.json())
        with self.sessions() as db:
            row = db.execute(self.tables["video_history"].select()).one()
            self.assertNotIn("transcript", row.activity_result["results"][0])

    def test_two_attempts_cannot_spend_the_same_last_credit(self):
        for key in ("one", "two"):
            self.assertEqual(self.video_complete(key).status_code, 200)
        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = sorted(response.status_code for response in pool.map(self.activity, ("one", "two")))
        self.assertEqual(statuses, [200, 403])
        self.assertEqual(self.credits(), 0)
        self.assertEqual(self.count("lesson_attempt"), 1)
        self.assertEqual(self.count("activity_response"), 1)

    def test_admin_preview_and_free_follow_existing_paths(self):
        self.assertEqual(self.playback(2).json()["video_url"], "/uploads/videos/free.mp4")
        response = self.client.get("/admin/lessons/1", params={"playback": "true"},
                                   headers=self.headers(3, "Admin"))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.client.get(response.json()["video_url"]).status_code, 206)

    def test_migration_upgrade_and_rollback_on_disposable_schema(self):
        migration = importlib.import_module("migrations.versions.ea92c4a761df_add_activity_retry_result")
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        with engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE video_history (history_id INTEGER PRIMARY KEY)")
            conn.exec_driver_sql("INSERT INTO video_history VALUES (1)")
            with Operations.context(MigrationContext.configure(conn)):
                migration.upgrade()
                self.assertEqual(conn.exec_driver_sql("SELECT * FROM video_history").one(), (1, None, None))
                migration.downgrade()
            self.assertEqual([c["name"] for c in inspect(conn).get_columns("video_history")], ["history_id"])
            self.assertEqual(conn.exec_driver_sql("SELECT * FROM video_history").one(), (1,))

    def test_mysql_migration_and_rollback_use_one_alter_each(self):
        migration = importlib.import_module("migrations.versions.ea92c4a761df_add_activity_retry_result")
        sql = StringIO()
        context = MigrationContext.configure(dialect_name="mysql", opts={"as_sql": True, "output_buffer": sql})
        with Operations.context(context):
            migration.upgrade()
            migration.downgrade()
        statements = [line for line in sql.getvalue().splitlines() if line.startswith("ALTER TABLE")]
        self.assertEqual(len(statements), 2)
        self.assertIn("ADD COLUMN activity_request_hash VARCHAR(64) NULL, ADD COLUMN activity_result JSON NULL",
                      statements[0])
        self.assertIn("DROP COLUMN activity_result, DROP COLUMN activity_request_hash", statements[1])

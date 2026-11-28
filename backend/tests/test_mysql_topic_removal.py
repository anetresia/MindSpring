"""Opt-in InnoDB tests using only the disposable local rehearsal schema."""
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import date, datetime
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import URL, create_engine, func, select, text
from sqlalchemy.orm import sessionmaker

import test_premium_playback

SCHEMA = "mindspring_retry_rehearsal_20261125"
USER = "ms_retry_rehearsal"
ACCOUNT = f"{USER}@127.0.0.1"


@unittest.skipUnless(os.getenv("MS_REHEARSAL_PROMPT_PASSWORD"), "MySQL rehearsal password required")
class MySQLTopicRemovalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        engine = create_engine(
            URL.create(
                "mysql+pymysql", username=USER, password=os.environ["MS_REHEARSAL_PROMPT_PASSWORD"],
                host="127.0.0.1", port=3306, database=SCHEMA,
            ),
            hide_parameters=True,
            connect_args={"connect_timeout": 5, "read_timeout": 20},
        )
        cls.addClassCleanup(engine.dispose)
        with engine.connect() as db:
            identity = db.execute(text(
                "SELECT DATABASE(), CURRENT_USER(), @@port, @@transaction_isolation"
            )).one()
            if tuple(identity) != (SCHEMA, ACCOUNT, 3306, "REPEATABLE-READ"):
                raise RuntimeError("Unexpected MySQL rehearsal target")
            grants = set(db.execute(text("SHOW GRANTS")).scalars())
            literal_schema = SCHEMA.replace("_", r"\_")
            if grants != {
                f"GRANT USAGE ON *.* TO `{USER}`@`127.0.0.1`",
                f"GRANT ALL PRIVILEGES ON `{literal_schema}`.* TO `{USER}`@`127.0.0.1`",
            }:
                raise RuntimeError("Unexpected MySQL rehearsal grants")
            if db.execute(text("SELECT version_num FROM alembic_version")).scalar_one() != "ea92c4a761df":
                raise RuntimeError("Unexpected MySQL rehearsal revision")
        cls.sessions = sessionmaker(engine)
        cls.fixture = test_premium_playback.PremiumPlaybackTests
        cls.addClassCleanup(cls.fixture.doClassCleanups)
        cls.fixture.setUpClass()

    def setUp(self):
        from app.services import lesson_access_service

        self.access = lesson_access_service
        self.tables = self.fixture.database.Base.metadata.tables
        self.now = datetime(2026, 11, 25, 12)
        self.reference = "cloudinary:video:" + "a" * 32 + ".mp4"
        for module in (self.fixture.learning, self.fixture.subscriptions):
            self.enterContext(patch.object(module, "get_current_time", return_value=self.now))
        for method in ("connect", "raw_connection"):
            self.enterContext(patch.object(
                self.fixture.database.engine, method, side_effect=AssertionError("Default database blocked")
            ))
        self.enterContext(patch.object(
            self.fixture.media.requests, "request", side_effect=AssertionError("External media blocked")
        ))

        def get_db():
            with self.sessions() as db:
                yield db

        overrides = self.fixture.app.dependency_overrides
        self.enterContext(patch.dict(overrides, {self.fixture.database.get_db: get_db}))
        self.client = self.enterContext(TestClient(self.fixture.app))
        self.key = uuid4().hex
        self.parent, self.child, self.topic, self.lesson, self.question, self.subscription = self.seed()
        token = self.fixture.auth.create_access_token(SimpleNamespace(
            user_id=self.parent, email="fixture@example.invalid", role="Parent",
        ))
        self.headers = {"Authorization": "Bearer " + token, "Idempotency-Key": self.key}
        response = self.client.post(
            f"/admin/lessons/child/{self.child}/lessons/{self.lesson}/video-complete",
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200)

    def seed(self):
        tag = uuid4().hex
        with self.sessions.begin() as db:
            def insert(table, **values):
                return db.execute(self.tables[table].insert().values(**values)).inserted_primary_key[0]

            parent = insert(
                "user", role="Parent", name="Rehearsal fixture",
                email=f"{tag}@example.invalid", password_hash="fixture",
            )
            child = insert(
                "child", parent_id=parent, child_name="Fixture", date_of_birth=date(2018, 1, 1),
                communication_method="voice", daily_learning_limit=10,
            )
            category = insert("life_skill_category", category_name=f"Rehearsal {tag}")
            topic = insert("life_skill_topic", category_id=category, topic_name=f"Rehearsal {tag}")
            insert("child_selected_topic", child_id=child, topic_id=topic)
            lesson = insert("lesson", topic_id=topic, title="Rehearsal", video_url=self.reference, is_premium=True)
            question = insert(
                "question", lesson_id=lesson, question_text="Fixture",
                answer_options=[{"id": "A", "answer_text": "yes"}], correct_answer="A",
            )
            insert(
                "learning_sessions", child_id=child, parent_id=parent, learning_date=self.now.date(),
                total_seconds=20, is_active=True, last_heartbeat_at=self.now, limit_reached=False,
            )
            plan = self.tables["subscription_plans"]
            plan_id = db.execute(
                select(plan.c.plan_id).where(plan.c.plan_type == "INDIVIDUAL").order_by(plan.c.plan_id).limit(1)
            ).scalar_one()
            subscription = insert("parent_subscriptions", parent_id=parent, plan_id=plan_id, status="ACTIVE")
            insert("subscription_credits", subscription_id=subscription, total_credits=1,
                   used_credits=0, remaining_credits=1)
            insert("subscription_payments", parent_id=parent, subscription_id=subscription,
                   provider="STRIPE", idempotency_key=f"rehearsal-{tag}", amount_lkr=200, status="SUCCESS")
        return parent, child, topic, lesson, question, subscription

    def complete(self):
        return self.client.post(
            f"/child/lessons/{self.child}/{self.lesson}/check-answers",
            json=[{"question_id": self.question, "selected_answer": "A"}],
            headers=self.headers,
        )

    def remove_topic(self, started=None):
        selection = self.tables["child_selected_topic"]
        with self.sessions.begin() as db:
            if started is not None:
                started.set()
            result = db.execute(selection.delete().where(
                selection.c.child_id == self.child, selection.c.topic_id == self.topic,
            ))
            self.assertEqual(result.rowcount, 1)

    def assert_writes(self, completed):
        with self.sessions() as db:
            credit = self.tables["subscription_credits"]
            self.assertEqual(db.execute(select(credit.c.remaining_credits).where(
                credit.c.subscription_id == self.subscription,
            )).scalar_one(), 0 if completed else 1)
            for table_name in ("activity_response", "lesson_attempt", "reward_transaction"):
                table = self.tables[table_name]
                total = db.execute(select(func.count()).select_from(table).where(
                    table.c.child_id == self.child,
                )).scalar_one()
                self.assertEqual(total, int(completed), table_name)
            history = self.tables["video_history"]
            row = db.execute(select(history).where(history.c.idempotency_key == self.key)).one()
            self.assertEqual(row.credit_deducted, completed)
            self.assertEqual(row.activity_result is not None, completed)

    def test_committed_topic_removal_rejects_in_flight_completion(self):
        initial_read_finished = threading.Event()
        resume = threading.Event()
        original = self.access.lock_parent_subscriptions

        def pause_after_initial_read(db, parent_id):
            initial_read_finished.set()
            if not resume.wait(8):
                raise AssertionError("Completion did not resume")
            return original(db, parent_id)

        with patch.object(self.access, "lock_parent_subscriptions", pause_after_initial_read):
            with ThreadPoolExecutor(max_workers=1) as pool:
                completion = pool.submit(self.complete)
                try:
                    self.assertTrue(initial_read_finished.wait(8))
                    self.remove_topic()
                finally:
                    resume.set()
                response = completion.result(timeout=12)
        self.assertEqual(response.status_code, 403)
        self.assert_writes(completed=False)

    def test_topic_removal_waits_for_authorized_completion_to_commit(self):
        activity_saved = threading.Event()
        deletion_started = threading.Event()
        resume = threading.Event()
        original = self.access.save_premium_activity_result

        def pause_before_commit(*args):
            original(*args)
            activity_saved.set()
            if not resume.wait(8):
                raise AssertionError("Completion did not resume")

        with patch.object(self.access, "save_premium_activity_result", pause_before_commit):
            with ThreadPoolExecutor(max_workers=2) as pool:
                completion = pool.submit(self.complete)
                try:
                    self.assertTrue(activity_saved.wait(8))
                    deletion = pool.submit(self.remove_topic, deletion_started)
                    self.assertTrue(deletion_started.wait(8))
                    with self.assertRaises(TimeoutError):
                        deletion.result(timeout=0.5)
                finally:
                    resume.set()
                self.assertEqual(completion.result(timeout=12).status_code, 200)
                deletion.result(timeout=12)
        self.assert_writes(completed=True)
        self.assertEqual(self.complete().status_code, 403)

    def reach_daily_limit(self, update_started=None):
        sessions = self.tables["learning_sessions"]
        with self.sessions.begin() as db:
            db.connection()
            if update_started is not None:
                update_started.set()
            result = db.execute(sessions.update().where(
                sessions.c.child_id == self.child,
                sessions.c.learning_date == self.now.date(),
            ).values(total_seconds=600, is_active=False, limit_reached=True))
            self.assertEqual(result.rowcount, 1)

    def test_committed_daily_limit_rejects_in_flight_completion(self):
        snapshot_open = threading.Event()
        resume = threading.Event()
        original = self.access.lock_parent_subscriptions

        def pause_after_initial_read(db, parent_id):
            snapshot_open.set()
            if not resume.wait(8):
                raise AssertionError("Completion did not resume")
            return original(db, parent_id)

        with patch.object(self.access, "lock_parent_subscriptions", pause_after_initial_read):
            with ThreadPoolExecutor(max_workers=1) as pool:
                completion = pool.submit(self.complete)
                try:
                    self.assertTrue(snapshot_open.wait(8))
                    self.reach_daily_limit()
                finally:
                    resume.set()
                response = completion.result(timeout=12)

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["detail"], "Daily learning limit reached.")
        self.assert_writes(completed=False)

    def test_daily_limit_update_waits_for_authorized_completion_to_commit(self):
        activity_saved = threading.Event()
        update_started = threading.Event()
        resume = threading.Event()
        original = self.access.save_premium_activity_result

        def pause_before_commit(*args):
            original(*args)
            activity_saved.set()
            if not resume.wait(8):
                raise AssertionError("Completion did not resume")

        with patch.object(self.access, "save_premium_activity_result", pause_before_commit):
            with ThreadPoolExecutor(max_workers=2) as pool:
                completion = pool.submit(self.complete)
                try:
                    self.assertTrue(activity_saved.wait(8))
                    update = pool.submit(self.reach_daily_limit, update_started)
                    self.assertTrue(update_started.wait(8))
                    with self.assertRaises(TimeoutError):
                        update.result(timeout=0.5)
                finally:
                    resume.set()
                response = completion.result(timeout=12)
                self.assertEqual(response.status_code, 200)
                update.result(timeout=12)

        retry = self.complete()
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.json(), response.json())
        self.assert_writes(completed=True)


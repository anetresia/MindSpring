import importlib
import sys
import unittest
from types import ModuleType
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient


class AdminVideoUploadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        def require_admin():
            raise HTTPException(401)

        auth = ModuleType("app.routers.auth")
        auth.get_current_admin = require_admin
        # Load the actual multipart route without application startup or a database.
        with patch.dict(sys.modules, {"app.routers.auth": auth}):
            cls.routes = importlib.import_module("app.routers.admin_video_upload")
        cls.admin_dependency = require_admin

    def setUp(self):
        app = FastAPI()
        app.include_router(self.routes.router)
        app.dependency_overrides[type(self).admin_dependency] = lambda: object()
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        uploader = patch.object(
            self.routes, "upload_media", return_value="mock-cloudinary-reference"
        )
        self.upload_media = uploader.start()
        self.addCleanup(uploader.stop)

    def upload(self, *visibility_values):
        parts = [("file", ("lesson.mp4", b"1234ftypisom", "video/mp4"))]
        parts.extend(("is_premium", (None, value)) for value in visibility_values)
        return self.client.post("/admin/videos/upload", files=parts)

    def assert_delivery(self, protected, *values):
        response = self.upload(*values)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(set(response.json()), {"message", "filename", "video_url"})
        self.upload_media.assert_called_once()
        self.assertIs(self.upload_media.call_args.kwargs["protected"], protected)

    def test_explicit_true_uses_authenticated_delivery(self):
        self.assert_delivery(True, "true")

    def test_explicit_false_uses_public_delivery(self):
        self.assert_delivery(False, "false")

    def test_missing_flag_uses_authenticated_delivery(self):
        self.assert_delivery(True)

    def test_empty_flag_uses_authenticated_delivery(self):
        self.assert_delivery(True, "")

    def test_invalid_flag_does_not_upload(self):
        for value in ("invalid", "0", "off", "FALSE", " false "):
            with self.subTest(value=value):
                self.assertEqual(self.upload(value).status_code, 422)
        self.upload_media.assert_not_called()

    def test_duplicate_flags_do_not_upload(self):
        self.assertEqual(self.upload("invalid", "false").status_code, 422)
        self.upload_media.assert_not_called()

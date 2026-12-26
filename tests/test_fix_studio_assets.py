"""Regression tests for editor asset response contracts."""
import base64
import json
import shutil
import subprocess
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock, patch

from PIL import Image

from app.config import settings
from app.main import app as fastapi_app
from app.services import studio_store
from tests.test_harness import IsolatedDatabaseHarness, create_sample_png_bytes, create_test_client


class TestStudioAssetEditorContract(unittest.TestCase):
    def setUp(self):
        self.previous_data_root = settings.DATA_ROOT_PATH
        self.temp_root = Path(tempfile.mkdtemp(dir=Path(__file__).resolve().parents[1] / ".tmp_test"))
        settings.DATA_ROOT_PATH = self.temp_root
        self.harness = IsolatedDatabaseHarness()
        self.client = create_test_client(self.harness, as_user_id=1)
        self.post = self.harness.create_post(title="Studio asset contract test")

    def tearDown(self):
        fastapi_app.dependency_overrides.clear()
        self.harness.teardown()
        settings.DATA_ROOT_PATH = self.previous_data_root
        shutil.rmtree(self.temp_root, ignore_errors=True)

    @staticmethod
    def _png_bytes():
        output = BytesIO()
        Image.new("RGB", (12, 8), (25, 110, 200)).save(output, format="PNG")
        return output.getvalue()

    def test_saved_asset_exposes_editor_preview_and_background_paths(self):
        asset = studio_store.save_image(41, self._png_bytes())

        self.assertEqual(asset["url"], asset["media_url"])
        self.assertEqual(asset["rel_path"], f"studio/assets/post_41/{asset['name']}")
        self.assertEqual(parse_qs(urlsplit(asset["url"]).query)["path"], [asset["rel_path"]])

    def test_generated_asset_kind_survives_library_reload(self):
        asset = studio_store.save_image(41, self._png_bytes(), kind="ai")
        listed = studio_store.list_assets(41)

        self.assertEqual(asset["kind"], "ai")
        self.assertEqual(listed[0]["kind"], "ai")
        self.assertEqual(listed[0]["url"], listed[0]["media_url"])
        self.assertEqual(listed[0]["rel_path"], f"studio/assets/post_41/{listed[0]['name']}")

    def test_upload_response_asset_can_be_reloaded_and_served(self):
        response = self.client.post(
            "/api/studio/assets",
            data={"post_id": "41"},
            files={"file": ("cover.png", create_sample_png_bytes(), "image/png")},
        )

        self.assertEqual(response.status_code, 200, response.text)
        asset = response.json()["asset"]
        self.assertEqual(asset["kind"], "image")
        self.assertEqual(parse_qs(urlsplit(asset["url"]).query)["path"], [asset["rel_path"]])

        listed_response = self.client.get("/api/studio/assets", params={"post_id": 41})
        self.assertEqual(listed_response.status_code, 200, listed_response.text)
        listed_asset = listed_response.json()["assets"][0]
        self.assertEqual(listed_asset["rel_path"], asset["rel_path"])
        self.assertEqual(listed_asset["url"], asset["url"])
        self.assertEqual(listed_asset["kind"], "image")

        media_response = self.client.get(asset["url"])
        self.assertEqual(media_response.status_code, 200, media_response.text)
        self.assertTrue(media_response.headers["content-type"].startswith("image/"))

    def test_ai_image_response_marks_asset_as_ai_and_library_keeps_it(self):
        with patch(
            "app.web.routes.studio.ai_image.generate",
            new_callable=AsyncMock,
            return_value=create_sample_png_bytes(),
        ):
            response = self.client.post("/api/studio/ai-image", json={
                "post_id": self.post.id,
                "prompt": "A generic newsroom illustration",
                "aspect": "9:16",
                "engine": "test",
            })

        self.assertEqual(response.status_code, 200, response.text)
        asset = response.json()["asset"]
        self.assertEqual(asset["kind"], "ai")
        listed_response = self.client.get("/api/studio/assets", params={"post_id": self.post.id})
        self.assertEqual(listed_response.status_code, 200, listed_response.text)
        listed_asset = listed_response.json()["assets"][0]
        self.assertEqual(listed_asset["kind"], "ai")
        self.assertEqual(listed_asset["url"], asset["url"])

    def test_save_template_response_contains_the_template_the_editor_appends(self):
        template_root = self.temp_root / "studio-templates"
        template_root.mkdir()
        with patch("app.web.routes.studio.studio_store._templates_dir", return_value=template_root):
            response = self.client.post("/api/studio/templates", json={
                "name": "Breaking news vertical",
                "design": {"aspect": "9:16", "objects": []},
            })

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["template"]["id"], payload["template_id"])
        self.assertEqual(payload["template"]["name"], "Breaking news vertical")
        self.assertEqual(payload["template"]["design"]["aspect"], "9:16")

    def test_only_template_owner_or_lead_can_delete_shared_template(self):
        template_root = self.temp_root / "studio-templates"
        template_root.mkdir()
        with patch("app.web.routes.studio.studio_store._templates_dir", return_value=template_root):
            admin_created = create_test_client(self.harness, as_user_id=1).post("/api/studio/templates", json={
                "name": "Admin shared template",
                "design": {"aspect": "9:16", "objects": []},
            }).json()
            template_id = admin_created["template_id"]

            denied = create_test_client(self.harness, as_user_id=2).delete(f"/api/studio/templates/{template_id}")
            self.assertEqual(denied.status_code, 403, denied.text)
            self.assertTrue((template_root / f"{template_id}.json").is_file())

            lead_delete = create_test_client(self.harness, as_user_id=3).delete(f"/api/studio/templates/{template_id}")
            self.assertEqual(lead_delete.status_code, 200, lead_delete.text)
            self.assertFalse((template_root / f"{template_id}.json").exists())

            editor_created = create_test_client(self.harness, as_user_id=2).post("/api/studio/templates", json={
                "name": "Editor own template",
                "design": {"aspect": "9:16", "objects": []},
            }).json()
            own_id = editor_created["template_id"]
            own_delete = create_test_client(self.harness, as_user_id=2).delete(f"/api/studio/templates/{own_id}")
            self.assertEqual(own_delete.status_code, 200, own_delete.text)
            self.assertFalse((template_root / f"{own_id}.json").exists())

    def test_template_list_marks_delete_permission_for_current_user(self):
        template_root = self.temp_root / "studio-templates"
        template_root.mkdir()
        with patch("app.web.routes.studio.studio_store._templates_dir", return_value=template_root):
            created = create_test_client(self.harness, as_user_id=1).post("/api/studio/templates", json={
                "name": "Permission indicator template",
                "design": {"aspect": "9:16", "objects": []},
            }).json()
            template_id = created["template_id"]

            admin_entry = next(item for item in create_test_client(self.harness, as_user_id=1).get("/api/studio/templates").json()["templates"]
                               if item["id"] == template_id)
            editor_entry = next(item for item in create_test_client(self.harness, as_user_id=2).get("/api/studio/templates").json()["templates"]
                                if item["id"] == template_id)

        self.assertTrue(admin_entry["can_delete"])
        self.assertFalse(editor_entry["can_delete"])

    def test_editor_render_cleans_temporary_layers_after_success(self):
        layer = "data:image/png;base64," + base64.b64encode(create_sample_png_bytes()).decode("ascii")
        captured = {}

        def render(spec):
            output = Path(spec["output_path"])
            output.write_bytes(b"rendered video" * 100)
            captured["layer_dir"] = Path(spec["layers"][0]["png"]).parent
            return output

        probe = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=json.dumps({
                "streams": [{"codec_type": "video", "codec_name": "h264"}],
                "format": {"duration": "1.0"},
            }),
            stderr="",
        )
        with patch("app.services.video_editor_service.render_custom_edited_video", side_effect=render), \
                patch("app.web.routes.api_routes.subprocess.run", return_value=probe):
            response = self.client.post("/api/video-editor/render", json={
                "aspect_ratio": "9:16",
                "layers": [{"data": layer, "x": 10, "y": 20, "start": 0, "end": 1}],
            })

        self.assertEqual(response.status_code, 200, response.text[:500])
        self.assertIn("layer_dir", captured)
        self.assertFalse(captured["layer_dir"].exists())

    def test_editor_render_cleans_temporary_layers_after_render_failure(self):
        layer = "data:image/png;base64," + base64.b64encode(create_sample_png_bytes()).decode("ascii")
        captured = {}

        def fail_render(spec):
            captured["layer_dir"] = Path(spec["layers"][0]["png"]).parent
            raise RuntimeError("render failed in regression test")

        with patch("app.services.video_editor_service.render_custom_edited_video", side_effect=fail_render):
            response = self.client.post("/api/video-editor/render", json={
                "aspect_ratio": "9:16",
                "layers": [{"data": layer, "x": 10, "y": 20, "start": 0, "end": 1}],
            })

        self.assertEqual(response.status_code, 500, response.text[:500])
        self.assertIn("layer_dir", captured)
        self.assertFalse(captured["layer_dir"].exists())


if __name__ == "__main__":
    unittest.main()

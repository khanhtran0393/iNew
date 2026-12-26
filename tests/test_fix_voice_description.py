from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from app.services.proc import FFMPEG_BIN
from tests.test_harness import IsolatedDatabaseHarness, create_test_client
from app.main import app as fastapi_app


def _make_non_silent_audio(path: Path) -> bytes:
    """Create a real, decodable, non-silent WAV fixture through the bundled FFmpeg."""
    result = subprocess.run(
        [FFMPEG_BIN, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
         "-i", "sine=frequency=440:duration=4", "-c:a", "pcm_s16le", str(path)],
        capture_output=True, text=True, timeout=30,
    )
    if result.returncode != 0 or not path.is_file() or path.stat().st_size == 0:
        raise AssertionError(f"Could not create real WAV test fixture: {result.stderr}")
    return path.read_bytes()


class TestVoiceProfileDescription(unittest.TestCase):
    def setUp(self):
        self.harness = IsolatedDatabaseHarness()
        self.client = create_test_client(self.harness, as_user_id=1)

    def tearDown(self):
        fastapi_app.dependency_overrides.clear()
        self.harness.teardown()

    def test_voice_profile_description_survives_create_update_and_reload(self):
        """The visible voice description must persist through both profile endpoints."""
        initial_description = "Giọng miền Bắc, trầm, đọc thời sự."
        edited_description = "Giọng miền Trung, ấm và rõ."

        with tempfile.TemporaryDirectory() as voice_dir:
            upload_path = Path(voice_dir) / "upload.wav"
            audio_bytes = _make_non_silent_audio(upload_path)
            with patch("app.services.voice_studio._voices_dir", return_value=Path(voice_dir)):
                created = self.client.post(
                    "/api/voice/profiles",
                    data={
                        "name": "Giọng thử",
                        "speaker_name": "Người đọc thử",
                        "gender": "female",
                        "consent_note": "Đồng ý sử dụng bản ghi trong kiểm thử nội bộ.",
                        "consent_confirmed": "true",
                        "is_shared": "false",
                        "description": initial_description,
                    },
                    files={"audio": ("voice.wav", audio_bytes, "audio/wav")},
                )
                self.assertEqual(created.status_code, 200, created.text)
                profile_id = created.json()["profile"]["id"]
                self.assertEqual(created.json()["profile"].get("description"), initial_description)

                listed_after_create = self.client.get("/api/voice/profiles")
                self.assertEqual(listed_after_create.status_code, 200)
                self.assertEqual(listed_after_create.json()["profiles"][0].get("description"), initial_description)

                updated = self.client.post(
                    f"/api/voice/profiles/{profile_id}/update",
                    json={"name": "Giọng thử", "description": edited_description, "gender": "female"},
                )
                self.assertEqual(updated.status_code, 200, updated.text)
                self.assertEqual(updated.json()["profile"].get("description"), edited_description)

                listed_after_update = self.client.get("/api/voice/profiles")
                self.assertEqual(listed_after_update.status_code, 200)
                self.assertEqual(listed_after_update.json()["profiles"][0].get("description"), edited_description)


if __name__ == "__main__":
    unittest.main()

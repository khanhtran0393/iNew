from pathlib import Path

from app.config import settings
from app.services.backup_service import backup_sqlite_now
from tests.test_harness import IsolatedDatabaseHarness


def test_harness_redirects_backup_output_into_its_private_data_root():
    original_root = settings.DATA_ROOT_PATH
    harness = IsolatedDatabaseHarness(seed=True)
    try:
        private_root = Path(harness.data_root).resolve()
        assert settings.data_dir.resolve() == private_root
        assert settings.backup_dir.resolve().is_relative_to(private_root)

        result = backup_sqlite_now()

        backup_path = Path(result["latest_backup_path"]).resolve()
        assert backup_path.is_relative_to(private_root)
        assert backup_path.is_file()
    finally:
        harness.teardown()

    assert settings.DATA_ROOT_PATH == original_root


def test_harness_isolates_and_restores_ai_key_cooldowns():
    from app.services import ai_key_router

    key_id = 987654321
    with ai_key_router._COOLDOWN_LOCK:
        original_cooldown = dict(ai_key_router._KEY_COOLDOWN)
        ai_key_router._KEY_COOLDOWN[key_id] = 1234567890.0

    harness = IsolatedDatabaseHarness(seed=False)
    try:
        assert key_id not in ai_key_router._KEY_COOLDOWN
    finally:
        harness.teardown()

    try:
        assert ai_key_router._KEY_COOLDOWN.get(key_id) == 1234567890.0
    finally:
        with ai_key_router._COOLDOWN_LOCK:
            ai_key_router._KEY_COOLDOWN.clear()
            ai_key_router._KEY_COOLDOWN.update(original_cooldown)

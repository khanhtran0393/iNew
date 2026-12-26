import os
import sys

sys.dont_write_bytecode = True
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")

import secrets
from functools import lru_cache
from pathlib import Path
from typing import Optional, List, ClassVar
from urllib.parse import unquote
from pydantic_settings import BaseSettings, SettingsConfigDict
from app.version import VERSION as RELEASE_VERSION

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LEGACY_DATA_ROOT = Path("D:\\AK_News_Data")


def get_default_data_root() -> Path:
    """Determine default data root depending on OS drive availability."""
    if getattr(sys, "frozen", False) and os.name == "nt":
        # Keep an existing installation's database/media together. A clean
        # install must not create writable data beside an EXE in Program Files.
        for existing in (PROJECT_ROOT / "data", LEGACY_DATA_ROOT, Path("C:\\AK_News_Data")):
            if (existing / "ak_news.db").is_file():
                return existing
        local_app_data = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return local_app_data / "iNew" / "data"
    if os.name == "nt":
        if os.path.exists("D:\\"):
            return Path("D:\\AK_News_Data")
        return Path("C:\\AK_News_Data")
    linux_data_dir = Path.home() / ".local" / "share" / "ak_news"
    return linux_data_dir


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(str(PROJECT_ROOT / ".env"), ".env", "../.env"),
        env_file_encoding="utf-8",
        extra="ignore"
    )

    APP_NAME: str = "iNew - Hệ Thống Tin Tức Đa Nền Tảng"
    # Release identity belongs to the installed code, not a retained .env file.
    APP_VERSION: ClassVar[str] = RELEASE_VERSION
    VERSION: ClassVar[str] = RELEASE_VERSION
    APP_ENV: str = "production"
    DEBUG: bool = False

    HOST: str = "0.0.0.0"
    PORT: int = 8000
    PUBLIC_BASE_URL: str = "http://localhost:8000"
    ALLOW_LAN: bool = True

    DEFAULT_SECRET_KEY: str = "ak-news-super-secret-key-change-in-production-2026"
    SECRET_KEY: str = ""
    COOKIE_SECURE: bool = False

    DATA_ROOT_PATH: Optional[Path] = None

    DATABASE_URL: str = "sqlite:///./data/ak_news.db"
    POSTGRES_HOST: str = "localhost"
    POSTGRES_PORT: int = 5432
    POSTGRES_USER: str = "postgres"
    POSTGRES_PASSWORD: str = ""
    POSTGRES_DB: str = "ak_news"
    REDIS_URL: str = "redis://localhost:6379/0"

    # Default Admin
    ADMIN_USERNAME: str = "admin"
    ADMIN_PASSWORD: str = "admin123456"
    ADMIN_FULL_NAME: str = "Quản Trị Viên Hệ Thống"
    WEAK_DEFAULT_PASSWORDS: List[str] = ["admin123456", "editor123"]

    LOGIN_MAX_FAILURES: int = 5
    LOGIN_LOCKOUT_MINUTES: int = 15

    # Telegram Credentials & Scraper Settings
    TELEGRAM_API_ID: str = ""
    TELEGRAM_API_HASH: str = ""
    TELEGRAM_PHONE: str = ""
    TELEGRAM_SESSION_NAME: str = "ak_news_session"
    TELEGRAM_SESSION_STRING: str = ""
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_DEFAULT_EDITORIAL_CHAT_ID: str = ""
    TELEGRAM_ONLINE_PING_SECONDS: int = 30
    TELEGRAM_FLOOD_SLEEP_THRESHOLD: int = 60
    TELEGRAM_CATCHUP_INTERVAL_MINUTES: int = 30
    TELEGRAM_CATCHUP_MAX_PER_CHANNEL: int = 50
    ALBUM_BUFFER_SECONDS: int = 5

    # AI Configurations
    AI_ENABLED: bool = True
    AI_PROVIDER: str = "gemini"
    AI_API_KEY: str = ""
    AI_MODEL: str = "gemini-2.5-flash"
    AI_FALLBACK_MODEL: str = "gemini-2.5-pro"
    AI_VISION_MODEL: str = "gemini-2.5-flash"
    AI_DAILY_LIMIT_PER_USER: int = 999999
    AI_DAILY_LIMIT_TOTAL: int = 9999999
    AI_MAX_INPUT_CHARS: int = 50000
    AI_IMAGE_MAX_SIDE: int = 3840
    AI_VIDEO_MAX_MB: int = 500
    AI_MEDIA_MAX_OUTPUT_TOKENS: int = 8192

    # Dedup & Retention
    DEDUP_WINDOW_HOURS: int = 48
    DEDUP_FUZZY_THRESHOLD: int = 85
    ENABLE_SEMANTIC_DEDUP: bool = True
    ARTICLE_FULLTEXT_ENABLED: bool = True
    ARCHIVE_AFTER_DAYS: int = 30
    MEDIA_RETENTION_DAYS: int = 30
    MEDIA_RETENTION_EMERGENCY_DAYS: int = 7
    GENERATED_VIDEO_RETENTION_DAYS: int = 30
    MAX_MEDIA_DOWNLOAD_SIZE_MB: int = 2048
    MAX_MANUAL_DOWNLOAD_SIZE_MB: int = 2048

    # Voice Studio
    TTS_VOICE: str = "vi-VN-HoaiMyNeural"
    VOICE_ENGINE_MODE: str = "v3turbo"
    VOICE_ENGINE_PRECISION: str = "fp32"
    VOICE_MAX_TEXT_CHARS: int = 10000
    VOICE_REF_MIN_SECONDS: int = 3
    VOICE_REF_MAX_SECONDS: int = 30
    VOICE_REF_MAX_UPLOAD_MB: int = 100
    VOICE_OUTPUT_RETENTION_DAYS: int = 30

    # System, Backup & Watchdog
    BACKUP_INTERVAL_HOURS: int = 24
    BACKUP_KEEP_DAYS: int = 7
    DISK_WATCHDOG_THRESHOLD_PERCENT: int = 90
    DISK_ALERT_CHAT_ID: str = ""
    SEED_DEMO_DATA: bool = False
    UPDATE_REPO: str = "dienmoc86/iNew-releases"

    # Licensing
    LICENSE_ENFORCE: bool = True
    LICENSE_SERVER_URL: str = ""
    LICENSE_PUBLIC_KEY: str = ""
    LICENSE_KEY: str = ""
    KEY_BOT_USERNAME: str = ""

    @property
    def app_dir(self) -> Path:
        return Path(__file__).resolve().parent

    @property
    def GEMINI_API_KEY(self) -> str:
        return self.AI_API_KEY if self.AI_PROVIDER == "gemini" else os.environ.get("GEMINI_API_KEY", self.AI_API_KEY)

    @property
    def OPENAI_API_KEY(self) -> str:
        return self.AI_API_KEY if self.AI_PROVIDER == "openai" else os.environ.get("OPENAI_API_KEY", "")

    @property
    def ANTHROPIC_API_KEY(self) -> str:
        return self.AI_API_KEY if self.AI_PROVIDER == "anthropic" else os.environ.get("ANTHROPIC_API_KEY", "")

    @property
    def DEEPSEEK_API_KEY(self) -> str:
        return self.AI_API_KEY if self.AI_PROVIDER == "deepseek" else os.environ.get("DEEPSEEK_API_KEY", "")

    @property
    def POLLINATIONS_API_KEY(self) -> str:
        return self.AI_API_KEY if self.AI_PROVIDER == "pollinations" else os.environ.get("POLLINATIONS_API_KEY", "")

    @property
    def GROQ_API_KEY(self) -> str:
        return self.AI_API_KEY if self.AI_PROVIDER == "groq" else os.environ.get("GROQ_API_KEY", "")

    @property
    def OPENROUTER_API_KEY(self) -> str:
        return self.AI_API_KEY if self.AI_PROVIDER == "openrouter" else os.environ.get("OPENROUTER_API_KEY", "")

    @property
    def data_dir(self) -> Path:
        if self.DATA_ROOT_PATH:
            p = Path(self.DATA_ROOT_PATH)
            if not p.is_absolute():
                p = (PROJECT_ROOT / p).resolve()
        else:
            p = get_default_data_root()
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def outputs_dir(self) -> Path:
        p = self.data_dir / "outputs"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def raw_media_dir(self) -> Path:
        p = self.data_dir / "raw_media"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def edited_media_dir(self) -> Path:
        p = self.data_dir / "edited_media"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def backup_dir(self) -> Path:
        p = self.data_dir / "backups"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def final_outputs_dir(self) -> Path:
        p = self.data_dir / "final_outputs"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def voices_dir(self) -> Path:
        p = self.data_dir / "voices"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def lipsync_dir(self) -> Path:
        p = self.data_dir / "lipsync"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def avatars_dir(self) -> Path:
        p = self.data_dir / "avatars"
        p.mkdir(parents=True, exist_ok=True)
        return p


def _ensure_secret_key(settings: Settings) -> None:
    if settings.SECRET_KEY and settings.SECRET_KEY != settings.DEFAULT_SECRET_KEY:
        return
    key_file = settings.data_dir / ".secret_key"
    if key_file.is_file():
        k = key_file.read_text(encoding="utf-8").strip()
        if k:
            settings.SECRET_KEY = k
            return
    new_key = secrets.token_urlsafe(32)
    key_file.write_text(new_key, encoding="utf-8")
    settings.SECRET_KEY = new_key


settings = Settings()
if getattr(sys, "frozen", False) and "DATABASE_URL" not in settings.model_fields_set:
    # Explicit environment/.env database locations retain their original meaning.
    # Only an unconfigured packaged install receives the writable default.
    settings.DATABASE_URL = "sqlite:///" + (settings.data_dir / "ak_news.db").resolve().as_posix()
_ensure_secret_key(settings)


def _decode_path_str(raw_path: str) -> str:
    s = raw_path.strip()
    for _ in range(2):
        decoded = unquote(s)
        if decoded == s:
            break
        s = decoded
    return s


def has_path_traversal(raw_path: str) -> bool:
    if not raw_path or not isinstance(raw_path, str):
        return False
    if "\x00" in raw_path:
        return True
    for candidate in (raw_path.strip(), _decode_path_str(raw_path)):
        if "\x00" in candidate:
            return True
        parts = candidate.replace("\\", "/").split("/")
        if ".." in parts:
            return True
    return False


ALLOWED_MEDIA_SUBDIRS = frozenset({
    "raw_media", "edited_media", "final_outputs", "outputs",
    "voices", "lipsync", "avatars", "media",
})
BLOCKED_DATA_SUBDIRS = frozenset({
    "backups", "flow_browser_profile", "logs", "tmp_ai",
})
BLOCKED_SENSITIVE_FILES = frozenset({
    ".secret_key", ".install_id", ".restart_pending",
    "flow_accounts.json", "flow_config.json", "desktop.json",
    "license.json", "license_state.json", "diagnostics.zip",
    "latest_backup_info.json",
})
ALLOWED_MEDIA_EXTENSIONS = frozenset({
    ".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v",
    ".mp3", ".wav", ".ogg", ".m4a", ".aac", ".flac",
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".avif",
    ".srt", ".vtt",
})


def _is_allowed_media_target(root: Path, cand: Path) -> bool:
    try:
        rel = cand.relative_to(root)
    except ValueError:
        return False
    parts = [p.lower() for p in rel.parts]
    if len(parts) < 2:
        return False
    if any(p.startswith(".") or p.startswith("flow_login_tmp_") for p in parts):
        return False
    if parts[0] in BLOCKED_DATA_SUBDIRS or parts[0].startswith("flow_"):
        return False
    fname = parts[-1]
    if (
        fname in BLOCKED_SENSITIVE_FILES
        or fname.startswith("ak_news.db")
        or (fname.startswith("license") and fname.endswith(".json"))
        or ".session" in fname
    ):
        return False
    in_allowed_subdir = (
        parts[0] in ALLOWED_MEDIA_SUBDIRS
        or (len(parts) >= 3 and parts[0] == "studio" and parts[1] == "assets")
    )
    if not in_allowed_subdir:
        return False
    ext = cand.suffix.lower()
    if ext in ALLOWED_MEDIA_EXTENSIONS:
        return True
    if ext == ".txt" and (
        parts[0] == "final_outputs"
        or (parts[0] == "outputs" and len(parts) >= 3 and parts[1].startswith("capcut_pack_"))
    ):
        return True
    return False


@lru_cache(maxsize=32)
def _resolved_media_roots(configured_root: str, project_root: str, cwd_root: str, legacy_root: str) -> tuple[Path, ...]:
    """Normalize trusted roots once, rather than once for every library item."""
    roots = []
    for raw in (configured_root, project_root, cwd_root, legacy_root):
        if not raw:
            continue
        try:
            root = Path(raw).resolve()
        except (OSError, ValueError):
            continue
        if root not in roots:
            roots.append(root)
    return tuple(roots)


def resolve_media_path(
    raw_path: str,
    *,
    allow_legacy_root: bool = True,
    media_only: bool = True,
) -> Optional[Path]:
    """Safely resolve a relative or absolute media path across authoritative data roots."""
    if not raw_path or not isinstance(raw_path, str):
        return None
    # Most collected media still has a remote URL. It cannot name a local
    # file and must never trigger filesystem work for every trusted root.
    if raw_path.lstrip().lower().startswith(("http://", "https://")):
        return None
    if has_path_traversal(raw_path):
        return None

    decoded = _decode_path_str(raw_path)
    if not decoded:
        return None
    if "://" in decoded:
        return None
    configured = settings.DATA_ROOT_PATH or get_default_data_root()
    if not Path(configured).is_absolute():
        configured = PROJECT_ROOT / configured
    allowed_roots = _resolved_media_roots(
        str(configured), str(PROJECT_ROOT / "data"), str(Path("data").absolute()),
        str(LEGACY_DATA_ROOT) if allow_legacy_root and os.name == "nt" else "",
    )

    p_raw = Path(decoded)
    if p_raw.is_absolute():
        try:
            rp = p_raw.resolve()
        except Exception:
            return None
        if not rp.is_file():
            return None
        for root in allowed_roots:
            if rp.is_relative_to(root):
                if not media_only or _is_allowed_media_target(root, rp):
                    return rp
        return None

    norm = decoded.replace("\\", "/").lstrip("/")
    if not norm:
        return None

    rel_variants = [norm]
    if norm.lower().startswith("data/"):
        stripped = norm[5:].lstrip("/")
        if stripped:
            rel_variants.append(stripped)

    for root in allowed_roots:
        for rel in rel_variants:
            try:
                cand = (root / rel).resolve()
                if cand.is_relative_to(root) and cand.is_file():
                    if not media_only or _is_allowed_media_target(root, cand):
                        return cand
            except Exception:
                continue
    return None

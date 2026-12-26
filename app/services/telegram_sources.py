"""Resolve public usernames and private channel IDs from saved Telegram sources."""

import re
from typing import Optional, Tuple, Union
from urllib.parse import urlsplit


def parse_telegram_channel_identifier(raw_input: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    line = str(raw_input or "").strip().rstrip("/")
    if not line:
        return None, None, None
    if re.fullmatch(r"-100[0-9]+", line):
        return f"https://t.me/c/{line[4:]}", None, line
    if line.startswith("@"):
        line = line[1:]
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,63}", line):
        return f"https://t.me/{line}", line, None
    if line.lower().startswith(("t.me/", "www.t.me/")):
        line = "https://" + line
    try:
        parsed = urlsplit(line)
    except ValueError:
        return None, None, None
    if parsed.scheme.lower() not in ("https", "http") or (parsed.hostname or "").lower() not in ("t.me", "www.t.me"):
        return None, None, None
    parts = [part for part in parsed.path.split("/") if part]
    if not parts:
        return None, None, None
    if parts[0] == "c" and len(parts) >= 2 and parts[1].isdigit():
        return f"https://t.me/c/{parts[1]}", None, f"-100{parts[1]}"
    if parts[0].startswith("+") or (parts[0] == "joinchat" and len(parts) >= 2):
        # Invitations need explicit user authorization; never join automatically.
        return line, None, None
    username = parts[1] if parts[0] == "s" and len(parts) >= 2 else parts[0]
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,63}", username):
        return f"https://t.me/{username}", username, None
    return None, None, None


def telegram_source_parts(source) -> Tuple[Optional[str], Optional[int]]:
    """Read retained rows without rewriting them or discarding private full IDs."""
    username = None
    raw_username = getattr(source, "username", None)
    if raw_username:
        _, username, _ = parse_telegram_channel_identifier(raw_username)
    stored_id = getattr(source, "telegram_channel_id", None)
    try:
        channel_id = int(stored_id) if stored_id else None
    except (TypeError, ValueError):
        channel_id = None
    if username is None or channel_id is None:
        _, parsed_username, parsed_id = parse_telegram_channel_identifier(getattr(source, "url", "") or "")
        username = username or parsed_username
        channel_id = channel_id or (int(parsed_id) if parsed_id else None)
    return username, channel_id


def telegram_source_identifier(source) -> Optional[Union[str, int]]:
    username, channel_id = telegram_source_parts(source)
    return username or channel_id

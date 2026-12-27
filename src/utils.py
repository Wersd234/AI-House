"""
Utility layer: JSON persistence + startup integrity check.

All JSON writes use atomic replace (write-tmp → os.replace) so a crash
never leaves a half-written file — required for Docker bind-mounts.
"""

import os
import json
import sys
import datetime
from collections import deque
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from config import (
    logger, DATA_DIR, SETTINGS_FILE, MEMORY_FILE, DISCORD_TOKEN,
    TIMEZONE,
)

_TZ = None
_TZ_WARNED = False


def now_local() -> datetime.datetime:
    """
    Wall-clock time in the HOSTels' timezone (config.TIMEZONE).

    Containers default to UTC — without this the girls would tell users
    the UTC hour with a straight face ("我表没毛病"). Uses the pip
    `tzdata` wheel via zoneinfo, so it works on slim images too. Falls
    back to the OS local wall clock (aware) if the zone name is invalid.
    """
    global _TZ, _TZ_WARNED
    if _TZ is None:
        try:
            _TZ = ZoneInfo(TIMEZONE)
        except (ZoneInfoNotFoundError, ValueError):
            if not _TZ_WARNED:
                logger.warning("Unknown TIMEZONE %r — time injections use "
                               "system local time", TIMEZONE)
                _TZ_WARNED = True
            return datetime.datetime.now().astimezone()
    return datetime.datetime.now(_TZ)


def local_time_label() -> str:
    """Human-readable wall clock + zone/offset for startup diagnostics."""
    now = now_local()
    tz_name = getattr(now.tzinfo, "key", None) or now.tzname() or "local"
    offset = now.utcoffset()
    if offset is not None:
        total = int(offset.total_seconds())
        sign = "+" if total >= 0 else "-"
        hours, remainder = divmod(abs(total), 3600)
        minutes = remainder // 60
        tz_offset = f"UTC{sign}{hours:02d}:{minutes:02d}"
    else:
        tz_offset = "UTC?"
    return (
        f"{now.strftime('%Y-%m-%d %H:%M:%S')} {tz_name} ({tz_offset})"
    )


# ═══════════════════════════════════════════════════════════════════
# Generic JSON I/O
# ═══════════════════════════════════════════════════════════════════

def _load_json(path: str) -> dict:
    """Load a JSON dict from disk; return {} if missing or corrupted."""
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
    except (json.JSONDecodeError, OSError) as exc:
        logger.error("Failed to read JSON %s: %s", path, exc)
    return {}


def _save_json_atomic(path: str, data: dict) -> None:
    """Write JSON via temp-file + atomic rename (crash-safe)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


# ═══════════════════════════════════════════════════════════════════
# Server Settings (per-guild)
# ═══════════════════════════════════════════════════════════════════

def get_server_language(guild_id: str) -> str:
    """Return the language code ('zh' or 'en') for a Discord guild."""
    return _load_json(SETTINGS_FILE).get(str(guild_id), "zh")


def save_server_language(guild_id: str, lang: str) -> None:
    settings = _load_json(SETTINGS_FILE)
    settings[str(guild_id)] = lang
    _save_json_atomic(SETTINGS_FILE, settings)


def get_broadcast_channel(guild_id: str) -> str | None:
    """Return the channel configured for handover announcements, or None."""
    settings = _load_json(SETTINGS_FILE)
    return settings.get(f"{guild_id}_broadcast")


def save_broadcast_channel(guild_id: str, channel_id: str) -> None:
    settings = _load_json(SETTINGS_FILE)
    settings[f"{guild_id}_broadcast"] = channel_id
    _save_json_atomic(SETTINGS_FILE, settings)


# ═══════════════════════════════════════════════════════════════════
# Long-term Memory (per-guild)
# ═══════════════════════════════════════════════════════════════════

def get_guild_memory(guild_id: str) -> str:
    """Return the long-term memory text for a guild ('' if none)."""
    mem = _load_json(MEMORY_FILE).get(str(guild_id), "")
    return mem if isinstance(mem, str) else ""


def save_guild_memory(guild_id: str, text: str) -> None:
    """Persist merged long-term memory for a guild."""
    data = _load_json(MEMORY_FILE)
    data[str(guild_id)] = text
    _save_json_atomic(MEMORY_FILE, data)


# ═══════════════════════════════════════════════════════════════════
# Conversation History (per-channel, GAP #11 — survives restarts)
# ═══════════════════════════════════════════════════════════════════

def load_history(path: str, maxlen: int) -> dict:
    """Load {channel_id: deque(entries)}; corrupt/missing file = {}."""
    out: dict[str, deque] = {}
    for cid, entries in _load_json(path).items():
        if not isinstance(entries, list):
            continue
        dq: deque = deque(maxlen=maxlen)
        for e in entries:
            if isinstance(e, dict) and e.get("role") in ("user", "assistant"):
                dq.append(e)
        if dq:
            out[str(cid)] = dq
    return out


def save_history(path: str, history: dict) -> None:
    """Persist all channel histories (atomic replace, crash-safe)."""
    try:
        _save_json_atomic(path, {cid: list(dq) for cid, dq in history.items()})
    except OSError as exc:
        logger.warning("History save failed: %s", exc)


# ═══════════════════════════════════════════════════════════════════
# Startup Integrity Check
# ═══════════════════════════════════════════════════════════════════

def run_startup_check() -> None:
    """Validate prerequisites before connecting to Discord."""
    logger.info("=== VRAM Suite Startup Self-Check ===")
    logger.info(
        "🕐 Local clock: %s | TIMEZONE=%s | TZ=%s",
        local_time_label(),
        TIMEZONE,
        os.getenv("TZ") or "(unset)",
    )

    # Make it obvious which role cards actually reached the model.
    from personas import log_role_prompt_source
    for character in ("QWEN", "DEEPSEEK", "GLM"):
        log_role_prompt_source(character, "zh")

    if not DISCORD_TOKEN or DISCORD_TOKEN == "your_token_here":
        logger.critical(
            "DISCORD_BOT_TOKEN is not set. Copy .env.example → .env and fill in your token."
        )
        sys.exit(1)

    os.makedirs(DATA_DIR, exist_ok=True)
    logger.info("Startup check passed — connecting to Discord...")

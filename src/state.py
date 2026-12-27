"""
State Engine (状态机) — tracks which character is currently awake and
persists it to disk.

The sniffer (sniffer.py) reports the raw character each poll; this module
owns the durable state and the *state-change hooks*:

  - update_character(): persist the new character and return whether it
    actually changed.
   - get_character(): return the current active character (QWEN /
     DEEPSEEK / GLM / ALL_SLEEP).
  - build_change_hook(): a thin callback the client wires to update the
    Discord presence / fire a handover announcement when the character
    flips.

Only one character is ever awake at a time — this is the "合租生态"
invariant enforced by the framework.
"""

import os
import json
import datetime
from typing import Optional, Callable

from config import logger, STATE_FILE, CHARACTER_KEYS


def _clean_model(model_id: Optional[str]) -> Optional[str]:
    """Normalise a real model ID; virtual aliases are never persisted."""
    try:
        from sniffer import clean_model_id
        return clean_model_id(model_id)
    except Exception:
        cleaned = str(model_id or "").strip()
        if not cleaned:
            return None
        lowered = cleaned.lower()
        if lowered in {"current", "auto", "*", "default"}:
            return None
        if lowered.startswith("current/") or lowered.startswith("current-"):
            return None
        return cleaned


def _sync_live_model(model_id: Optional[str]) -> None:
    """Keep sniffer's live active_model_id in step with persisted state."""
    try:
        from sniffer import set_active_model_id
        set_active_model_id(model_id)
    except Exception:
        pass


def get_active_model_id() -> Optional[str]:
    """Live active model ID, falling back to the last persisted value."""
    try:
        from sniffer import get_active_model_id as live_active
        live = live_active()
        if live:
            return live
    except Exception:
        pass
    value = _load_state().get("active_model_id")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def set_active_model_id(model_id: Optional[str]) -> None:
    """Persist and publish the real model ID used for regular LLM calls."""
    cleaned = _clean_model(model_id)
    state = _load_state()
    if state.get("active_model_id") != cleaned:
        state["active_model_id"] = cleaned
        _save_state(state)
    _sync_live_model(cleaned)


def _load_state() -> dict:
    """Load the state dict from disk, returning defaults if absent."""
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and data.get("character") in CHARACTER_KEYS:
                return data
        except (json.JSONDecodeError, OSError):
            pass
    return {
        "character": "ALL_SLEEP",
        "changed_at": None,
        "history": [],
        "dormant": False,
        "active_model_id": None,
    }


def _save_state(data: dict) -> None:
    """Persist state atomically (write-tmp → os.replace)."""
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


def get_character() -> str:
    """Return the current active character key."""
    return _load_state().get("character", "ALL_SLEEP")


def get_dormant_mode() -> bool:
    """True while the host has locked the villa (no auto-wakeup)."""
    return bool(_load_state().get("dormant", False))


def set_dormant_mode(dormant: bool) -> None:
    """Persist the host's dormant/lock-door state."""
    state = _load_state()
    state["dormant"] = bool(dormant)
    _save_state(state)
    logger.info("🔒 Dormant mode: %s", bool(dormant))


def update_character(
    new_character: str,
    model_id: Optional[str] = None,
) -> bool:
    """
    Set the active character. Returns True if it actually changed
    (i.e. a handover happened), False if it stayed the same.

    Persists a small history entry for observability (/inspect).
    """
    if new_character not in CHARACTER_KEYS:
        logger.warning("Unknown character key '%s' — ignored", new_character)
        return False

    state = _load_state()
    if model_id is not None:
        cleaned = _clean_model(model_id)
        state["active_model_id"] = cleaned
        _sync_live_model(cleaned)
    elif new_character == "ALL_SLEEP":
        state["active_model_id"] = None
        _sync_live_model(None)
    old = state.get("character", "ALL_SLEEP")
    now = datetime.datetime.now().isoformat(timespec="seconds")

    if old == new_character:
        state.setdefault("changed_at", now)
        _save_state(state)
        return False

    state["character"] = new_character
    state["changed_at"] = now
    history = state.setdefault("history", [])
    history.append({
        "from": old,
        "to": new_character,
        "timestamp": now,
    })
    # Keep only the most recent entries
    state["history"] = history[-50:]
    _save_state(state)

    logger.info("🌀 Character handover: %s → %s (%s)", old, new_character, now)
    return True


def get_change_history() -> list[dict]:
    """Return the recent handover history (newest first)."""
    history = list(_load_state().get("history", []))
    history.reverse()
    return history


def on_change_hook(fn: Callable[[str, str], None], old: str, new: str) -> None:
    """Fire a state-change hook safely, swallowing any exception."""
    try:
        fn(old, new)
    except Exception as exc:
        logger.error("State-change hook failed (%s→%s): %s", old, new, exc)

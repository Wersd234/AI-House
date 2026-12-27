"""
Lightweight MaiBot-style heart flow primitives.

This module is deliberately platform-neutral and synchronous: the Discord
adapter feeds it text/flags and performs the actual LLM call elsewhere. It
contains no imports from ``MaiBot-main``.
"""

from __future__ import annotations

import random
import re
import time
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional, Sequence


@dataclass(frozen=True)
class TriggerInfo:
    """Why a message batch is allowed to enter the inference path."""

    is_mention: bool = False
    is_reply_to_bot: bool = False
    is_name_call: bool = False
    is_owner: bool = False
    is_hot: bool = False
    taboo_hit: bool = False
    matched_names: tuple[str, ...] = ()
    taboo_role: Optional[str] = None

    @property
    def strong(self) -> bool:
        """A @/reply/name/taboo/owner trigger must wake the inference path."""
        return (
            self.is_mention
            or self.is_reply_to_bot
            or self.is_name_call
            or self.is_owner
            or self.taboo_hit
        )

    @property
    def should_process(self) -> bool:
        return self.strong or self.is_hot


def detect_triggers(
    content: str,
    *,
    character: Optional[str] = None,
    is_mention: bool = False,
    is_reply_to_bot: bool = False,
    is_owner: bool = False,
    is_hot: bool = False,
    role_names: Optional[Mapping[str, Sequence[str]]] = None,
    role_taboos: Optional[Mapping[str, Sequence[str]]] = None,
) -> TriggerInfo:
    """
    Apply the zero-VRAM pre-gate.

    Name-call keywords are global (the group may summon any resident), while
    the returned taboo role records which resident's sore spot was hit.
    """
    text = (content or "").lower()
    role_names = role_names or {}
    role_taboos = role_taboos or {}

    all_names = [
        kw.lower()
        for keywords in role_names.values()
        for kw in keywords
        if kw
    ]
    matched_names = tuple(kw for kw in all_names if kw and kw in text)
    is_name_call = bool(matched_names)

    taboo_role: Optional[str] = None
    for role, keywords in role_taboos.items():
        if any(kw.lower() in text for kw in keywords if kw):
            taboo_role = role
            break
    taboo_hit = taboo_role is not None

    return TriggerInfo(
        is_mention=is_mention,
        is_reply_to_bot=is_reply_to_bot,
        is_name_call=is_name_call,
        is_owner=is_owner,
        is_hot=is_hot,
        taboo_hit=taboo_hit,
        matched_names=matched_names,
        taboo_role=taboo_role,
    )


@dataclass
class GateState:
    last_reply_at: float = 0.0
    next_check_at: float = 0.0
    idle_interval: float = 0.0
    silent_streak: int = 0

    def __post_init__(self) -> None:
        if self.idle_interval <= 0:
            self.idle_interval = 15.0


class ReplyGate:
    """
    Probability + cooldown + idle-backoff gate for un-summoned chatter.

    A failed probability check increments the silent streak. After
    ``silence_threshold`` consecutive silent decisions the check interval
    grows geometrically from ``idle_min_sec`` up to ``idle_max_sec``. A real
    reply resets the streak and the interval.
    """

    def __init__(
        self,
        *,
        chance: float = 0.15,
        cooldown_sec: int = 120,
        idle_min_sec: int = 15,
        idle_max_sec: int = 300,
        idle_factor: float = 2.0,
        silence_threshold: int = 3,
        enabled: bool = True,
        mode: str = "auto",
        rng: Optional[random.Random] = None,
    ) -> None:
        self.chance = min(max(float(chance), 0.0), 1.0)
        self.cooldown_sec = max(float(cooldown_sec), 0.0)
        self.idle_min_sec = max(float(idle_min_sec), 0.0)
        self.idle_max_sec = max(float(idle_max_sec), self.idle_min_sec)
        self.idle_factor = max(float(idle_factor), 1.0)
        self.silence_threshold = max(int(silence_threshold), 1)
        self.enabled = enabled
        self.mode = mode.lower()
        self._rng = rng or random.Random()
        self._states: dict[str, GateState] = {}

    def _state(self, stream_id: str) -> GateState:
        state = self._states.get(stream_id)
        if state is None:
            state = GateState(idle_interval=self.idle_min_sec)
            self._states[stream_id] = state
        return state

    def can_interject(self, stream_id: str, now: Optional[float] = None) -> bool:
        """Return True when an un-summoned batch may be sent to inference."""
        if not self.enabled or self.mode == "normal":
            return False
        now = time.monotonic() if now is None else now
        state = self._state(stream_id)

        if now < state.next_check_at:
            return False
        if (
            state.last_reply_at
            and now - state.last_reply_at < self.cooldown_sec
        ):
            state.next_check_at = max(
                state.next_check_at,
                state.last_reply_at + self.cooldown_sec,
            )
            return False
        chance = 1.0 if self.mode == "focus" else self.chance
        if chance <= 0.0 or self._rng.random() >= chance:
            self.note_silent(stream_id, now)
            return False
        return True

    def note_silent(self, stream_id: str, now: Optional[float] = None) -> None:
        """Record that a batch was not answered; back off progressively."""
        now = time.monotonic() if now is None else now
        state = self._state(stream_id)
        state.silent_streak += 1
        if state.silent_streak >= self.silence_threshold:
            state.idle_interval = min(
                state.idle_interval * self.idle_factor,
                self.idle_max_sec,
            )
            state.silent_streak = 0
        state.next_check_at = now + state.idle_interval

    def note_reply(self, stream_id: str, now: Optional[float] = None) -> None:
        """Reset the idle backoff after the girl actually replied."""
        now = time.monotonic() if now is None else now
        state = self._state(stream_id)
        state.last_reply_at = now
        state.silent_streak = 0
        state.idle_interval = self.idle_min_sec
        state.next_check_at = now

    def reset(self, stream_id: str) -> None:
        self._states.pop(stream_id, None)


def coerce_bool(value: Any, default: bool = False) -> bool:
    """Accept JSON booleans as well as common model-emitted strings."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes", "y", "on"}:
            return True
        if lowered in {"false", "0", "no", "n", "off"}:
            return False
    return default


def split_bubbles(
    text: str,
    *,
    max_len: int = 40,
    max_bubbles: int = 4,
) -> list[str]:
    """Split a reply into short chat bubbles, capped at ``max_bubbles``."""
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= max_len:
        return [text]

    pieces = re.split(r"(?<=[。！？!?~…；;:,、\n])", text)
    bubbles: list[str] = []
    for piece in pieces:
        piece = piece.strip()
        if not piece:
            continue
        if bubbles and len(bubbles[-1]) + len(piece) <= max_len:
            bubbles[-1] += piece
        else:
            bubbles.append(piece)

    while len(bubbles) > max_bubbles:
        first = bubbles.pop(0)
        second = bubbles.pop(0)
        bubbles.insert(0, f"{first} {second}")
    return bubbles


def _typo_candidates(text: str) -> list[int]:
    """Indices of adjacent alphanumeric characters that can be swapped."""
    return [
        index
        for index in range(len(text) - 1)
        if text[index].isalnum()
        and text[index + 1].isalnum()
        and text[index] != text[index + 1]
    ]


def _typo_one_bubble(text: str, rng: random.Random) -> str:
    candidates = _typo_candidates(text)
    if not candidates:
        return text
    index = rng.choice(candidates)
    chars = list(text)
    chars[index], chars[index + 1] = chars[index + 1], chars[index]
    return "".join(chars)


def maybe_apply_typo(
    bubbles: Sequence[str],
    character: str,
    typo_rates: Mapping[str, float],
    *,
    rng: Optional[random.Random] = None,
) -> list[str]:
    """
    Apply at most one deliberate "hand slip" typo per reply.

    Qwen's rate must be 0.0; DeepSeek and GLM use their configured low
    probabilities. The typo is one adjacent-character swap, never a change
    to bubble count or punctuation structure.
    """
    rate = float(typo_rates.get(character, 0.0))
    result = list(bubbles)
    if rate <= 0.0 or not result:
        return result
    rng = rng or random.Random()
    if rng.random() >= rate:
        return result

    candidates = [index for index, bubble in enumerate(result) if bubble]
    if not candidates:
        return result
    index = rng.choice(candidates)
    result[index] = _typo_one_bubble(result[index], rng)
    return result


_LATIN_TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _topic_tokens(text: str) -> set[str]:
    lowered = (text or "").lower()
    tokens = set(_LATIN_TOKEN_RE.findall(lowered))
    cjk = "".join(_CJK_RE.findall(lowered))
    tokens.update(cjk[index:index + 2] for index in range(len(cjk) - 1))
    return tokens


def is_topic_drifted(
    original_text: str,
    recent_text: str,
    *,
    threshold: float = 0.15,
) -> bool:
    """
    Cheap post-inference drift check.

    If the channel moved to an almost unrelated topic while the model was
    waiting, similarity falls below ``threshold``. Empty input is never
    considered drift.
    """
    tokens_a = _topic_tokens(original_text)
    tokens_b = _topic_tokens(recent_text)
    if not tokens_a or not tokens_b:
        return False
    overlap = len(tokens_a & tokens_b)
    similarity = overlap / max(1, min(len(tokens_a), len(tokens_b)))
    return similarity < threshold


def reaction_intent(value: Any) -> Optional[str]:
    """Normalize a reaction field that may be an emoji or a poke intent."""
    if not isinstance(value, str):
        return None
    stripped = value.strip().strip('"')
    if not stripped:
        return None
    lowered = stripped.lower()
    if lowered in {"poke", "拍一拍", "auto", "自动"}:
        return "poke"
    return stripped

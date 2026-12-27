"""
Unified 24-hour villa schedule (别墅统一日程).

The schedule is a global, persisted timeline of 8 three-hour slots. Each
slot carries the current activities of qwen/deepseek/glm. It is generated
once per local day while a model is online, with BACKGROUND priority and
preemption support; if generation is unavailable or invalid, the static
preset from config is used and persisted as a fallback.

Consumers:
  - chat prompt: current persona + roommates' activities in the current slot
  - Discord presence: current persona's activity in the current slot
  - slash commands: who is doing what right now
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional, Sequence

from config import (
    PERSONA_KEYS, SCHEDULE_LANG, SCHEDULE_RETRY_SEC,
    STATIC_VILLA_SCHEDULE_SLOTS,
)
from db import Database, database, persona_key
from llm_api import generate_villa_schedule
from state import get_character
from utils import now_local
from vram_scheduler import InferencePreempted

logger = logging.getLogger("vrsuite.schedule")


def _parse_boundary(value: Any) -> Optional[int]:
    """Parse 'HH:MM' / 'HH' / hour-int into minutes from midnight."""
    if isinstance(value, int):
        return value * 60 if 0 <= value <= 24 else None
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    match = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?", stripped)
    if not match:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2) or 0)
    if hour == 24 and minute == 0:
        return 24 * 60
    if not (0 <= hour < 24 and 0 <= minute < 60):
        return None
    return hour * 60 + minute


def _format_boundary(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def normalize_slots(raw_slots: Any) -> Optional[list[dict]]:
    """Validate and normalize LLM/static slots into contiguous 24h coverage."""
    if not isinstance(raw_slots, list) or not raw_slots:
        return None
    parsed: list[dict] = []
    for raw in raw_slots:
        if not isinstance(raw, dict):
            return None
        start = _parse_boundary(raw.get("start", raw.get("start_hour")))
        end = _parse_boundary(raw.get("end", raw.get("end_hour")))
        if start is None or end is None or end <= start:
            return None
        activities = {}
        for persona in PERSONA_KEYS:
            value = raw.get(persona)
            if value is None:
                value = raw.get(persona.upper())
            text = str(value or "").replace("\n", " ").strip()
            if not text:
                return None
            activities[persona] = text[:160]
        parsed.append({
            "start": _format_boundary(start),
            "end": _format_boundary(end),
            "start_minute": start,
            "end_minute": end,
            **activities,
        })

    parsed.sort(key=lambda slot: slot["start_minute"])
    expected = 0
    for slot in parsed:
        if slot["start_minute"] != expected:
            return None
        expected = slot["end_minute"]
    if expected != 24 * 60 or len(parsed) < 4:
        return None
    return parsed


@dataclass(frozen=True)
class VillaSchedule:
    date: str
    slots: tuple[dict, ...]
    source: str
    generated_at: float

    def slot_for_hour(self, hour: int) -> dict:
        minute = max(0, min(hour, 23)) * 60
        for slot in self.slots:
            if slot["start_minute"] <= minute < slot["end_minute"]:
                return slot
        return self.slots[-1]

    def activity(self, persona: str, hour: int) -> str:
        key = persona_key(persona)
        if key is None:
            return ""
        return str(self.slot_for_hour(hour).get(key) or "")

    def roommates(self, persona: str, hour: int) -> dict[str, str]:
        key = persona_key(persona)
        slot = self.slot_for_hour(hour)
        return {
            other: str(slot.get(other) or "")
            for other in PERSONA_KEYS
            if other != key
        }

    def snapshot(self, hour: int) -> dict[str, str]:
        slot = self.slot_for_hour(hour)
        return {key: str(slot.get(key) or "") for key in PERSONA_KEYS}


def static_schedule(date: str) -> VillaSchedule:
    slots = normalize_slots(STATIC_VILLA_SCHEDULE_SLOTS)
    if slots is None:
        raise ValueError("STATIC_VILLA_SCHEDULE_SLOTS is invalid")
    return VillaSchedule(
        date=date,
        slots=tuple(slots),
        source="fallback",
        generated_at=0.0,
    )


def _schedule_from_payload(
    payload: Any,
    date: str,
    *,
    source: str,
    generated_at: float,
) -> Optional[VillaSchedule]:
    if not isinstance(payload, dict):
        return None
    slots = normalize_slots(payload.get("slots"))
    if slots is None:
        return None
    return VillaSchedule(
        date=date,
        slots=tuple(slots),
        source=source,
        generated_at=generated_at,
    )


class ScheduleManager:
    def __init__(
        self,
        db: Optional[Database] = None,
        *,
        llm_call: Optional[
            Callable[[str, str], Awaitable[dict | None]]
        ] = None,
        runtime_state_fn: Optional[Callable[[], Any]] = None,
        lang: str = SCHEDULE_LANG,
        retry_sec: int = SCHEDULE_RETRY_SEC,
        now_fn: Callable[[], datetime] = now_local,
    ) -> None:
        self.db = db or database
        self.llm_call = llm_call or generate_villa_schedule
        self.runtime_state_fn = runtime_state_fn or get_character
        self.lang = lang
        self.retry_sec = max(int(retry_sec), 0)
        self.now_fn = now_fn
        self._last_attempt: dict[str, float] = {}
        self._lock = asyncio.Lock()

    async def _runtime_state(self) -> Optional[str]:
        state = self.runtime_state_fn()
        if inspect.isawaitable(state):
            state = await state
        return str(state) if state is not None else None

    def _now(self) -> datetime:
        return self.now_fn()

    def _date_and_hour(self) -> tuple[str, int]:
        now = self._now()
        return now.strftime("%Y-%m-%d"), now.hour

    async def _from_row(self, row: dict, date: str) -> Optional[VillaSchedule]:
        payload = row.get("schedule")
        schedule = _schedule_from_payload(
            payload,
            date,
            source=str(row.get("source") or "fallback"),
            generated_at=float(row.get("generated_at") or 0.0),
        )
        if schedule is not None:
            return schedule
        return None

    async def get_schedule(self) -> VillaSchedule:
        """Return today's persisted schedule, or the static fallback."""
        date, _ = self._date_and_hour()
        row = await self.db.get_schedule(date)
        if row:
            schedule = await self._from_row(row, date)
            if schedule is not None:
                return schedule
        return static_schedule(date)

    async def ensure_today(self, *, force: bool = False) -> VillaSchedule:
        """
        Generate today's schedule once if the model is online.

        A previously generated 'llm' row is returned unchanged. A persisted
        fallback is upgraded when a model is online; failed attempts are
        throttled by SCHEDULE_RETRY_SEC. A preempted call (chat arrived)
        leaves the fallback in place and retries on the next loop.
        """
        async with self._lock:
            now = self._now()
            date = now.strftime("%Y-%m-%d")
            now_ts = now.timestamp()
            row = await self.db.get_schedule(date)
            existing = await self._from_row(row, date) if row else None
            if existing is not None and existing.source == "llm":
                return existing

            state = await self._runtime_state()
            persona = persona_key(state or "")
            if persona is None:
                return existing or static_schedule(date)

            last_attempt = self._last_attempt.get(date, 0.0)
            if (
                not force
                and existing is not None
                and existing.source == "fallback"
                and now_ts - last_attempt < self.retry_sec
            ):
                return existing

            self._last_attempt[date] = now_ts
            try:
                payload = self.llm_call(date, self.lang)
                if inspect.isawaitable(payload):
                    payload = await payload
            except InferencePreempted:
                # Chat won the GPU. Do not throttle the next attempt.
                self._last_attempt.pop(date, None)
                return existing or static_schedule(date)
            except Exception as exc:
                logger.warning("Villa schedule generation failed: %s", exc)
                payload = None

            schedule = _schedule_from_payload(
                payload, date, source="llm", generated_at=now_ts,
            )
            if schedule is not None:
                await self.db.upsert_schedule(
                    date,
                    {"date": date, "slots": list(schedule.slots)},
                    source="llm",
                    generated_at=now_ts,
                )
                logger.info("🌅 Villa schedule generated for %s", date)
                return schedule

            fallback = static_schedule(date)
            await self.db.upsert_schedule(
                date,
                {"date": date, "slots": list(fallback.slots)},
                source="fallback",
                generated_at=now_ts,
            )
            logger.warning("Villa schedule fell back to static preset for %s", date)
            return fallback


# Process-wide fallback manager for slash commands/tests.
schedule_manager = ScheduleManager()

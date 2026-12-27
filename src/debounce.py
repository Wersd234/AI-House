"""
Bounded message debounce and loading cache.

This is the VRAM-friendly adaptation of MaiBot's message debounce idea:

  * a burst is held for ``debounce_sec`` after the latest message,
  * the whole batch may not live longer than ``max_wait_sec``,
  * the batch may not exceed ``max_messages``,
  * the callback receives one ordered ``MessageBatch``.

The debouncer is platform-neutral. Discord only supplies the message
objects; the metadata dictionary lets the caller carry trigger flags.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Deque, Dict, List, Optional

logger = logging.getLogger("vrsuite.debounce")


@dataclass(frozen=True)
class DebounceConfig:
    debounce_sec: float = 2.0
    max_wait_sec: float = 8.0
    max_messages: int = 8

    def __post_init__(self) -> None:
        if self.debounce_sec < 0:
            raise ValueError("debounce_sec must be >= 0")
        if self.max_wait_sec < 0:
            raise ValueError("max_wait_sec must be >= 0")
        if self.max_messages < 1:
            raise ValueError("max_messages must be >= 1")


@dataclass
class BufferedMessage:
    message: Any
    received_at: float
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class MessageBatch:
    stream_id: str
    items: tuple[BufferedMessage, ...]
    created_at: float

    @property
    def messages(self) -> list[Any]:
        return [item.message for item in self.items]

    @property
    def metadata(self) -> list[Dict[str, Any]]:
        return [item.metadata for item in self.items]

    def has_metadata(self, key: str) -> bool:
        return any(bool(item.metadata.get(key)) for item in self.items)

    def __len__(self) -> int:
        return len(self.items)

    def __bool__(self) -> bool:
        return bool(self.items)


@dataclass
class _StreamState:
    items: deque[BufferedMessage] = field(default_factory=deque)
    first_at: Optional[float] = None
    deadline: Optional[float] = None
    timer: Optional[asyncio.Task] = None


class DebounceBuffer:
    """Per-stream bounded debounce with one async flush callback."""

    def __init__(
        self,
        config: Optional[DebounceConfig] = None,
        on_flush: Optional[Callable[[MessageBatch], Awaitable[None]]] = None,
    ) -> None:
        self.config = config or DebounceConfig()
        self._on_flush = on_flush
        self._states: Dict[str, _StreamState] = {}

    def set_callback(self, on_flush: Callable[[MessageBatch], Awaitable[None]]) -> None:
        self._on_flush = on_flush

    def submit(
        self,
        stream_id: str,
        message: Any,
        *,
        metadata: Optional[Dict[str, Any]] = None,
        now: Optional[float] = None,
    ) -> int:
        """Append a message and schedule the batch flush. Returns batch size."""
        now = time.monotonic() if now is None else now
        state = self._states.setdefault(stream_id, _StreamState())
        if not state.items:
            state.first_at = now

        state.items.append(
            BufferedMessage(message=message, received_at=now,
                            metadata=dict(metadata or {}))
        )

        first_at = state.first_at if state.first_at is not None else now
        candidate = min(now + self.config.debounce_sec,
                        first_at + self.config.max_wait_sec)
        if state.deadline is not None and state.deadline <= now:
            # A batch that is already due must not be extended by late arrivals.
            new_deadline = state.deadline
        else:
            new_deadline = candidate
        if len(state.items) >= self.config.max_messages:
            new_deadline = min(new_deadline, now)
        state.deadline = new_deadline

        # The timer is cheap to replace; cancellation keeps the deadline
        # authoritative when a later message moves it.
        if state.timer is not None and not state.timer.done():
            state.timer.cancel()
        state.timer = asyncio.create_task(self._wait_and_flush(stream_id, state))
        return len(state.items)

    async def flush_now(self, stream_id: str) -> Optional[MessageBatch]:
        """Flush a stream immediately (used when a cached trigger wakes up)."""
        state = self._states.get(stream_id)
        if state is None or not state.items:
            return None
        if state.timer is not None and not state.timer.done():
            state.timer.cancel()
        state.timer = None
        batch = self._take_batch(stream_id, state)
        if batch is not None:
            await self._invoke_callback(batch)
        return batch

    def pending_count(self, stream_id: str) -> int:
        state = self._states.get(stream_id)
        return len(state.items) if state else 0

    def close(self) -> None:
        for state in self._states.values():
            if state.timer is not None and not state.timer.done():
                state.timer.cancel()
            state.items.clear()
            state.timer = None
        self._states.clear()

    def _take_batch(self, stream_id: str, state: _StreamState) -> Optional[MessageBatch]:
        if not state.items:
            state.first_at = None
            state.deadline = None
            return None
        items = tuple(state.items)
        state.items.clear()
        state.first_at = None
        state.deadline = None
        return MessageBatch(stream_id=stream_id, items=items,
                            created_at=time.monotonic())

    async def _invoke_callback(self, batch: MessageBatch) -> None:
        if self._on_flush is None:
            return
        try:
            await self._on_flush(batch)
        except Exception:
            logger.exception("Debounce flush callback failed for stream %s", batch.stream_id)

    async def _wait_and_flush(self, stream_id: str, state: _StreamState) -> None:
        try:
            while True:
                deadline = state.deadline
                if deadline is None:
                    return
                delay = deadline - time.monotonic()
                if delay <= 0:
                    break
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return

        # The timer is no longer active once we start flushing; a message
        # arriving during the callback starts a fresh batch.
        if state.timer is asyncio.current_task():
            state.timer = None
        batch = self._take_batch(stream_id, state)
        if batch is not None:
            await self._invoke_callback(batch)


@dataclass
class LoadingEntry:
    message: Any
    metadata: Dict[str, Any]
    received_at: float


class LoadingMessageCache:
    """Short-lived cache for strong triggers received while LOADING."""

    def __init__(self, ttl_sec: float = 30.0) -> None:
        if ttl_sec <= 0:
            raise ValueError("ttl_sec must be > 0")
        self.ttl_sec = ttl_sec
        self._entries: Dict[str, deque[LoadingEntry]] = {}

    def add(
        self,
        stream_id: str,
        message: Any,
        metadata: Optional[Dict[str, Any]] = None,
        *,
        now: Optional[float] = None,
    ) -> int:
        now = time.monotonic() if now is None else now
        queue = self._entries.setdefault(stream_id, deque())
        queue.append(
            LoadingEntry(message=message, metadata=dict(metadata or {}),
                         received_at=now)
        )
        return len(queue)

    def pop_ready(
        self,
        stream_id: str,
        *,
        now: Optional[float] = None,
    ) -> List[LoadingEntry]:
        """Drop expired entries and return all remaining entries for stream."""
        now = time.monotonic() if now is None else now
        queue = self._entries.pop(stream_id, None)
        if not queue:
            return []
        fresh: List[LoadingEntry] = []
        for entry in queue:
            if now - entry.received_at < self.ttl_sec:
                fresh.append(entry)
        return fresh

    def purge_expired(self, *, now: Optional[float] = None) -> int:
        """Drop expired entries across streams. Returns the number dropped."""
        now = time.monotonic() if now is None else now
        dropped = 0
        for stream_id in list(self._entries):
            queue = self._entries[stream_id]
            while queue and now - queue[0].received_at >= self.ttl_sec:
                queue.popleft()
                dropped += 1
            if not queue:
                self._entries.pop(stream_id, None)
        return dropped

    def stream_ids(self) -> List[str]:
        return list(self._entries)

    def __len__(self) -> int:
        return sum(len(queue) for queue in self._entries.values())

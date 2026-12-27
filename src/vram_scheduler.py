"""
Single-GPU inference scheduler (显卡单间调度器).

The host has exactly one local inference endpoint and one GPU, so only one
LLM request may be in flight at a time. This module is the single choke
point every local model call goes through:

  CHAT        real-time replies (highest priority)
  INTERACTIVE vision / presence / sticker tagging
  BACKGROUND  memory consolidation, dreaming, learning

The lock is priority-aware: waiters are kept in a heap and the highest
priority waiter is granted next. That prevents a low-priority background
job from blocking a chat reply while still guaranteeing mutual exclusion.

Nothing here imports discord.py or MaiBot; the scheduler is a pure asyncio
primitive and is unit-testable in isolation.
"""

from __future__ import annotations

import asyncio
import contextvars
import heapq
import itertools
import logging
import time
from contextlib import contextmanager
from enum import IntEnum
from typing import Awaitable, Callable, Iterator, Optional, TypeVar

logger = logging.getLogger("vrsuite.scheduler")

T = TypeVar("T")


class InferencePriority(IntEnum):
    """Lower value = more urgent."""

    CHAT = 0
    INTERACTIVE = 1
    BACKGROUND = 2


class InferencePreempted(Exception):
    """Raised when a background task was cancelled to serve a chat turn."""


_current_priority: contextvars.ContextVar[InferencePriority] = contextvars.ContextVar(
    "vram_inference_priority", default=InferencePriority.CHAT
)


@contextmanager
def inference_priority(priority: InferencePriority) -> Iterator[None]:
    """Set the priority used by nested ``_chat_once`` calls."""
    token = _current_priority.set(InferencePriority(priority))
    try:
        yield
    finally:
        _current_priority.reset(token)


def current_priority() -> InferencePriority:
    return _current_priority.get()


class _Waiter:
    __slots__ = (
        "priority", "seq", "event", "granted", "cancelled",
        "preemptible", "task", "preempted",
    )

    def __init__(
        self,
        priority: InferencePriority,
        seq: int,
        *,
        preemptible: bool = False,
        task: Optional[asyncio.Task] = None,
    ) -> None:
        self.priority = priority
        self.seq = seq
        self.event = asyncio.Event()
        self.granted = False
        self.cancelled = False
        self.preemptible = preemptible
        self.task = task
        self.preempted = False

    def __lt__(self, other: "_Waiter") -> bool:
        return (self.priority, self.seq) < (other.priority, other.seq)


class PriorityLock:
    """A priority-aware exclusive lock (one holder at a time)."""

    def __init__(self) -> None:
        self._heap: list[_Waiter] = []
        self._seq = itertools.count()
        self._held = False
        self._owner: Optional[_Waiter] = None

    def locked(self) -> bool:
        return self._held

    def _discard_cancelled(self) -> None:
        while self._heap and self._heap[0].cancelled:
            heapq.heappop(self._heap)

    def _grant_next(self) -> None:
        if self._held:
            return
        while self._heap:
            waiter = heapq.heappop(self._heap)
            if waiter.cancelled:
                continue
            waiter.granted = True
            self._held = True
            self._owner = waiter
            waiter.event.set()
            return

    async def acquire(self, priority: InferencePriority = InferencePriority.CHAT) -> _Waiter:
        return await self.acquire_with_preemption(priority)

    async def acquire_with_preemption(
        self,
        priority: InferencePriority = InferencePriority.CHAT,
        *,
        preemptible: bool = False,
        task: Optional[asyncio.Task] = None,
    ) -> _Waiter:
        waiter = _Waiter(
            InferencePriority(priority), next(self._seq),
            preemptible=preemptible, task=task,
        )
        heapq.heappush(self._heap, waiter)
        self._discard_cancelled()
        if self._held:
            self._maybe_preempt(waiter)
        try:
            while True:
                if self._owner is waiter:
                    return waiter
                if not self._held and self._heap and self._heap[0] is waiter:
                    heapq.heappop(self._heap)
                    self._held = True
                    self._owner = waiter
                    return waiter
                await waiter.event.wait()
                waiter.event.clear()
        except asyncio.CancelledError:
            waiter.cancelled = True
            if self._owner is waiter:
                # Granted but cancelled before it could take ownership.
                self._held = False
                self._owner = None
                self._grant_next()
            else:
                self._discard_cancelled()
                if not self._held:
                    self._grant_next()
            raise

    def _maybe_preempt(self, incoming: _Waiter) -> None:
        owner = self._owner
        if owner is None or not owner.preemptible:
            return
        if incoming.priority >= owner.priority:
            return
        owner.preempted = True
        if owner.task is not None and not owner.task.done():
            owner.task.cancel()

    def release(self) -> None:
        if self._owner is None:
            raise RuntimeError("PriorityLock.release() called while not held")
        self._owner = None
        self._held = False
        self._grant_next()


class InferenceScheduler:
    """Serializes all local model calls and records lightweight stats."""

    def __init__(self) -> None:
        self._lock = PriorityLock()
        self.stats = {
            "completed": 0,
            "failed": 0,
            "preempted": 0,
            "completed_by_priority": {},
        }

    @property
    def locked(self) -> bool:
        return self._lock.locked()

    async def run(
        self,
        factory: Callable[[], Awaitable[T]],
        *,
        priority: Optional[InferencePriority] = None,
        name: str = "llm",
        preemptible: bool = False,
    ) -> T:
        """
        Run one local inference call under the single-card lock.

        ``factory`` is a zero-argument callable returning an awaitable (not an
        already-created coroutine) so cancellation while waiting in the queue
        never leaks an un-awaited coroutine.
        """
        resolved = InferencePriority(priority) if priority is not None else current_priority()
        waiter = await self._lock.acquire_with_preemption(
            resolved, preemptible=preemptible,
            task=asyncio.current_task(),
        )
        started = time.monotonic()
        success = False
        try:
            try:
                result = await factory()
            except asyncio.CancelledError:
                if waiter.preempted:
                    self.stats["preempted"] += 1
                    raise InferencePreempted(name) from None
                raise
            if waiter.preempted:
                self.stats["preempted"] += 1
                raise InferencePreempted(name)
            success = True
            return result
        except InferencePreempted:
            self.stats["failed"] += 1
            raise
        except BaseException:
            self.stats["failed"] += 1
            raise
        finally:
            self._lock.release()
            if success:
                elapsed_ms = (time.monotonic() - started) * 1000.0
                self.stats["completed"] += 1
                key = resolved.name
                self.stats["completed_by_priority"][key] = (
                    self.stats["completed_by_priority"].get(key, 0) + 1
                )
                logger.debug(
                    "VRAM scheduler: %s priority=%s finished in %.0f ms",
                    name,
                    key,
                    elapsed_ms,
                )


# Process-wide singleton: every module that calls the local backend uses it.
inference_scheduler = InferenceScheduler()

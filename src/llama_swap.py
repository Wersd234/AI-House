"""
llama-swap adapter + empty-GPU auto-wakeup controller.

llama-swap exposes GET /running (root path) with a list of actual loaded
or starting model IDs. Virtual aliases such as ``current`` are ignored.
When the GPU is empty and auto-wakeup is enabled, the controller pulls the
configured Qwen model back into VRAM with a minimal one-token request.

The controller is deliberately independent of Discord and unit-testable
with injected probe/discover/wake functions.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional, Sequence

import httpx

from config import (
    AUTO_WAKEUP_QWEN, CHARACTER_KEYWORDS, DEFAULT_WAKEUP_MODEL,
    LLM_BASE_URL, LLM_API_KEY, SNIFFER_TIMEOUT_SEC,
    WAKEUP_COOLDOWN_SEC, WAKEUP_MAX_FAILURES,
)
from sniffer import set_active_model_id

logger = logging.getLogger("vrsuite.llama_swap")

VIRTUAL_ALIASES = frozenset({"current", "auto", "*"})
NON_CHAT_KEYWORDS = (
    "embed", "embedding", "rerank", "reranker", "whisper", "tts",
    "speech", "audio", "clip", "bge", "nomic-embed", "text-embedding",
    "stable-diffusion", "sdxl", "flux",
)
STARTING_STATES = frozenset({"starting", "loading", "warming", "downloading"})


@dataclass(frozen=True)
class RunningModel:
    id: str
    state: str = ""


@dataclass(frozen=True)
class RunningProbe:
    """Result of GET /running: ok / not_found / unreachable."""

    status: str
    models: tuple[RunningModel, ...] = ()
    error: str = ""


@dataclass(frozen=True)
class WakeupDecision:
    action: str
    character: Optional[str] = None
    model_id: Optional[str] = None
    reason: str = ""


def _root_base(base_url: Optional[str] = None) -> str:
    base = (base_url or LLM_BASE_URL).strip().rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    return base


def _headers(api_key: Optional[str] = None) -> dict[str, str]:
    key = LLM_API_KEY if api_key is None else api_key
    return {"Authorization": f"Bearer {key}"} if key else {}


def is_virtual_alias(model_id: str) -> bool:
    lowered = (model_id or "").strip().lower()
    if lowered in VIRTUAL_ALIASES:
        return True
    return lowered.startswith("current/") or lowered.startswith("current-")


def is_chat_model(model_id: str) -> bool:
    lowered = (model_id or "").strip().lower()
    if not lowered or is_virtual_alias(lowered):
        return False
    return not any(token in lowered for token in NON_CHAT_KEYWORDS)


def _character_for_model(model_id: str) -> Optional[str]:
    lowered = (model_id or "").lower()
    for keyword, character in CHARACTER_KEYWORDS:
        if keyword in lowered:
            return character
    return None


def parse_running_payload(payload: Any) -> tuple[RunningModel, ...]:
    """Normalize llama-swap /running JSON (array or object) into models."""
    items: Any
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        items = None
        for key in ("running", "models", "data"):
            value = payload.get(key)
            if isinstance(value, list):
                items = value
                break
        if items is None and any(
            key in payload for key in ("id", "model", "name", "model_id")
        ):
            items = [payload]
        else:
            items = items or []
    else:
        items = []

    models: list[RunningModel] = []
    for item in items:
        if isinstance(item, str):
            model_id = item.strip()
            state = "ready"
        elif isinstance(item, dict):
            model_id = str(
                item.get("id")
                or item.get("model")
                or item.get("model_id")
                or item.get("name")
                or ""
            ).strip()
            state = str(
                item.get("state")
                or item.get("status")
                or item.get("phase")
                or ("ready" if item.get("ready") else "")
            ).lower()
        else:
            continue
        if model_id:
            models.append(RunningModel(model_id, state))
    models_tuple = tuple(models)
    # Parse is the entry point for GET /running payloads, so record the
    # matched real model immediately (classify_running also records it on
    # every controller probe).
    classify_running(models_tuple)
    return models_tuple


def filter_targets(
    models: Sequence[RunningModel],
) -> list[RunningModel]:
    """Actual chat models that map to Qwen/DeepSeek/GLM."""
    return [
        model for model in models
        if is_chat_model(model.id) and _character_for_model(model.id)
    ]


def classify_running(
    models: Sequence[RunningModel],
) -> tuple[Optional[str], Optional[str]]:
    """
    Return (character_or_LOADING_or_None, model_id).

    Ready targets win over starting targets; starting targets report LOADING.
    """
    targets = filter_targets(models)
    for model in targets:
        if model.state == "ready":
            # Persist the real route name (not the character enum, not
            # "current"/LLM_MODEL) so every later LLM call binds to it.
            set_active_model_id(model.id)
            return _character_for_model(model.id), model.id
    for model in targets:
        if model.state in STARTING_STATES:
            # The target is real and known while it loads; chat itself is
            # blocked by the LOADING runtime state, but keeping this ID is
            # useful for logs/the next ready probe.
            set_active_model_id(model.id)
            return "LOADING", model.id
    set_active_model_id(None)
    return None, None


async def probe_running(
    base_url: Optional[str] = None,
    *,
    timeout: Optional[float] = None,
    api_key: Optional[str] = None,
) -> RunningProbe:
    """GET /running. 404 means direct single-model service (fallback)."""
    base = (base_url or LLM_BASE_URL).strip().rstrip("/")
    root = _root_base(base)
    urls = [f"{root}/running"]
    if base.endswith("/v1"):
        urls.append(f"{base}/running")
    timeout = SNIFFER_TIMEOUT_SEC if timeout is None else timeout

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            for url in urls:
                response = await client.get(url, headers=_headers(api_key))
                if response.status_code == 200:
                    try:
                        payload = response.json()
                    except (ValueError, TypeError) as exc:
                        set_active_model_id(None)
                        return RunningProbe(
                            "unreachable", error=f"invalid /running JSON: {exc}"
                        )
                    return RunningProbe(
                        "ok", models=parse_running_payload(payload)
                    )
                if response.status_code == 404:
                    continue
                set_active_model_id(None)
                return RunningProbe(
                    "unreachable",
                    error=f"GET /running returned HTTP {response.status_code}",
                )
    except (httpx.ConnectError, httpx.TimeoutException, httpx.HTTPError) as exc:
        set_active_model_id(None)
        return RunningProbe("unreachable", error=str(exc))
    except Exception as exc:
        set_active_model_id(None)
        return RunningProbe("unreachable", error=str(exc))
    set_active_model_id(None)
    return RunningProbe("not_found")


async def discover_default_qwen(
    base_url: Optional[str] = None,
    *,
    timeout: Optional[float] = None,
    api_key: Optional[str] = None,
) -> Optional[str]:
    """Discover the first real (non-alias, chat) model containing 'qwen'."""
    base = (base_url or LLM_BASE_URL).strip().rstrip("/")
    root = _root_base(base)
    urls = [f"{root}/v1/models", f"{root}/models"]
    timeout = SNIFFER_TIMEOUT_SEC if timeout is None else timeout
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            for url in urls:
                response = await client.get(url, headers=_headers(api_key))
                if response.status_code != 200:
                    continue
                try:
                    payload = response.json()
                except (ValueError, TypeError):
                    continue
                entries = payload.get("data", []) if isinstance(payload, dict) else payload
                if not isinstance(entries, list):
                    continue
                for entry in entries:
                    model_id = (
                        entry.get("id") if isinstance(entry, dict)
                        else str(entry)
                    )
                    if (
                        model_id
                        and "qwen" in str(model_id).lower()
                        and is_chat_model(str(model_id))
                    ):
                        return str(model_id)
    except (httpx.ConnectError, httpx.TimeoutException, httpx.HTTPError) as exc:
        logger.debug("Default wakeup model discovery failed: %s", exc)
    except Exception as exc:
        logger.debug("Default wakeup model discovery errored: %s", exc)
    return None


async def wakeup_model(
    model_id: str,
    base_url: Optional[str] = None,
    *,
    timeout: Optional[float] = None,
    api_key: Optional[str] = None,
) -> bool:
    """Send the minimal chat request that asks llama-swap to load Qwen."""
    if not model_id or not is_chat_model(model_id):
        return False
    root = _root_base(base_url)
    timeout = SNIFFER_TIMEOUT_SEC if timeout is None else timeout
    payload = {
        "model": model_id,
        "messages": [{"role": "user", "content": "."}],
        "max_tokens": 1,
        "stream": False,
    }
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                f"{root}/v1/chat/completions",
                json=payload,
                headers=_headers(api_key),
            )
        if not (200 <= response.status_code < 300):
            body = getattr(response, "text", "") or ""
            logger.warning(
                "Auto-wakeup POST failed: requested model=%s HTTP %s %s",
                model_id, response.status_code, body[:300],
            )
            return False
        return True
    except (httpx.ConnectError, httpx.TimeoutException, httpx.HTTPError) as exc:
        logger.debug("Auto-wakeup request failed (%s): %s", model_id, exc)
        return False
    except Exception as exc:
        logger.debug("Auto-wakeup request errored (%s): %s", model_id, exc)
        return False


class AutoWakeupController:
    """
    Decide what to do with one /running probe.

    State transitions:
      empty + enabled + cooldown ok + failures < limit
        -> optional on_loading callback, then wake_fn(model)
        -> action "wake_requested" (wake POST runs asynchronously)
      empty while a wake POST is still in flight -> "wake_in_flight"
      ready target -> "switch"
      starting target -> "loading" (never re-trigger)
      dormant -> "dormant"
      unreachable -> "unreachable" (never wake)
      not_found -> "not_found" (direct model fallback)
    """

    def __init__(
        self,
        *,
        enabled: bool = AUTO_WAKEUP_QWEN,
        default_model: str = DEFAULT_WAKEUP_MODEL,
        cooldown_sec: int = WAKEUP_COOLDOWN_SEC,
        failure_limit: int = WAKEUP_MAX_FAILURES,
        now_fn: Callable[[], float] = time.monotonic,
        discover_fn: Optional[Callable[[], Awaitable[Optional[str]]]] = None,
        wake_fn: Optional[Callable[[str], Awaitable[bool]]] = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.default_model = (default_model or "").strip()
        self.cooldown_sec = max(int(cooldown_sec), 0)
        self.failure_limit = max(int(failure_limit), 1)
        self.now_fn = now_fn
        self.discover_fn = discover_fn or discover_default_qwen
        self.wake_fn = wake_fn or wakeup_model
        self._resolved_model: Optional[str] = (
            self.default_model
            if self.default_model
            and not is_virtual_alias(self.default_model)
            and is_chat_model(self.default_model)
            else None
        )
        self._last_attempt: Optional[float] = None
        self._failures = 0
        self._pending_wake = False
        self._wake_task: Optional[asyncio.Task] = None
        self._wake_model: Optional[str] = None
        self._lock = asyncio.Lock()

    async def _call(self, fn, *args):
        result = fn(*args)
        if inspect.isawaitable(result):
            return await result
        return result

    def _cancel_wake_task_locked(self) -> None:
        task = self._wake_task
        self._wake_task = None
        self._wake_model = None
        if task is not None and not task.done():
            task.cancel()

    async def _run_wake(self, model_id: str) -> bool:
        success = False
        try:
            success = bool(await self._call(self.wake_fn, model_id))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Auto-wakeup failed for %s: %s", model_id, exc)
        async with self._lock:
            self._wake_task = None
            self._wake_model = None
            if success:
                self._pending_wake = True
            else:
                self._pending_wake = False
                self._failures += 1
        return success

    async def wait_for_wake(self) -> None:
        """Await the current in-flight wake request (tests / shutdown)."""
        task = self._wake_task
        if task is not None:
            await task

    async def cancel_pending(self) -> None:
        """Cancel an in-flight wake request (e.g. host enters dormant mode)."""
        async with self._lock:
            self._pending_wake = False
            self._cancel_wake_task_locked()

    async def handle_probe(
        self,
        probe: RunningProbe,
        *,
        dormant: bool = False,
        force: bool = False,
        on_loading: Optional[Callable[[], Any]] = None,
    ) -> WakeupDecision:
        async with self._lock:
            if dormant:
                self._pending_wake = False
                self._failures = 0
                self._cancel_wake_task_locked()
                set_active_model_id(None)
                return WakeupDecision("dormant")

            if probe.status == "unreachable":
                self._pending_wake = False
                self._cancel_wake_task_locked()
                set_active_model_id(None)
                return WakeupDecision("unreachable", reason=probe.error)
            if probe.status == "not_found":
                self._pending_wake = False
                self._cancel_wake_task_locked()
                set_active_model_id(None)
                return WakeupDecision("not_found")
            if probe.status != "ok":
                return WakeupDecision("unreachable", reason="unknown probe status")

            character, model_id = classify_running(probe.models)
            if character == "LOADING":
                self._pending_wake = False
                self._failures = 0
                return WakeupDecision(
                    "loading", model_id=model_id,
                    reason="a target model is starting",
                )
            if character:
                self._pending_wake = False
                self._failures = 0
                return WakeupDecision(
                    "switch", character=character, model_id=model_id,
                    reason="a target model is ready",
                )

            if self._wake_task is not None and not self._wake_task.done():
                return WakeupDecision(
                    "wake_in_flight", model_id=self._wake_model,
                    reason="wake request is still in flight",
                )

            # Empty GPU. A previous wake request that never materialized
            # counts as a failure so retries eventually circuit-break.
            if self._pending_wake:
                self._failures += 1
                self._pending_wake = False

            if force:
                self._failures = 0
                self._last_attempt = None
            elif not self.enabled:
                return WakeupDecision(
                    "disabled", reason="AUTO_WAKEUP_QWEN=false",
                )
            elif self._failures >= self.failure_limit:
                return WakeupDecision(
                    "circuit_open", reason="too many failed wake attempts",
                )

            now = self.now_fn()
            if (
                not force
                and self._last_attempt is not None
                and now - self._last_attempt < self.cooldown_sec
            ):
                return WakeupDecision(
                    "cooldown", reason="wakeup cooldown active",
                )

            model_id = self._resolved_model
            if not model_id:
                discovered = await self._call(self.discover_fn)
                if discovered and not is_virtual_alias(discovered):
                    model_id = str(discovered)
                    if is_chat_model(model_id):
                        self._resolved_model = model_id
                if not model_id:
                    self._failures += 1
                    return WakeupDecision(
                        "no_model",
                        reason="no real qwen model found in /v1/models",
                    )

            self._last_attempt = now
            if on_loading is not None:
                await self._call(on_loading)
            self._pending_wake = True
            self._wake_model = model_id
            self._wake_task = asyncio.create_task(self._run_wake(model_id))
            return WakeupDecision(
                "wake_requested", model_id=model_id,
                reason="minimal chat request sent asynchronously to llama-swap",
            )


auto_wakeup_controller = AutoWakeupController()

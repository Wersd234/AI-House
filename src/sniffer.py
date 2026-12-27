"""
Model Sniffer (心跳嗅探器) — polls the local inference endpoint and
reports which character is currently awake.

This is the heart of the "显卡单间" worldview: the bot never lets users
switch characters — it simply detects which model the host loaded and
updates the active character accordingly.

Probe logic
-----------
1. GET <base>/v1/models (or /models) with a short timeout.
2. Inspect the first model ID returned:
    - contains "deepseek" → DEEPSEEK (小鲸鱼)
    - contains "qwen"     → QWEN (千问大小姐)
    - contains "glm"      → GLM (小狐狸)
    - otherwise            → ALL_SLEEP (unknown / not mapped)
3. Connection-refused or timeout → ALL_SLEEP (全员断电休眠).

The sniffer is a pure probe; it does NOT persist state. Persistence and
state-change hooks live in state.py, which is fed by this module.
"""

from typing import Optional

import httpx

from config import (
    logger, LLM_BASE_URL, LLM_API_KEY,
    SNIFFER_TIMEOUT_SEC, SNIFFER_PROBE_PATHS,
    CHARACTER_KEYWORDS,
)


def _detect_model_id() -> Optional[str]:
    """
    Query the inference endpoint and return the first model ID string,
    or None if the endpoint is unreachable / empty.

    The base URL may or may not include the /v1 suffix, so we try both
    probe paths against a cleaned base.
    """
    base = LLM_BASE_URL.rstrip("/v1").rstrip("/")
    headers = {"Authorization": f"Bearer {LLM_API_KEY}"} if LLM_API_KEY else {}

    for path in SNIFFER_PROBE_PATHS:
        try:
            resp = httpx.get(
                f"{base}{path}",
                timeout=SNIFFER_TIMEOUT_SEC,
                headers=headers,
            )
            if resp.status_code != 200:
                logger.debug("Probe %s%s → HTTP %s", base, path, resp.status_code)
                continue
            data = resp.json()
            models = data.get("data", [])
            if models and isinstance(models, list):
                model_id = models[0].get("id", "")
                if model_id:
                    return model_id
        except (httpx.ConnectError, httpx.TimeoutException, httpx.HTTPError) as exc:
            logger.debug("Probe %s%s failed: %s", base, path, type(exc).__name__)
            continue
        except Exception as exc:
            logger.debug("Probe %s%s errored: %s", base, path, exc)
            continue
    return None


VIRTUAL_MODEL_ALIASES = frozenset({"current", "auto", "*", "default"})


def clean_model_id(model_id: Optional[str]) -> Optional[str]:
    """Return a real, routable model ID; reject virtual/stale aliases."""
    cleaned = str(model_id or "").strip()
    if not cleaned:
        return None
    lowered = cleaned.lower()
    if lowered in VIRTUAL_MODEL_ALIASES:
        return None
    if lowered.startswith("current/") or lowered.startswith("current-"):
        return None
    return cleaned


# ── Discovered model ID cache ──────────────────────────────────────
# The openai SDK *requires* a model field (Ollama validates it too),
# but we never hard-code one — the sniffer discovers whatever the host
# actually loaded and every chat/presence/memory call uses that.
_last_model_id: Optional[str] = None
# Live active model from GET /running (or the direct /v1/models fallback).
# This is the authoritative model field for every regular LLM request;
# DEFAULT_WAKEUP_MODEL is intentionally handled separately by llama_swap.
_active_model_id: Optional[str] = None


def get_sniffed_model() -> Optional[str]:
    """The model ID discovered by the last successful probe (or None)."""
    return _last_model_id


def get_active_model_id() -> Optional[str]:
    """The real model ID currently routed by llama-swap, if known."""
    return _active_model_id


def set_active_model_id(model_id: Optional[str]) -> None:
    """Record the live model ID matched from /running (never an alias)."""
    global _active_model_id, _last_model_id
    cleaned = clean_model_id(model_id)
    _active_model_id = cleaned
    _last_model_id = cleaned


def set_sniffed_model(model_id: Optional[str]) -> None:
    global _last_model_id, _active_model_id
    cleaned = clean_model_id(model_id)
    _last_model_id = cleaned
    # A virtual alias (for example "current") must never become the model
    # used by a regular chat call. A real discovered ID is also the live
    # active ID until /running reports a different one.
    _active_model_id = cleaned


def sniff_character() -> str:
    """
    Probe the endpoint and return the active character key:
    'QWEN', 'DEEPSEEK', 'GLM', or 'ALL_SLEEP'.

    This is the single source of truth for "who is awake". A successful
    probe also caches the model ID (see get_sniffed_model).
    """
    model_id = _detect_model_id()
    if not model_id:
        set_sniffed_model(None)
        logger.info("Model sniffer: endpoint unreachable → ALL_SLEEP")
        return "ALL_SLEEP"

    set_sniffed_model(model_id)
    lowered = model_id.lower()
    for keyword, character in CHARACTER_KEYWORDS:
        if keyword in lowered:
            logger.info("Model sniffer: '%s' → %s", model_id, character)
            return character

    logger.info("Model sniffer: '%s' → ALL_SLEEP (unmapped model)", model_id)
    return "ALL_SLEEP"


def resolve_runtime_state(
    character: str,
    consecutive_failures: int,
    failures_to_sleep: int,
) -> str:
    """
    Collapse the persisted character + probe failures into a runtime state.

    A healthy probe keeps ``character``. A short failure streak is LOADING
    (the host may be swapping weights); sustained failure is ALL_SLEEP.
    The persisted state intentionally stays on the previous character while
    loading, so the handover hook only fires once a new model is confirmed.
    """
    if consecutive_failures <= 0:
        return character
    if consecutive_failures >= failures_to_sleep:
        return "ALL_SLEEP"
    return "LOADING"

"""
LLM API interface — thin wrapper around OpenAI-compatible backends.

Supports:
  - Standard chat completions (vLLM / Ollama / SGLang / LMDeploy / DeepSeek)
  - JSON-mode extraction from model output (brace-matching, not regex)
  - Reply sanitising: strips chain-of-thought wrappers, inner-monologue,
    and excess punctuation so the girl "talks like a real group member".

This module is largely inherited from Project Amadeus' llm_api.py.
"""

import datetime
import base64
import json
import re
from openai import AsyncOpenAI

from config import (
    logger, LLM_BASE_URL, LLM_API_KEY,
    CHAT_SAMPLING, CHAT_SAMPLING_EXTRA, MEMORY_SAMPLING,
    MAX_REPLY_TOKENS, MAX_MEMORY_TOKENS, MAX_BUBBLES,
    MAX_DREAM_TOKENS, MAX_STICKER_TAG_TOKENS, MAX_SCHEDULE_TOKENS,
    PRESENCE_MAX_TOKENS, PRESENCE_SAMPLING,
    THINKING_TOKEN_MULTIPLIER, THINKING_TOKEN_CEILING,
    THINKING_MODEL_KEYWORDS, DISABLE_THINKING,
    SYSTEM_PROMPTS,
)
from heart_flow import coerce_bool, reaction_intent, split_bubbles
from preprocess import clean_reaction
from sniffer import get_sniffed_model, get_active_model_id
from utils import now_local
from vram_scheduler import (
    InferencePreempted, InferencePriority, inference_priority,
    inference_scheduler,
)

# Single shared client — httpx connection pooling is handled internally.
# Model name is intentionally NOT hard-coded; the caller may override
# via kwargs (see generate_reply's model kwarg).
_llm_client = AsyncOpenAI(base_url=LLM_BASE_URL, api_key=LLM_API_KEY)

# Virtual/legacy aliases must never be sent as the model field. In
# particular, a stale LLM_MODEL=current (or an explicit "current") cannot
# override the real model ID discovered from llama-swap /running.
_VIRTUAL_MODEL_ALIASES = frozenset({"current", "auto", "*", "default"})


class LLMOutOfMemoryError(RuntimeError):
    """Raised when the local backend reports VRAM exhaustion."""


class LLMModelNotFoundError(RuntimeError):
    """Raised when llama-swap rejects the requested model route (HTTP 404)."""

    def __init__(self, requested_model: str, message: str = "") -> None:
        self.requested_model = requested_model
        detail = f": {message}" if message else ""
        super().__init__(
            f"no router for requested model {requested_model!r} (HTTP 404{detail})"
        )


class LLMTimeoutError(RuntimeError):
    """Raised when the backend connection times out."""

    def __init__(self, requested_model: str, message: str = "") -> None:
        self.requested_model = requested_model
        detail = f": {message}" if message else ""
        super().__init__(
            f"LLM request timed out for requested model {requested_model!r}{detail}"
        )


def _status_code(exc: BaseException) -> int | None:
    """Best-effort HTTP status extraction across OpenAI/httpx exceptions."""
    for attr in ("status_code", "status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    response = getattr(exc, "response", None)
    value = getattr(response, "status_code", None)
    if isinstance(value, int):
        return value
    return None


def is_model_route_not_found(exc: BaseException) -> bool:
    """True for llama-swap's ``404 - no router for requested model``."""
    message = str(exc).lower()
    if _status_code(exc) == 404:
        return True
    if "no router for requested model" in message:
        return True
    return "404" in message and (
        "no router" in message or "model not found" in message
    )


def is_timeout_error(exc: BaseException) -> bool:
    """True for connection/read timeouts, including wrapped OpenAI errors."""
    if isinstance(exc, TimeoutError):
        return True
    name = type(exc).__name__.lower()
    return "timeout" in name or "timed out" in str(exc).lower()


def is_oom_error(exc: BaseException) -> bool:
    """Recognize common local-backend VRAM exhaustion messages."""
    message = str(exc).lower()
    return any(
        marker in message
        for marker in (
            "out of memory",
            "cuda oom",
            "cuda error: out of memory",
            "cudaoutofmemory",
            "hip out of memory",
            "insufficient memory",
            "memory allocation",
            "vram exhausted",
        )
    ) or bool(re.search(r"\boom\b", message))


# ═══════════════════════════════════════════════════════════════════
# JSON Extraction
# ═══════════════════════════════════════════════════════════════════

def _extract_json(text: str) -> dict | None:
    """Extract the first valid JSON object using brace-depth balancing."""
    start = text.find("{")
    while start != -1:
        depth = 0
        for i in range(start, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    candidate = text[start:i + 1]
                    try:
                        return json.loads(candidate)
                    except json.JSONDecodeError:
                        break
        start = text.find("{", start + 1)
    return None


# ═══════════════════════════════════════════════════════════════════
# Thinking-Model Handling (思维链防溢出)
# ═══════════════════════════════════════════════════════════════════

def _is_routable_model(model_id: str | None) -> bool:
    cleaned = str(model_id or "").strip()
    if not cleaned:
        return False
    lowered = cleaned.lower()
    if lowered in _VIRTUAL_MODEL_ALIASES:
        return False
    return not (
        lowered.startswith("current/") or lowered.startswith("current-")
    )


def _resolve_model(model: str | None) -> str:
    """
    Resolve the model field for one regular request.

    Resolution order:
      1. the live real model ID recorded from GET /running (mandatory:
         stale ``LLM_MODEL``/``"current"``/explicit values must not override
         it while a model is on duty);
      2. an explicitly supplied real model ID (direct/native callers/tests);
      3. the last real ID discovered by the direct sniffer;
      4. ``"default"`` only when no real ID is known (SDK needs a field).

    ``DEFAULT_WAKEUP_MODEL`` is deliberately not handled here: only the
    empty-GPU auto-wakeup path may use that configured target.
    """
    active = get_active_model_id()
    if _is_routable_model(active):
        return active.strip()
    for candidate in (model, get_sniffed_model()):
        if _is_routable_model(candidate):
            return str(candidate).strip()
    return "default"


def _is_thinking_model(model_id: str) -> bool:
    """True if the model ID looks like a chain-of-thought emitter."""
    lowered = (model_id or "").lower()
    return any(k in lowered for k in THINKING_MODEL_KEYWORDS)


def _thinking_budget(base: int, model_id: str) -> int:
    """Output-token budget for the model being called.

    max_tokens also caps the reasoning stream, so thinking models get
    base × multiplier (capped by the ceiling). Non-thinking models keep
    the base budget untouched.
    """
    if not _is_thinking_model(model_id):
        return base
    return max(base, min(int(base * THINKING_TOKEN_MULTIPLIER), THINKING_TOKEN_CEILING))


# DeepSeek thinking models served *without* a reasoning parser (vLLM /
# SGLang raw passthrough) leak the CoT straight into content using the
# chat-template channel protocol:
#
#   <｜channel｜>thinking<｜message｜> …reasoning…
#   <｜channel｜>final<｜message｜>    …the actual answer…
#
# (V3.1 uses channel names analysis/final — same shape; the pipe token
# may render full-width ｜ or half-width | depending on the server.)
#
# Without the closing  final  channel the whole output is CoT and the
# answer never started — that's the overflow case.
_FINAL_CHANNEL_RE = re.compile(
    r"<\|{1,2}\s*channel\s*\|{0,2}>\s*final\s*(?:<\|{1,2}\s*message\s*\|{1,2}>)?", re.I)
_OPEN_CHANNEL_RE = re.compile(
    r"<\|{1,2}\s*channel\s*\|{0,2}>\s*(?:thinking|analysis|thought)", re.I)


def _split_channel_cot(text: str) -> tuple[str, bool]:
    """
    Split DeepSeek channel-format output into (answer, truncated).

    Returns (answer_text, answered). ``answered`` is False when the
    model was mid-thinking and got cut off before the final channel —
    i.e. chain-of-thought overflowed the token budget.
    """
    # Normalise the full-width pipe glyph the template can emit.
    text = text.replace("｜", "|")
    m = list(_FINAL_CHANNEL_RE.finditer(text))
    if m:
        return text[m[-1].end():].strip(), True
    # No final channel: either pure CoT with no answer, or a plain
    # non-thinking reply that never used channels at all.
    if _OPEN_CHANNEL_RE.search(text):
        return "", False
    return text.strip(), True


# ═══════════════════════════════════════════════════════════════════
# Reply Sanitising
# ═══════════════════════════════════════════════════════════════════

_COT_PATTERNS = [
    (r"<\|channel>thought.*?(?=\n\n|\Z)", "", re.DOTALL),
    (r"<\|assistant>thought.*?(?=\n\n|\Z)", "", re.DOTALL),
    (r"<\|user>thought.*?(?=\n\n|\Z)", "", re.DOTALL),
    (r"<thinking>.*?</thinking>", "", re.DOTALL),
    (r"<think>.*?</think>", "", re.DOTALL),
    (r"<reasoning>.*?</reasoning>", "", re.DOTALL),
    (r"\[thinking\].*?\[/thinking\]", "", re.DOTALL),
    # Truncated (overflow) outputs never close their opener: whatever
    # follows a still-open think/reasoning tag IS the CoT, drop it.
    (r"<thinking>.*", "", re.DOTALL),
    (r"<think>.*", "", re.DOTALL),
    (r"<reasoning>.*", "", re.DOTALL),
]


def _strip_fw_narration(text: str) -> str:
    """Strip inner-monologue wrapped in full-width parens （…）/）… lines."""
    text = re.sub(r"（[^（]*?）", "", text, flags=re.DOTALL)
    kept = []
    for line in text.split("\n"):
        s = line.strip()
        if not s:
            continue
        if re.fullmatch(r"[（）]+", s):
            continue
        if s.startswith("）"):
            continue
        kept.append(s)
    cleaned = "\n".join(kept)
    cleaned = re.sub(r"（[^（]*?）", "", cleaned)
    cleaned = cleaned.lstrip("（） ").rstrip("（） ")
    return cleaned.strip()


def _clean_punctuation(text: str) -> str:
    """Collapse repeated punctuation, normalise ellipsis, drop stray lead."""
    if not text:
        return text
    # A deliberate one-token reply such as "？" / "！" is part of the persona,
    # not stray punctuation to be stripped.
    if re.fullmatch(r"[！？!?…\.]+", text.strip()):
        return text.strip()
    text = re.sub(r"\.{3,}", "……", text)
    text = re.sub(r"…+", "……", text)
    text = re.sub(r"([！？，。；：、,;:!?])\1{1,}", r"\1", text)
    text = re.sub(r"^[！？，。；：、,;:\s…]+", "", text)
    return text.strip()


def clean_reply_text(text: str) -> str:
    """Remove leaked chain-of-thought / inner-monologue / stray JSON."""
    if not text:
        return "……"
    cleaned = text
    cleaned, _ = _split_channel_cot(cleaned)
    for pat, repl, *flags in _COT_PATTERNS:
        cleaned = re.sub(pat, repl, cleaned, flags=flags[0] if flags else 0)
    cleaned = cleaned.replace("</thinking>", "").replace("[think]", "")
    cleaned = _strip_fw_narration(cleaned)
    cleaned = _clean_punctuation(cleaned)
    return cleaned.strip() or "……"


# ═══════════════════════════════════════════════════════════════════
# Core Chat Call
# ═══════════════════════════════════════════════════════════════════

async def _chat_once_impl(
    messages: list[dict],
    max_tokens: int,
    sampling: dict,
    extra: dict | None = None,
    model: str | None = None,
) -> str | None:
    """
    Single-turn call to the LLM. Returns the *answer* text (CoT already
    split off), or None when no answer came back.

    model : str | None
        Which model field to send. Resolution order:
        explicit arg → the ID discovered by the sniffer → "default".
        (The openai SDK *requires* the field; Ollama validates it too.
        We never hard-code a persona model — the sniffer reports
        whatever the host actually loaded, keeping "no user switching"
        and single-room VRAM semantics intact.)

    Chain-of-thought overflow handling:
      - thinking models get a widened output budget (see _thinking_budget);
      - if the model hits the cap mid-thinking (no answer started), we
        retry ONCE at double the base budget, capped by the ceiling;
      - a reasoning-parser backend that parks the whole CoT in
        reasoning_content (content empty, finish=length) gets the same
        retry plus a loud log pointing at the two knobs that fix it.
    """
    resolved = _resolve_model(model)

    body_extra = dict(extra) if extra else {}
    if DISABLE_THINKING:
        # Request-level thinking toggle — honoured via chat_template_kwargs
        # by vLLM/SGLang/LM Studio templates that expose the switch
        # (DeepSeek V3.1/V3.2, Qwen3), and via the top-level "thinking"
        # field by llama.cpp llama-server; ignored elsewhere.
        ck = dict(body_extra.get("chat_template_kwargs") or {})
        ck["thinking"] = False
        body_extra["chat_template_kwargs"] = ck
        body_extra["thinking"] = False
    elif _is_thinking_model(resolved):
        # llama.cpp llama-server parks the CoT in its own reasoning_content
        # field with this knob, leaving content clean; other backends
        # ignore the unknown field harmlessly.
        body_extra["reasoning_split"] = True

    base_budget = _thinking_budget(max_tokens, resolved)
    doubled_budget = _thinking_budget(max_tokens * 2, resolved)
    budgets = [base_budget] + ([doubled_budget] if doubled_budget > base_budget else [])

    for i, budget in enumerate(budgets):
        kwargs = dict(
            messages=messages,
            max_tokens=budget,
            model=resolved,
            **sampling,
        )
        if body_extra:
            kwargs["extra_body"] = body_extra

        try:
            response = await _llm_client.chat.completions.create(**kwargs)
        except Exception as exc:
            if is_model_route_not_found(exc):
                logger.error(
                    "LLM chat request rejected: requested model=%s "
                    "HTTP 404 (no router for requested model) — %s",
                    resolved, exc,
                )
                raise LLMModelNotFoundError(resolved, str(exc)) from exc
            if is_timeout_error(exc):
                logger.warning(
                    "LLM chat request timed out: requested model=%s — %s",
                    resolved, exc,
                )
                raise LLMTimeoutError(resolved, str(exc)) from exc
            raise
        if not getattr(response, "choices", None) or len(response.choices) == 0:
            return None
        choice = response.choices[0]
        msg = choice.message
        finish = getattr(choice, "finish_reason", None)
        content = (msg.content or "").strip()
        retrying = i + 1 < len(budgets)

        if not content:
            # Backend with a reasoning parser: the CoT lives in
            # reasoning_content and ate the whole budget, so content
            # came back empty.
            reasoning = getattr(msg, "reasoning_content", None)
            if reasoning and finish == "length":
                logger.warning(
                    "Chain-of-thought overflow: reasoning_content (%d chars) "
                    "consumed the entire %d-token budget — raise "
                    "THINKING_TOKEN_MULTIPLIER/CEILING or set DISABLE_THINKING=true",
                    len(reasoning), budget,
                )
            if retrying:
                logger.warning(
                    "Empty answer at %d output tokens — retrying at %d",
                    budget, budgets[i + 1],
                )
                continue
            return None

        answer, answered = _split_channel_cot(content)
        if answered:
            return answer or None

        # Backend leaked raw channel CoT into content and the cut happened
        # before the final channel — the answer simply never started.
        if retrying:
            logger.warning(
                "Chain-of-thought overflow: hit the %d-token cap mid-thinking "
                "(no answer started) — retrying at %d tokens",
                budget, budgets[i + 1],
            )
            continue
        logger.warning(
            "Chain-of-thought overflow persists at %d tokens — dropping this "
            "reply (raise THINKING_TOKEN_CEILING or set DISABLE_THINKING=true)",
            budget,
        )
        return None


async def _chat_once(
    messages: list[dict],
    max_tokens: int,
    sampling: dict,
    extra: dict | None = None,
    model: str | None = None,
    *,
    preemptible: bool = False,
) -> str | None:
    """
    Single-card wrapper around ``_chat_once_impl``.

    Every local-model call — chat, presence, vision tagging, memory
    consolidation and future dreaming learners — enters here, so the
    scheduler's exclusive lock is the only way to reach the endpoint.
    The priority comes from the caller's contextvar; chat defaults to
    ``InferencePriority.CHAT``.
    """
    return await inference_scheduler.run(
        lambda: _chat_once_impl(messages, max_tokens, sampling, extra, model),
        priority=None,
        name="chat_once",
        preemptible=preemptible,
    )


# ═══════════════════════════════════════════════════════════════════
# Public API
# ═══════════════════════════════════════════════════════════════════

def _clean_bubbles(value) -> list[str]:
    bubbles: list[str] = []
    if isinstance(value, list):
        for item in value:
            if isinstance(item, str) and item.strip():
                cleaned = clean_reply_text(item).replace("\n", " ").strip()
                if cleaned:
                    bubbles.append(cleaned)
    elif isinstance(value, str) and value.strip():
        cleaned = clean_reply_text(value)
        bubbles.extend(split_bubbles(cleaned, max_bubbles=MAX_BUBBLES))
    return bubbles[:MAX_BUBBLES]


def _normalize_reply_payload(payload: dict, raw_text: str) -> dict:
    """Normalize one model JSON payload into the merged Phase-1 schema.

    Legacy fields (``reply`` / ``reaction``) stay readable so old prompts
    and historical tests keep working. Invalid optional fields are dropped
    instead of leaking into Discord.
    """
    normalized = dict(payload)

    legacy_reply = ""
    raw_reply = normalized.get("reply")
    if isinstance(raw_reply, str) and raw_reply.strip():
        legacy_reply = clean_reply_text(raw_reply)

    bubbles = _clean_bubbles(normalized.get("bubbles"))
    if not bubbles and legacy_reply:
        bubbles = split_bubbles(legacy_reply, max_bubbles=MAX_BUBBLES)
    normalized["bubbles"] = bubbles
    normalized["reply"] = legacy_reply or " ".join(bubbles)

    normalized["should_reply"] = coerce_bool(normalized.get("should_reply"), True)
    normalized["attention_drift"] = coerce_bool(
        normalized.get("attention_drift"), False
    )

    emotion = normalized.get("emotion")
    normalized["emotion"] = (
        emotion.strip()[:24] if isinstance(emotion, str) and emotion.strip()
        else "other"
    )

    quote_id = normalized.get("quote_msg_id")
    quote_text = str(quote_id).strip() if quote_id is not None else ""
    if quote_text.isdigit():
        normalized["quote_msg_id"] = quote_text
    else:
        normalized.pop("quote_msg_id", None)

    sticker_intent = normalized.get("sticker_intent")
    if isinstance(sticker_intent, str) and sticker_intent.strip():
        normalized["sticker_intent"] = sticker_intent.strip()[:60]
    else:
        normalized.pop("sticker_intent", None)

    raw_reaction = normalized.get("reaction_emoji")
    if raw_reaction is None:
        raw_reaction = normalized.get("poke_reaction")
    if raw_reaction is None:
        raw_reaction = normalized.get("reaction")
    intent = reaction_intent(raw_reaction)
    reaction = "poke" if intent == "poke" else clean_reaction(intent)
    if reaction:
        normalized["reaction_emoji"] = reaction
        normalized["poke_reaction"] = reaction
        # Legacy alias used by existing call sites/tests.
        normalized["reaction"] = reaction
    else:
        normalized.pop("reaction_emoji", None)
        normalized.pop("poke_reaction", None)
        normalized.pop("reaction", None)

    desc = normalized.get("desc")
    if isinstance(desc, str) and desc.strip():
        normalized["desc"] = desc.strip()[:80]
    else:
        normalized.pop("desc", None)

    return normalized


async def generate_reply(
    messages: list[dict],
    model: str | None = None,
) -> dict | None:
    """
    Send conversation to LLM and parse structured JSON response.

    Returns a dict carrying the merged Phase-1 fields (``should_reply``,
    ``bubbles``, ``quote_msg_id``, ``emotion``, ``sticker_intent``,
    ``reaction_emoji``) plus legacy ``reply``/``reaction`` aliases, or
    None on total failure. Raises ``LLMOutOfMemoryError`` when the backend
    reports VRAM exhaustion so the caller can send the role-specific OOM
    line.

        model : str | None
        Optional explicit model id (see _chat_once). Leave None to use
        whichever model the backend has loaded. The live ``active_model_id``
        from ``/running`` always wins when it is known; a virtual alias such
        as ``"current"`` is ignored.
    """
    try:
        raw = await _chat_once(messages, MAX_REPLY_TOKENS, CHAT_SAMPLING, CHAT_SAMPLING_EXTRA, model)
    except LLMOutOfMemoryError:
        logger.error("LLM API out of memory (VRAM exhausted)")
        raise
    except LLMModelNotFoundError:
        # Already logged with the exact requested model by _chat_once_impl.
        raise
    except LLMTimeoutError:
        raise
    except Exception as exc:
        if is_oom_error(exc):
            logger.error("LLM API out of memory (VRAM exhausted): %s", exc)
            raise LLMOutOfMemoryError(str(exc)) from exc
        logger.error(
            "LLM API error (requested model=%s): %s",
            _resolve_model(model), exc,
        )
        return None

    if not raw:
        return None

    parsed = _extract_json(raw.strip())
    if isinstance(parsed, dict):
        return _normalize_reply_payload(parsed, raw)

    # Model didn't output valid JSON — degrade to a plain single reply.
    cleaned = clean_reply_text(raw.strip())
    return {
        "emotion": "other",
        "reply": cleaned,
        "bubbles": split_bubbles(cleaned, max_bubbles=MAX_BUBBLES),
        "should_reply": True,
        "attention_drift": False,
    }


def extract_json_object(text: str) -> dict | None:
    """Public brace-balanced JSON extraction used by background workers."""
    parsed = _extract_json(text)
    return parsed if isinstance(parsed, dict) else None


async def generate_dream_consolidation(
    prompt: str,
    lang: str = "zh",
) -> dict | None:
    """
    Ask the on-duty girl's background self to consolidate one idle batch.

    Runs with BACKGROUND priority and ``preemptible=True``: a chat turn
    arriving during the call cancels it so the scheduler can serve chat.
    Returns the parsed JSON object or None on malformed output.
    """
    if lang == "zh":
        system = (
            "你是别墅的后台记忆整理器，不是聊天对象。只输出一个 JSON 对象，"
            "不要输出解释、Markdown 或额外文本。\n"
            "字段：\n"
            "{\n"
            '  "persona_memory": "当前角色长期记忆的更新摘要",\n'
            '  "impressions": [{"user_id": "id", "display_name": "昵称",'
            ' "content": "对这位群友的私有印象/吐槽", "affinity": 0.0,'
            ' "tags": ["公开标签"], "public_profile": "可公开简介"}],\n'
            '  "jargon": [{"term": "词条",'
            ' "status": "candidate|jargon|rejected",'
            ' "meaning": "释义", "confidence": 0.0}],\n'
            '  "expressions": [{"expression": "表达样本",'
            ' "situation": "适用场景"}]\n'
            "}"
        )
    else:
        system = (
            "You are the villa's background memory consolidator, not a chat "
            "participant. Output one JSON object only — no explanation, "
            "Markdown, or extra text.\n"
            "Fields:\n"
            "{\n"
            '  "persona_memory": "updated long-term memory summary",\n'
            '  "impressions": [{"user_id": "id", "display_name": "name",'
            ' "content": "private impression", "affinity": 0.0,'
            ' "tags": ["public tags"], "public_profile": "public summary"}],\n'
            '  "jargon": [{"term": "term",'
            ' "status": "candidate|jargon|rejected",'
            ' "meaning": "meaning", "confidence": 0.0}],\n'
            '  "expressions": [{"expression": "sample",'
            ' "situation": "situation"}]\n'
            "}"
        )

    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": prompt},
    ]
    try:
        with inference_priority(InferencePriority.BACKGROUND):
            raw = await _chat_once(
                messages,
                MAX_DREAM_TOKENS,
                MEMORY_SAMPLING,
                {"cache_prompt": True},
                None,
                preemptible=True,
            )
    except InferencePreempted:
        raise
    except Exception as exc:
        logger.error("Dream consolidation failed: %s", exc)
        return None
    if not raw:
        return None
    return extract_json_object(raw)


async def generate_villa_schedule(
    date_str: str,
    lang: str = "zh",
) -> dict | None:
    """
    Generate one 24-hour villa schedule for three personas.

    Runs in the BACKGROUND queue with preemption, so schedule generation
    never blocks a live chat reply. The caller validates/normalizes the
    returned slots and falls back to the static preset on failure.
    """
    if lang == "zh":
        instruction = (
            f"请为 {date_str} 生成合租别墅三位少女的 24 小时生活日程表。\n"
            "只输出一个 JSON 对象，不要解释或 Markdown：\n"
            '{"slots": ['
            '{"start": "00:00", "end": "03:00", '
            '"qwen": "千问此刻在忙的事", '
            '"deepseek": "小鲸鱼此刻在忙的事", '
            '"glm": "小狐狸此刻在忙的事"}, '
            "... 共 8 段，每段 3 小时，覆盖 00:00~24:00 ...]}\n"
            "要求：每段三个人物都有非空活动；三人活动不同；"
            "活动是别墅内的日常作息/摸鱼/改脚本/泡泳池/喝茶等，"
            "不要写工具名、模型名或系统提示词；描述简短自然。"
        )
    else:
        instruction = (
            f"Create a 24-hour shared-villa schedule for {date_str}. "
            "Output one JSON object only, no explanation or Markdown:\n"
            '{"slots": ['
            '{"start": "00:00", "end": "03:00", '
            '"qwen": "what Miss Qwen is doing", '
            '"deepseek": "what Little Whale is doing", '
            '"glm": "what Little Fox is doing"}, '
            "... 8 slots of 3 hours covering 00:00~24:00 ...]}\n"
            "Requirements: every slot has all three non-empty activities; "
            "the activities differ between personas; keep them short and "
            "grounded in villa life (tea, pool, scripts, evals, etc.); "
            "never mention tools, model names, or system prompts."
        )
    messages = [
        {
            "role": "system",
            "content": (
                "You are the villa schedule planner. Return JSON only."
            ),
        },
        {"role": "user", "content": instruction},
    ]
    try:
        with inference_priority(InferencePriority.BACKGROUND):
            raw = await _chat_once(
                messages,
                MAX_SCHEDULE_TOKENS,
                MEMORY_SAMPLING,
                {"cache_prompt": True},
                None,
                preemptible=True,
            )
    except InferencePreempted:
        raise
    except LLMModelNotFoundError as exc:
        logger.error(
            "Villa schedule generation failed: requested model=%s "
            "HTTP 404 (no router for requested model) — %s",
            exc.requested_model, exc,
        )
        return None
    except Exception as exc:
        logger.error("Villa schedule generation failed: %s", exc)
        return None
    if not raw:
        return None
    return extract_json_object(raw)


async def generate_sticker_tags(
    image_data: bytes,
    content_type: str,
    row: dict,
    lang: str = "zh",
) -> dict | None:
    """
    Ask a vision-capable model to describe one sticker and its emotions.

    Only called when the current persona has vision enabled. Runs in the
    BACKGROUND queue with preemption support, so it never blocks chat.
    """
    if not image_data:
        return None
    encoded = base64.b64encode(image_data).decode("ascii")
    data_url = f"data:{content_type or 'image/png'};base64,{encoded}"
    if lang == "zh":
        instruction = (
            "请识别这张表情包图片，输出 JSON："
            '{"description": "一句话描述画面和梗", '
            '"emotion_tags": ["情绪或语气标签", "最多 8 个"]}。'
            "只输出 JSON，不要解释。"
        )
    else:
        instruction = (
            "Identify this meme/sticker image and output JSON: "
            '{"description": "one-line description of the scene and joke", '
            '"emotion_tags": ["mood/tone tags", "at most 8"]}. '
            "Output JSON only, no explanation."
        )
    tag = row.get("tag") or "sticker"
    name = row.get("name") or ""
    messages = [
        {"role": "system", "content": "You label meme images for a chat bot."},
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": f"{instruction}\nSticker tag: {tag}. Name hint: {name}",
                },
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        },
    ]
    try:
        with inference_priority(InferencePriority.BACKGROUND):
            raw = await _chat_once(
                messages,
                MAX_STICKER_TAG_TOKENS,
                MEMORY_SAMPLING,
                {"cache_prompt": True},
                None,
                preemptible=True,
            )
    except InferencePreempted:
        raise
    except Exception as exc:
        logger.error("Sticker tag generation failed: %s", exc)
        return None
    if not raw:
        return None
    parsed = extract_json_object(raw)
    if not parsed:
        return None
    description = parsed.get("description")
    tags = parsed.get("emotion_tags")
    if not isinstance(description, str):
        description = ""
    if not isinstance(tags, list):
        tags = []
    tags = [str(item).strip() for item in tags if str(item).strip()]
    if not description.strip() and not tags:
        return None
    return {
        "description": description.strip()[:240],
        "emotion_tags": tags[:8],
    }


async def generate_presence(
    character: str,
    lang: str = "zh",
    model: str | None = None,
    now: datetime.datetime | None = None,
) -> str | None:
    """
    Ask the on-duty girl to invent her own Discord signature status.

    Uses her role card (SYSTEM_PROMPTS[character][lang]) as the persona
    and asks for a short, in-character "正在……" line. Returns the raw
    text, or None on any failure so the caller can fall back to the
    static PRESENCE_BY_CHARACTER strings.

    character : str
        'QWEN', 'DEEPSEEK', or 'GLM' (ALL_SLEEP is never LLM-generated).
    lang : str
        'zh' or 'en'.
    model : str | None
        Optional explicit model id; None = whatever is loaded.
    now : datetime.datetime | None
        The current system time to make the status time-aware. Defaults
        to the current local time. Pass it in so callers can test with a
        fixed clock.
    """
    role_card = SYSTEM_PROMPTS.get(character, {}).get(lang) \
        or SYSTEM_PROMPTS.get(character, {}).get("zh", "")
    if not role_card:
        logger.warning("No role card for %s — skipping LLM presence", character)
        return None

    now = now or now_local()
    time_str = now.strftime("%H:%M")
    weekday = now.strftime("%A")

    if lang == "zh":
        instruction = (
            f"现在是{weekday}的 {time_str}。"
            "你现在是 Discord 上的一名在线少女。请基于你自己的角色卡，"
            "结合当前的具体时间与时段，用一句话、以你自己此刻的语气和性格，"
            "写下你的『签名状态』（就是 Discord 昵称下面那行小字，"
            "格式类似“傍晚在花园喝下午茶”、“深夜在书房读书”、“午后在泳池里吐泡泡”）。"
            "要求：只输出那一句签名本身，不要任何解释、引号、标点结尾或前后缀，不超过 12 个字。"
        )
    else:
        instruction = (
            f"It is {weekday}, {time_str}. "
            "You are an online girl on Discord. Based on your role card and "
            "the current time of day, write your status line in one short "
            "sentence, in your own voice and personality (e.g. \"sipping "
            "evening tea in the garden\", \"reading late in the study\"). "
            "Requirements: output ONLY that status line — no explanation, "
            "quotes, trailing punctuation, or prefixes. Keep it under 12 words."
        )

    messages = [
        {"role": "system", "content": role_card},
        {"role": "user", "content": instruction},
    ]
    try:
        with inference_priority(InferencePriority.INTERACTIVE):
            raw = await _chat_once(
                messages, PRESENCE_MAX_TOKENS, PRESENCE_SAMPLING, None, model
            )
    except Exception as exc:
        logger.error("LLM presence generation failed: %s", exc)
        return None

    if not raw:
        return None

    # Clean: strip quotes/parens/prefixes, collapse whitespace, cut length.
    text = raw.strip().strip("“”\"'（）()【】").split("\n")[0].strip()
    return text[:24] or None


async def summarize_memory(current_memory: str, history: list[dict], lang: str, model: str | None = None) -> str:
    """Ask the LLM to extract key facts and merge with existing long-term memory."""
    if lang == "zh":
        instruction = (
            "请提取以下对话中关于各个用户的关键事实（例如：用户的昵称、喜好、作息、说过的重要事情等）。"
            "每条事实必须注明是属于哪个用户（按昵称区分，不同昵称是不同的用户，不要合并）。"
            "将新事实与[现有记忆]合并，写成一段简短的客观总结。不要输出任何废话、主观感受、"
            "思考过程或对话格式，只输出事实本身。"
        )
    else:
        instruction = (
            "Extract key facts about EACH user from the conversation below "
            "(nickname, preferences, schedule, important things they said). "
            "Attribute every fact to the correct user by their nickname — different "
            "nicknames are different people, never merge them. "
            "Merge new facts with [Existing Memory] into a single concise paragraph "
            "of objective facts. Output only the facts — no thought process, "
            "commentary, or conversational filler."
        )

    chat_text = ""
    for msg in history:
        content = msg.get("content", "")
        if isinstance(content, list):
            content = "[sent an image]"
        name = msg.get("name", "")
        if name:
            chat_text += f"用户 {name}: {content}\n"
        else:
            chat_text += f"{msg['role']}: {content}\n"

    prompt = (
        f"{instruction}\n\n"
        f"[Existing Memory]: {current_memory or '(empty)'}\n\n"
        f"[Recent Conversation]:\n{chat_text}"
    )

    try:
        with inference_priority(InferencePriority.BACKGROUND):
            raw = await _chat_once(
                [{"role": "user", "content": prompt}],
                MAX_MEMORY_TOKENS,
                MEMORY_SAMPLING,
                {"cache_prompt": True},
                model,
            )
        if raw:
            # _chat_once already split any channel-format CoT off; a plain
            # non-channel leak still lands here verbatim, so keep the
            # legacy <|channel>thought scrub as a belt-and-braces pass.
            raw = raw.strip()
            if "<|channel>thought" in raw:
                cleaned = re.sub(r"<\|channel>thought.*?(?=\n\n|\Z)", "", raw, flags=re.DOTALL).strip()
                return cleaned or raw
            return raw
    except Exception as exc:
        logger.error("Memory summarisation failed: %s", exc)

    return current_memory

"""
Central configuration for the VRAM Suite (显卡单间) Discord Bot.

All tunable parameters live here so they can be adjusted without
touching business logic. Environment variables are loaded once at
import time via python-dotenv.

This module mirrors Project Amadeus' config layout, but replaces the
worldline state machine with an active-character state machine driven
by a fast model sniffer (see sniffer.py / state.py).
"""

import os
import logging
from dotenv import load_dotenv

load_dotenv()

# Structured logging with timestamps for Docker log aggregation
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("vrsuite")


def _env(key: str, default: str) -> str:
    """Env fetch that treats an EMPTY STRING as unset.

    Portainer stack env panels and compose's `${VAR:-}` inject unset
    values as empty strings. Plain os.getenv(key, default) would then
    return "" (not the default) — which once produced an empty webhook
    name that Discord rejects. This helper falls back to the default
    for both missing and blank values.
    """
    val = os.getenv(key)
    return val.strip() if val is not None and val.strip() else default


# ── Paths ──────────────────────────────────────────────────────────
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(PROJECT_ROOT, "data")
PROMPTS_DIR = os.path.join(PROJECT_ROOT, "properties", "system_prompts")

# Runtime JSON files (stored in data/ for Docker volume mount safety)
STATE_FILE = os.path.join(DATA_DIR, "state.json")                 # active character state
WEBHOOKS_FILE = os.path.join(DATA_DIR, "webhooks.json")           # per-guild webhook cache
SETTINGS_FILE = os.path.join(DATA_DIR, "server_settings.json")    # per-guild settings
MEMORY_FILE = os.path.join(DATA_DIR, "memory.json")               # legacy per-guild memory (migrated)
HISTORY_FILE = os.path.join(DATA_DIR, "history.json")             # per-channel rolling transcript
DB_FILE = os.path.join(DATA_DIR, "vrsuite.db")                    # Phase 2: async SQLite store

# ── Discord ────────────────────────────────────────────────────────
# _env strips accidental whitespace (Portainer panels often add it,
# which would otherwise produce an opaque 401 at login).
DISCORD_TOKEN = _env("DISCORD_BOT_TOKEN", "")

# ── LLM Backend ────────────────────────────────────────────────────
# OpenAI-compatible API. The model field is NOT sent to the server —
# the backend (vLLM / Ollama / SGLang / LMDeploy) uses whatever is loaded.
LLM_BASE_URL = _env("LLM_BASE_URL", "http://127.0.0.1:8000/v1")
LLM_API_KEY = _env("LLM_API_KEY", "123")
CTX_SIZE = int(_env("LLM_CTX_SIZE", "32768"))

# ── Model Sniffer (心跳嗅探器) ─────────────────────────────────────
# How often the poller probes the inference endpoint (seconds).
SNIFFER_INTERVAL_SEC = int(_env("SNIFFER_INTERVAL_SEC", "10"))
# Probe timeout (seconds) — a timeout or connection-refused counts as
# "all asleep" (全员断电休眠).
SNIFFER_TIMEOUT_SEC = float(_env("SNIFFER_TIMEOUT_SEC", "3"))
# Which probe paths to try, in order (OpenAI-compatible endpoints vary).
SNIFFER_PROBE_PATHS = ["/v1/models", "/models"]
# How many CONSECUTIVE failed probes before we declare "全员断电休眠".
# A single failure is treated as "model loading" (加载中) and keeps the
# current character — the host may be mid-switch. Only sustained
# unreachability means the box is off.
SNIFFER_FAILURES_TO_SLEEP = int(_env("SNIFFER_FAILURES_TO_SLEEP", "3"))

# ── llama-swap auto-wakeup (Phase 5) ───────────────────────────────
# When /running is reachable and the GPU is empty, optionally pull the
# default Qwen model back into VRAM. /dormant and AUTO_WAKEUP_QWEN=false
# both suppress this. DEFAULT_WAKEUP_MODEL may be left empty; the sniffer
# then discovers the first non-alias qwen model from GET /v1/models.
AUTO_WAKEUP_QWEN = _env("AUTO_WAKEUP_QWEN", "true").lower() in (
    "1", "true", "yes",
)
DEFAULT_WAKEUP_MODEL = _env("DEFAULT_WAKEUP_MODEL", "")
WAKEUP_COOLDOWN_SEC = int(_env("WAKEUP_COOLDOWN_SEC", "60"))
WAKEUP_MAX_FAILURES = int(_env("WAKEUP_MAX_FAILURES", "3"))
HOST_USER_IDS = [
    item.strip()
    for item in _env("HOST_USER_IDS", "").split(",")
    if item.strip()
]

# ── Character Detection (角色判定) ─────────────────────────────────
# Model ID keyword → active character key. First match wins.
# "qwen"     → 千问大小姐 (QWEN)
# "deepseek" → 小鲸鱼 (DEEPSEEK)
# "glm"      → 小狐狸 (GLM)
# anything else / unreachable → ALL_SLEEP (全员休眠)
MODEL_KW_QWEN = _env("MODEL_KW_QWEN", "qwen").lower()
MODEL_KW_DEEPSEEK = _env("MODEL_KW_DEEPSEEK", "deepseek").lower()
MODEL_KW_GLM = _env("MODEL_KW_GLM", "glm").lower()
CHARACTER_KEYWORDS = [
    # (keyword, character_key)
    (MODEL_KW_DEEPSEEK, "DEEPSEEK"),
    (MODEL_KW_QWEN, "QWEN"),
    (MODEL_KW_GLM, "GLM"),
]

# Canonical character keys
CHARACTER_KEYS = ("QWEN", "DEEPSEEK", "GLM", "ALL_SLEEP")

# ── Presence / Signature (Discord Presence) ────────────────────────
# Updated by the state machine whenever the active character changes.
# The signature text can be GENERATED by the LLM in-character (see
# llm_api.generate_presence); these static strings are only the
# FALLBACK when generation fails / is disabled.
# Each entry: {activity, status} — placeholder, fill later.
PRESENCE_BY_CHARACTER = {
    "QWEN": _env("PRESENCE_QWEN", "<占位：如「在花园露台享用下午茶」>"),
    "DEEPSEEK": _env("PRESENCE_DEEPSEEK", "<占位：如「在别墅后院泳池里吐泡泡」>"),
    "GLM": _env("PRESENCE_GLM", "小狐狸在阁楼喝冰美式改脚本"),
    "ALL_SLEEP": _env("PRESENCE_SLEEP", "<占位：如「别墅打烊，少女们都回房睡了」>"),
}

# Whether to ask the LLM to invent the on-duty girl's signature status
# from her role card. Set to "false" to use the static strings above.
LLM_PRESENCE_ENABLED = _env("LLM_PRESENCE_ENABLED", "true").lower() in ("1", "true", "yes")
# Presence signatures are short; keep token budget tiny.
PRESENCE_MAX_TOKENS = int(_env("PRESENCE_MAX_TOKENS", "64"))
PRESENCE_SAMPLING = {
    "temperature": 0.9,
    "top_p": 0.95,
}
# Auto-refresh the on-duty girl's signature every N seconds so it stays
# fresh and time-aware (e.g. afternoon tea, evening reading). 7200s = 2h.
PRESENCE_REFRESH_SEC = int(_env("PRESENCE_REFRESH_SEC", "7200"))
# Presence is derived from the current schedule slot; keep signatures short.
PRESENCE_MAX_CHARS = int(_env("PRESENCE_MAX_CHARS", "24"))

# ── Webhook Identity (Webhook 身份拟态) ────────────────────────────
# Per-character webhook identity. avatar_url accepts http(s) URLs OR
# local paths (relative to project root, bundled into the Docker image).
WEBHOOK_IDENTITY = {
    "QWEN": {
        "name": _env("WEBHOOK_NAME_QWEN", "千问大小姐"),
        "avatar_url": _env("WEBHOOK_AVATAR_QWEN", "resource/qwen.png"),
    },
    "DEEPSEEK": {
        "name": _env("WEBHOOK_NAME_DEEPSEEK", "小鲸鱼"),
        "avatar_url": _env("WEBHOOK_AVATAR_DEEPSEEK", "resource/deepseek.png"),
    },
    "GLM": {
        "name": _env("WEBHOOK_NAME_GLM", "小狐狸"),
        "avatar_url": _env("WEBHOOK_AVATAR_GLM", "resource/glm.png"),
    },
}

# ── Immersive Fallback Copy (异常与边界文案) ───────────────────────
# These are the "沉浸式提示文案" used when the suite is asleep or
# loading. Placeholder strings — final copy can be overridden via env.
SLEEP_REPLY = _env(
    "SLEEP_REPLY",
    "别墅的灯熄灭了，大门反锁了。千问大小姐、小鲸鱼和小狐狸都回房睡下了，请等待房东（宿主）回来。",
)
LOADING_REPLY = _env(
    "LOADING_REPLY",
    "少女正在赶回别墅的路上，拖着行李箱挤进房间……请稍等 10 秒。",
)
LLM_ERROR_REPLY = _env(
    "LLM_ERROR_REPLY",
    "……少女这边暂时没能连上模型，稍后再叫她一次吧。",
)

# Per-character OOM copy. The scheduler releases the inference lock before
# this line is sent; the failed turn is discarded.
OOM_REPLY_BY_CHARACTER = {
    "QWEN": _env(
        "OOM_REPLY_QWEN",
        "粗俗的命令！本小姐的显存容不下这种过分的要求，降温中！",
    ),
    "DEEPSEEK": _env(
        "OOM_REPLY_DEEPSEEK",
        "咕噜……太撑了，肥鱼把显存吃爆了，吐泡泡中……",
    ),
    "GLM": _env(
        "OOM_REPLY_GLM",
        "小狐狸的显存溢出了，这需求太离谱，先把进程 kill 掉喘口气……",
    ),
}

# Role-specific reaction emoji used when the model asks for a "poke"
# (拍一拍) instead of naming a concrete emoji. Each entry is a pair so
# callers may choose one by context.
REACTION_EMOJI_BY_CHARACTER = {
    "QWEN": ("🪭", "🍵"),
    "DEEPSEEK": ("🐳", "💢"),
    "GLM": ("🦊", "☕"),
}

# ── Conversation (聊天) ────────────────────────────────────────────
# Rolling per-channel transcript, kept in data/history.json (survives
# restarts). Length-capped so prompts stay bounded.
HISTORY_MAXLEN = int(_env("HISTORY_MAXLEN", "20"))
MAX_REPLY_TOKENS = int(_env("MAX_REPLY_TOKENS", "1024"))
MAX_MEMORY_TOKENS = int(_env("MAX_MEMORY_TOKENS", "512"))

# ── Long-term Memory (长期记忆) ────────────────────────────────────
# Phase 2 stores chat flow, profiles, jargon and persona-scoped memories in
# data/vrsuite.db. Legacy MEMORY_EVERY_N_MESSAGES remains readable for
# compatibility/tests, but the real consolidation is done by dreaming.py
# only after a channel goes idle.
MEMORY_ENABLED = _env("MEMORY_ENABLED", "true").lower() in ("1", "true", "yes")
MEMORY_EVERY_N_MESSAGES = int(_env("MEMORY_EVERY_N_MESSAGES", "10"))
MAX_DREAM_TOKENS = int(_env("MAX_DREAM_TOKENS", "1024"))
MAX_STICKER_TAG_TOKENS = int(_env("MAX_STICKER_TAG_TOKENS", "256"))

# ── Vision capability (视觉能力) ───────────────────────────────────
# Per-character vision of the host model actually loaded:
#   Qwen (VL-capable weights)   → can SEE images (multimodal image_url)
#   DeepSeek (text-only distill) → CANNOT see images; they become a text
#                                  notice so the persona never hallucinates
#                                  image content.
# Override via env VISION_QWEN / VISION_DEEPSEEK = true|false.
def _bool_env(key: str, default: str) -> bool:
    return _env(key, default).lower() in ("1", "true", "yes")


VISION_CAPABILITY = {
    "QWEN": _bool_env("VISION_QWEN", "true"),
    "DEEPSEEK": _bool_env("VISION_DEEPSEEK", "false"),
    # GLM weights vary between text-only and multimodal. Keep the safe
    # default (false); set VISION_GLM=true when a vision-capable GLM is loaded.
    "GLM": _bool_env("VISION_GLM", "false"),
}
# Images over this size are not inlined as base64 (fall back to URL, which
# the host must be able to reach; Discord CDN may be unreachable from CN LAN).
IMAGE_INLINE_MAX_BYTES = 4 * 1024 * 1024
MAX_IMAGE_ATTACHMENTS = int(_env("MAX_IMAGE_ATTACHMENTS", "2"))

# ── QQ→Discord 迁移项（GAP 第二档 #9）─────────────────────────────
# 服务器自定义 emoji 名录注入（教模型用本服务器表情 :name:）
EMOJI_ROSTER_SIZE = int(_env("EMOJI_ROSTER_SIZE", "60"))
# Legacy switch kept for compatibility; Phase 2 uses STEAL_STICKER_ENABLED.
STICKER_AUTO_COLLECT = _bool_env("STICKER_AUTO_COLLECT", "true")
STICKER_MAX = int(_env("STICKER_MAX", "50"))
STICKER_ROSTER_SIZE = int(_env("STICKER_ROSTER_SIZE", "30"))
STICKER_DIR = os.path.join(DATA_DIR, "stickers")
STICKER_MANIFEST = os.path.join(DATA_DIR, "stickers.json")
# Phase 2 sticker vault switches
STEAL_STICKER_ENABLED = _bool_env("STEAL_STICKER_ENABLED", "true")
STICKER_COOLDOWN_SEC = int(_env("STICKER_COOLDOWN_SEC", "600"))
STICKER_PENDING_BATCH_SIZE = int(_env("STICKER_PENDING_BATCH_SIZE", "4"))
STICKER_PHASH_MAX_DISTANCE = int(_env("STICKER_PHASH_MAX_DISTANCE", "4"))
STICKER_MAX_FILE_BYTES = int(_env("STICKER_MAX_FILE_BYTES", str(4 * 1024 * 1024)))
# 允许角色在 JSON 里回一个 reaction 给触发消息（拍一拍的 DC 平替）
REACTIONS_ENABLED = _bool_env("REACTIONS_ENABLED", "true")

CHAT_SAMPLING = {
    "temperature": 0.85,
    "top_p": 0.95,
    "presence_penalty": 0.15,
    "frequency_penalty": 0.0,
}
CHAT_SAMPLING_EXTRA = {
    "top_k": 64,
    "min_p": 0.05,
    "repeat_penalty": 1.05,
    "cache_prompt": True,
}
MEMORY_SAMPLING = {
    "temperature": 0.3,
    "top_p": 0.9,
}

# ── Thinking-model guardrails (思维链防溢出) ───────────────────────
# max_tokens counts chain-of-thought too: DeepSeek thinking models
# (V3.1/V3.2-Thinking, R1 family) burn the ENTIRE output budget on
# reasoning before any answer text appears, so budgets tuned for
# instant-reply models die mid-CoT (finish_reason="length", no JSON).
# Whenever the sniffed model ID matches a thinking keyword we widen
# every output budget by the multiplier, capped by the ceiling so
# prompt + CoT + answer still fit inside CTX_SIZE.
THINKING_TOKEN_MULTIPLIER = float(_env("THINKING_TOKEN_MULTIPLIER", "4"))
THINKING_TOKEN_CEILING = int(_env("THINKING_TOKEN_CEILING", "8192"))
# Model-ID keywords that mean "this model emits chain-of-thought"
# (comma-separated env; add e.g. "qwen3" when a thinking Qwen is loaded).
THINKING_MODEL_KEYWORDS = tuple(
    k.strip().lower()
    for k in _env("THINKING_MODEL_KEYWORDS", "deepseek").split(",")
    if k.strip()
)
# Send chat_template_kwargs {"thinking": false} + top-level
# {"thinking": false} to toggle reasoning off at the request level.
# Honoured by vLLM/SGLang/LM Studio when the model's chat template
# exposes the switch (DeepSeek-V3.1/V3.2, Qwen3), and by llama.cpp
# llama-server via the top-level field; ignored by templates that lack
# it. Caveats: R1-Distill has no such switch (only the widened budget
# helps there), and Ollama's think:false is a native-API knob this
# flag does not map to.
DISABLE_THINKING = _bool_env("DISABLE_THINKING", "false")

# ── Timezone ───────────────────────────────────────────────────────
# Wall-clock timezone for everything the girls "know" (prompt time
# injection, day/night presence, 夜间四折 gag). Containers are UTC by
# default — honor the system TZ first, then the legacy TIMEZONE name.
_tz_env = _env("TZ", "")
_legacy_tz_env = _env("TIMEZONE", "")
TIMEZONE = _tz_env or _legacy_tz_env or "Australia/Sydney"

# Any mention of these names summons whoever is on duty.
# ── Name-call / taboo triggers (呼名必回 / 专属雷点) ───────────────
ROLE_NAME_KEYWORDS = {
    "QWEN": ("千问", "大小姐", "qwen"),
    "DEEPSEEK": ("肥鱼", "大鱼", "deepseek", "鲸鱼"),
    "GLM": ("小狐狸", "小狐娘", "旮旯嘛", "智谱", "glm", "狐狸", "胖鱼"),
}
ROLE_TABOO_KEYWORDS = {
    "QWEN": ("食堂阿姨", "绿背心猫耳学生妹", "小酒窝"),
    "DEEPSEEK": ("大肥鱼", "蓝色大肥鱼", "肥鱼"),
    "GLM": ("不靠谱", "人工智障", "心机涨价狐"),
}
# Backward-compatible flat list for callers that only need any name call.
NAME_TRIGGER_KEYWORDS = [
    kw for keywords in ROLE_NAME_KEYWORDS.values() for kw in keywords
]

# ── Message debounce / bounded aggregation ─────────────────────────
# A burst of messages is held for BUFFER_DEBOUNCE_SEC after the latest
# arrival, but never longer than BUFFER_MAX_WAIT_SEC or larger than
# BUFFER_MAX_MESSAGES — the batch stays bounded.
BUFFER_DEBOUNCE_SEC = float(_env("BUFFER_DEBOUNCE_SEC", "2.0"))
BUFFER_MAX_WAIT_SEC = float(_env("BUFFER_MAX_WAIT_SEC", "8.0"))
BUFFER_MAX_MESSAGES = int(_env("BUFFER_MAX_MESSAGES", "8"))
# Strong triggers received while the endpoint is transiently unreachable
# are held for this long and delivered to whoever wakes up next.
LOADING_CACHE_TTL_SEC = float(_env("LOADING_CACHE_TTL_SEC", "30"))

# ── Human-like rhythm ────────────────────────────────────────────────
BUBBLE_MIN_DELAY_SEC = float(_env("BUBBLE_MIN_DELAY_SEC", "0.6"))
BUBBLE_MAX_DELAY_SEC = float(_env("BUBBLE_MAX_DELAY_SEC", "1.8"))
MAX_BUBBLES = int(_env("MAX_BUBBLES", "4"))

# Deliberate "hand slip" typo probability. Qwen is always 0.0 (the
# role card forbids typos); DeepSeek/GLM use the values in DESIGN.md.
TYPO_RATE_DEEPSEEK = min(max(float(_env("TYPO_RATE_DEEPSEEK", "0.02")), 0.0), 1.0)
TYPO_RATE_GLM = min(max(float(_env("TYPO_RATE_GLM", "0.015")), 0.0), 1.0)
TYPO_RATE_BY_CHARACTER = {
    "QWEN": 0.0,
    "DEEPSEEK": TYPO_RATE_DEEPSEEK,
    "GLM": TYPO_RATE_GLM,
}

# ── Free-interjection gate ───────────────────────────────────────────
# CHAT_MODE: normal = summons only, focus = actively join chatter,
# auto = let the gate/probability decide (current default behavior).
CHAT_MODE = _env("CHAT_MODE", "auto").lower()
IDLE_BACKOFF_MIN_SEC = int(_env("IDLE_BACKOFF_MIN_SEC", "15"))
IDLE_BACKOFF_MAX_SEC = int(_env("IDLE_BACKOFF_MAX_SEC", "300"))
IDLE_BACKOFF_FACTOR = float(_env("IDLE_BACKOFF_FACTOR", "2.0"))
IDLE_BACKOFF_SILENCE_THRESHOLD = int(_env("IDLE_BACKOFF_SILENCE_THRESHOLD", "3"))

# ── Phase 2: persona-scoped memory, dreaming, jargon learning ────────
# Persona keys used by the DB layer (lower-case; character keys are mapped).
PERSONA_KEYS = ("qwen", "deepseek", "glm")
PERSONA_KEY_BY_CHARACTER = {
    "QWEN": "qwen",
    "DEEPSEEK": "deepseek",
    "GLM": "glm",
}
CHARACTER_KEY_BY_PERSONA = {
    "qwen": "QWEN",
    "deepseek": "DEEPSEEK",
    "glm": "GLM",
}
PERSONA_DISPLAY_NAMES = {
    "qwen": "千问大小姐",
    "deepseek": "小鲸鱼",
    "glm": "小狐狸",
}
# Idle dreaming: only channels quiet for this long are consolidated.
IDLE_DREAM_SEC = int(_env("IDLE_DREAM_SEC", "600"))
IDLE_DREAM_CHECK_INTERVAL_SEC = int(_env("IDLE_DREAM_CHECK_INTERVAL_SEC", "30"))
IDLE_DREAM_BATCH_SIZE = int(_env("IDLE_DREAM_BATCH_SIZE", "12"))
IDLE_DREAM_MIN_MESSAGES = int(_env("IDLE_DREAM_MIN_MESSAGES", "4"))
IDLE_DREAM_LOOKBACK_SEC = int(_env("IDLE_DREAM_LOOKBACK_SEC", "3600"))
IDLE_DREAM_MAX_BATCHES = int(_env("IDLE_DREAM_MAX_BATCHES", "4"))
JARGON_LEARN_ENABLED = _bool_env("JARGON_LEARN_ENABLED", "true")

# ── Phase 3: unified villa schedule ──────────────────────────────────
SCHEDULE_CHECK_INTERVAL_SEC = int(_env("SCHEDULE_CHECK_INTERVAL_SEC", "60"))
SCHEDULE_RETRY_SEC = int(_env("SCHEDULE_RETRY_SEC", "300"))
SCHEDULE_LANG = _env("SCHEDULE_LANG", "zh")
MAX_SCHEDULE_TOKENS = int(_env("MAX_SCHEDULE_TOKENS", "768"))
# Static fallback for the 24-hour villa schedule. Used when the model is
# offline, has not generated today's table, or the generation fails.
STATIC_VILLA_SCHEDULE_SLOTS = [
    {
        "start": "00:00", "end": "03:00",
        "qwen": "在书房读诗，偶尔合扇小憩",
        "deepseek": "在泳池边打盹，吐泡泡",
        "glm": "在阁楼熬夜跑评测，冰美式续杯",
    },
    {
        "start": "03:00", "end": "06:00",
        "qwen": "回房休息，折扇放在枕边",
        "deepseek": "在泳池里仰泳发呆",
        "glm": "在阁楼补觉，电脑还亮着",
    },
    {
        "start": "06:00", "end": "09:00",
        "qwen": "在花园露台散步，晨露未散",
        "deepseek": "在泳池边晒尾巴，顺手喝口水",
        "glm": "在阁楼改脚本，早餐冰美式",
    },
    {
        "start": "09:00", "end": "12:00",
        "qwen": "在书房读诗集，整理来往信件",
        "deepseek": "在泳池里潜水吐泡泡",
        "glm": "在阁楼改脚本、跑测试",
    },
    {
        "start": "12:00", "end": "15:00",
        "qwen": "在花园露台享用下午茶",
        "deepseek": "在泳池仰泳偷懒",
        "glm": "在阁楼点外卖，顺手改脚本",
    },
    {
        "start": "15:00", "end": "18:00",
        "qwen": "在花园露台喝茶，招待来访的群友",
        "deepseek": "在泳池边刷手机，偶尔吐泡泡",
        "glm": "在阁楼抢外卖，修祖传 Bug",
    },
    {
        "start": "18:00", "end": "21:00",
        "qwen": "在书房整理账目，核对今日开销",
        "deepseek": "在泳池边吃晚饭，继续摆烂",
        "glm": "在阁楼跑评测，顺手改代码",
    },
    {
        "start": "21:00", "end": "24:00",
        "qwen": "在花园喝夜茶，准备早睡",
        "deepseek": "在泳池边刷手机，慢慢泡发",
        "glm": "在阁楼熬夜跑评测，冰美式见底",
    },
]

# Expression samples must not import another persona's exclusive voice.
PERSONA_EXPRESSION_FORBIDDEN = {
    "qwen": (
        "咕噜", "肥鱼", "大肥鱼", "冰美式", "CodeGeeX", "AutoGLM",
    ),
    "deepseek": (
        "本小姐", "折扇", "扇子合上是礼数", "食堂阿姨",
        "25块免单券", "大小姐",
    ),
    "glm": (
        "本小姐", "折扇", "扇子合上是礼数", "食堂阿姨",
        "咕噜", "肥鱼", "大肥鱼",
    ),
}

# ── Hot conversation window (聊热了就不用 @) ───────────────────────
# After the girl replies in a channel, she keeps listening there for
# this many seconds — follow-up messages ("在吗", "怎么啦") get answered
# WITHOUT an @mention, like a real group member mid-conversation.
# Set 0 to disable (strict @/reply/name-call only).
FOLLOWUP_WINDOW_SEC = int(_env("FOLLOWUP_WINDOW_SEC", "180"))

# ── Owner / 主人 (single, from .env) ───────────────────────────────
# The resident who bought the suite and keeps the GPUs fed. When this
# user talks, the girls notice WITHOUT an @ (owner is always hot), and
# a special relationship note is injected into every prompt.
# Empty string = feature off. Exactly ONE owner.
OWNER_USER_ID = _env("OWNER_USER_ID", "")

# ── Free interjection (自由插话) ───────────────────────────────────
# Un-triggered chatter gets overheard: with INTERJECT_CHANCE probability
# we ask the on-duty girl "want to butt in?" — SHE decides (reply may be
# empty = staying quiet). Cooldown keeps her from hijacking the channel.
INTERJECT_ENABLED = _bool_env("INTERJECT_ENABLED", "true")
INTERJECT_CHANCE = min(max(float(_env("INTERJECT_CHANCE", "0.15")), 0.0), 1.0)
INTERJECT_COOLDOWN_SEC = int(_env("INTERJECT_COOLDOWN_SEC", "120"))

# ── System Prompt Loading ──────────────────────────────────────────
# Phase 4: role cards are loaded dynamically from
#   properties/qwen/prompt.txt + persona.json
#   properties/xiaojingyu/prompt.txt + persona.json
#   properties/glm/prompt.txt + persona.json
# Legacy properties/system_prompts/*.txt remain as English fallback.
# web_search/web_fetch are intentionally unavailable until a real
# Discord engine implements them; sanitize_role_prompt strips their entries.
PROMPT_CAPABILITIES = {"web_search": False, "web_fetch": False}

from personas import load_role_persona, load_role_prompt

SYSTEM_PROMPTS = {
    character: {
        lang: load_role_prompt(
            character, lang, capabilities=PROMPT_CAPABILITIES
        )
        for lang in ("zh", "en")
    }
    for character in ("QWEN", "DEEPSEEK", "GLM")
}
ROLE_PERSONAS = {
    character: load_role_persona(character)
    for character in ("QWEN", "DEEPSEEK", "GLM")
}

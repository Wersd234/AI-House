"""
Role-card loading and Prompt sanitisation (Phase 4).

Role cards live as editable files:

  properties/qwen/prompt.txt        + persona.json
  properties/xiaojingyu/prompt.txt  + persona.json
  properties/glm/prompt.txt         + persona.json

The raw cards come from QQ Agent and still mention QQ tool names
(send_message, replyToMessageId, send_poke, *_sticker, memory_*,
web_search/web_fetch, get_message_images). Before the prompt reaches a
local model we rewrite those names to the Discord engine protocol and
drop capabilities that are not wired up. The model must never see or
hallucinate a nonexistent function name.

This module deliberately imports no Discord/MaiBot code and is pure
text/file logic.
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Mapping, Optional

logger = logging.getLogger("vrsuite.personas")

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROPERTIES_DIR = os.path.join(PROJECT_ROOT, "properties")
LEGACY_PROMPTS_DIR = os.path.join(PROPERTIES_DIR, "system_prompts")

ROLE_DIR_BY_CHARACTER = {
    "QWEN": "qwen",
    "DEEPSEEK": "xiaojingyu",
    "GLM": "glm",
}
LEGACY_PROMPT_FILES = {
    "QWEN": {"zh": "qwen_zh.txt", "en": "qwen_en.txt"},
    "DEEPSEEK": {"zh": "deepseek_zh.txt", "en": "deepseek_en.txt"},
    "GLM": {"zh": "glm_zh.txt", "en": "glm_en.txt"},
}

FORBIDDEN_TOOL_TOKENS = (
    "send_message",
    "replyToMessageId",
    "send_poke",
    "get_message_images",
    "list_stickers",
    "get_sticker_image",
    "sticker_note",
    "send_sticker",
    "collect_sticker",
    "memory_append",
    "memory_query",
    "memory_remove",
    "web_search",
    "web_fetch",
    "targetUserId",
    "atUserId",
    "localNote",
)


def _read_file(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()
    except FileNotFoundError:
        return ""
    except OSError as exc:
        logger.warning("Role card read failed (%s): %s", path, exc)
        return ""


def _role_prompt_candidates(character: str, lang: str = "zh") -> list[str]:
    """Return candidate role-card paths in load order."""
    role_dir = os.path.join(
        PROPERTIES_DIR, ROLE_DIR_BY_CHARACTER.get(character, "")
    )
    if lang == "zh":
        primary = os.path.join(role_dir, "prompt.txt")
    else:
        primary = os.path.join(role_dir, "prompt_en.txt")
    candidates = [primary]

    legacy_file = LEGACY_PROMPT_FILES.get(character, {}).get(lang)
    if legacy_file:
        candidates.append(
            os.path.join(LEGACY_PROMPTS_DIR, legacy_file)
        )

    # Last-resort: the Chinese prompt.txt for an English request.
    if lang != "zh":
        candidates.append(os.path.join(role_dir, "prompt.txt"))
    return candidates


def resolve_role_prompt_path(character: str, lang: str = "zh") -> str:
    """Return the prompt file actually used for this character/language."""
    candidates = _role_prompt_candidates(character, lang)
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return candidates[0]


def load_raw_role_prompt(character: str, lang: str = "zh") -> str:
    """Read prompt.txt (zh) or prompt_en.txt/legacy English card."""
    for candidate in _role_prompt_candidates(character, lang):
        text = _read_file(candidate)
        if text:
            return text
    logger.warning("No role prompt found for %s/%s", character, lang)
    return ""


def role_prompt_source(
    character: str, lang: str = "zh",
) -> tuple[str, int]:
    """Return (absolute prompt path, raw character count) for one role card."""
    path = resolve_role_prompt_path(character, lang)
    return path, len(_read_file(path))


def log_role_prompt_source(
    character: str, lang: str = "zh",
) -> tuple[str, int]:
    """Log the actual role-card file path and raw character count."""
    path, chars = role_prompt_source(character, lang)
    try:
        rel = os.path.relpath(path, PROJECT_ROOT)
    except ValueError:
        rel = path
    rel = rel.replace(os.sep, "/")
    logger.info(
        "Loaded persona from %s (%d chars) [%s/%s]",
        rel, chars, character, lang,
    )
    return rel, chars


def load_role_persona(character: str) -> dict:
    """Load persona.json for a character, returning {} when absent/invalid."""
    role_dir = os.path.join(
        PROPERTIES_DIR, ROLE_DIR_BY_CHARACTER.get(character, "")
    )
    path = os.path.join(role_dir, "persona.json")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("persona.json load failed (%s): %s", path, exc)
        return {}


def _protocol_section(lang: str) -> str:
    if lang == "zh":
        return (
            "\n\n[Discord 引擎协议（最高优先级）]\n"
            "你只能输出一个 JSON 对象；不要输出任何函数名、工具调用、"
            "括号动作或内心戏。发送、引用、拍一拍、表情包、记忆、黑话"
            "和搜索都由引擎代劳。\n"
            "{\n"
            '  "should_reply": true,\n'
            '  "attention_drift": false,\n'
            '  "quote_msg_id": "可选：要引用的消息 id",\n'
            '  "emotion": "happy|angry|sad|surprised|other",\n'
            '  "bubbles": ["第一条气泡", "第二条气泡"],\n'
            '  "sticker_intent": "可选：表情包意图或 [sticker:tag]",\n'
            '  "reaction_emoji": "可选：给对方贴一个表情",\n'
            '  "poke_reaction": "可选别名：与 reaction_emoji 同义",\n'
            '  "reply": "兼容字段：bubbles 为空时的正文；正常留空",\n'
            '  "desc": "可选：图片备忘"\n'
            "}\n"
            "- bubbles 最多 4 条，每条 1~10 字；先接话，再玩梗；"
            "答非所问/绕开问题只甩梗算失败。\n"
            "- 只输出 JSON，不要 Markdown 代码块、不要解释。\n"
            "- 当前视觉开关由 VISION 配置决定；看不到图片时不要编造内容。"
        )
    return (
        "\n\n[Discord engine protocol (highest priority)]\n"
        "Output one JSON object only; never emit function names, tool calls, "
        "parenthesised stage directions, or inner monologue. The engine "
        "handles sending, quoting, reactions, stickers, memory and search.\n"
        "{\n"
        '  "should_reply": true,\n'
        '  "attention_drift": false,\n'
        '  "quote_msg_id": "optional message id to quote",\n'
        '  "emotion": "happy|angry|sad|surprised|other",\n'
        '  "bubbles": ["first bubble", "second bubble"],\n'
        '  "sticker_intent": "optional meme intent or [sticker:tag]",\n'
        '  "reaction_emoji": "optional reaction emoji",\n'
        '  "poke_reaction": "optional alias of reaction_emoji",\n'
        '  "reply": "legacy fallback when bubbles is empty; normally empty",\n'
        '  "desc": "optional image memo"\n'
        "}\n"
        "- bubbles has at most 4 entries, each 1-10 words; answer first, "
        "riff second; dodging a real question with only a meme is failure.\n"
        "- Output JSON only; no Markdown fences, no explanation.\n"
        "- Vision is decided by VISION config; never invent unseen images."
    )


def sanitize_role_prompt(
    raw_prompt: str,
    *,
    lang: str = "zh",
    capabilities: Optional[Mapping[str, bool]] = None,
) -> str:
    """
    Rewrite QQ Agent tool names to the Discord engine protocol.

    Disabled capabilities (web_search/web_fetch) are removed line-by-line;
    remaining tool tokens are rewritten to engine-managed terms. Any
    residual forbidden token causes its line to be dropped. The canonical
    JSON protocol is appended only when the card does not already contain
    a structured-output section.
    """
    capabilities = capabilities or {}
    text = raw_prompt or ""

    disabled: list[str] = []
    if not capabilities.get("web_search"):
        disabled.append("web_search")
    if not capabilities.get("web_fetch"):
        disabled.append("web_fetch")
    if disabled:
        text = "\n".join(
            line for line in text.splitlines()
            if not any(token in line for token in disabled)
        )

    phrase_replacements = [
        (
            "使用 list_stickers / get_sticker_image / sticker_note / "
            "send_sticker / collect_sticker",
            "表情包由引擎管理：库存摘要会自动注入上下文，用 sticker_intent "
            "或 [sticker:tag] 指定要发的图；偷图与补标由后台自动完成",
        ),
        ("想发表情时用 send_sticker", "想发表情时用 sticker_intent"),
        (
            "用 send_message 作为单独气泡发出",
            "用 bubbles 作为单独气泡发出",
        ),
        (
            "用 send_message 传数组分成几条发",
            "把多条气泡放进 bubbles 数组，由引擎逐条发送",
        ),
        (
            "用 send_message 传数组分条发",
            "把多条气泡放进 bubbles 数组，由引擎逐条发送",
        ),
        ("用 send_message 传数组", "把多条气泡放进 bubbles 数组"),
        ("send_message 传数组", "bubbles 数组"),
        (
            "（群聊传 targetUserId，私聊可省）",
            "（由引擎自动处理目标）",
        ),
        (
            "需要点名/引用时传 atUserId / replyToMessageId",
            "需要点名/引用时由引擎按 quote_msg_id 处理",
        ),
        ("用 memory_append 记住", "引擎会自动记住"),
        ("用 memory_append 记下", "引擎会自动记下"),
        ("用 memory_query 回忆", "需要回忆时引擎会自动注入记忆"),
        ("用 memory_query 查看", "需要回忆时引擎会自动注入记忆"),
        ("用 memory_remove 删除", "引擎会自动清理过时记忆"),
        ("用 memory_remove 清理", "引擎会自动清理过时记忆"),
        ("用 memory_query", "需要回忆时引擎会自动注入记忆"),
        ("用 memory_remove", "引擎会自动清理过时记忆"),
        ("用 memory_append", "引擎自动记忆"),
        ("memory_query", "引擎记忆检索"),
        ("memory_remove", "引擎记忆清理"),
        ("memory_append", "引擎自动记忆"),
        (
            "get_message_images",
            "引擎视觉模块（按 VISION 开关路由）",
        ),
        ("replyToMessageId", "quote_msg_id"),
        ("send_poke", "reaction_emoji（poke_reaction 同义）"),
        ("collect_sticker", "引擎自动偷图"),
        ("send_sticker", "sticker_intent"),
        ("get_sticker_image", "引擎视觉识别"),
        ("sticker_note", "引擎表情备注"),
        ("list_stickers", "引擎表情包名录"),
        ("localNote", "备注"),
        ("atUserId", "引擎点名"),
        ("targetUserId", "引擎目标"),
        ("send_message", "bubbles 数组"),
    ]
    for old, new in phrase_replacements:
        text = text.replace(old, new)

    # Belt-and-braces: never let a residual QQ tool token reach the model.
    for token in FORBIDDEN_TOOL_TOKENS:
        if token in text:
            text = "\n".join(
                line for line in text.splitlines() if token not in line
            )

    # Legacy cards already have a structured-output section; new QQ cards do not.
    if '"bubbles"' not in text and '"should_reply"' not in text:
        text += _protocol_section(lang)
    return text.strip()


def load_role_prompt(
    character: str,
    lang: str = "zh",
    *,
    capabilities: Optional[Mapping[str, bool]] = None,
) -> str:
    """Load + sanitize a role card for the current engine."""
    raw = load_raw_role_prompt(character, lang)
    return sanitize_role_prompt(raw, lang=lang, capabilities=capabilities)

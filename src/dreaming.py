"""
Idle dreaming worker (闲时做梦).

The worker only runs when:
  * the local model is an active persona (not ALL_SLEEP / LOADING);
  * no channel has had recent chat activity for IDLE_DREAM_SEC;
  * a channel has messages where the current persona participated.

It consolidates small batches with BACKGROUND priority and a preemptible
scheduler call. A new chat message cancels the in-flight background call,
so the chat turn gets the GPU first. Nothing here calls the model while a
channel is active.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from config import (
    CHARACTER_KEY_BY_PERSONA, IDLE_DREAM_BATCH_SIZE,
    IDLE_DREAM_LOOKBACK_SEC,
    IDLE_DREAM_MAX_BATCHES, IDLE_DREAM_MIN_MESSAGES, IDLE_DREAM_SEC,
    JARGON_LEARN_ENABLED, PERSONA_DISPLAY_NAMES, VISION_CAPABILITY,
)
from db import Database, database, persona_key
from llm_api import (
    generate_dream_consolidation, generate_sticker_tags,
)
from sticker_vault import StickerVault, sticker_vault as default_vault
from utils import get_server_language
from vram_scheduler import InferencePreempted

logger = logging.getLogger("vrsuite.dreaming")


@dataclass
class DreamResult:
    processed_channels: list[str] = field(default_factory=list)
    processed_messages: int = 0
    batches: int = 0
    tagged_stickers: int = 0
    preempted: bool = False
    skipped_reason: str = ""


class DreamingEngine:
    def __init__(
        self,
        db: Optional[Database] = None,
        *,
        sticker_vault: Optional[StickerVault] = None,
        runtime_state_fn: Optional[Callable[[], Any]] = None,
        chat_active_fn: Optional[Callable[[float], Any]] = None,
        lang_fn: Optional[Callable[[str], str]] = None,
        llm_call: Optional[Callable[[str, str], Awaitable[dict | None]]] = None,
        sticker_llm_call: Optional[
            Callable[[bytes, str, dict, str], Awaitable[dict | None]]
        ] = None,
        idle_sec: int = IDLE_DREAM_SEC,
        batch_size: int = IDLE_DREAM_BATCH_SIZE,
        min_messages: int = IDLE_DREAM_MIN_MESSAGES,
        lookback_sec: int = IDLE_DREAM_LOOKBACK_SEC,
        max_batches: int = IDLE_DREAM_MAX_BATCHES,
        channel_limit: int = 20,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.db = db or database
        self.sticker_vault = sticker_vault or default_vault
        self.runtime_state_fn = runtime_state_fn
        self.chat_active_fn = chat_active_fn
        self.lang_fn = lang_fn or get_server_language
        self.llm_call = llm_call or generate_dream_consolidation
        self.sticker_llm_call = sticker_llm_call or generate_sticker_tags
        self.idle_sec = max(int(idle_sec), 1)
        self.batch_size = max(int(batch_size), 1)
        self.min_messages = max(int(min_messages), 1)
        self.lookback_sec = max(int(lookback_sec), self.idle_sec)
        self.max_batches = max(int(max_batches), 1)
        self.channel_limit = max(int(channel_limit), 1)
        self.now_fn = now_fn
        self._tick_lock = asyncio.Lock()

    async def _runtime_state(self) -> Optional[str]:
        if self.runtime_state_fn is None:
            return None
        state = self.runtime_state_fn()
        if inspect.isawaitable(state):
            state = await state
        return str(state) if state is not None else None

    async def _chat_active(self, now: float) -> bool:
        if self.chat_active_fn is not None:
            result = self.chat_active_fn(now)
            if inspect.isawaitable(result):
                result = await result
            return bool(result)
        return await self.db.has_recent_activity(now, self.idle_sec)

    async def tick(self, *, force: bool = False) -> DreamResult:
        """
        Run one dream pass. ``force`` bypasses the chat-active guard (tests
        only); the active-persona, idle-channel and batch limits still apply.
        """
        if self._tick_lock.locked():
            return DreamResult(skipped_reason="busy")
        async with self._tick_lock:
            now = self.now_fn()
            state = await self._runtime_state()
            persona = persona_key(state or "")
            if persona is None:
                return DreamResult(skipped_reason="model_not_active")
            if not force and await self._chat_active(now):
                return DreamResult(skipped_reason="chat_active")

            result = DreamResult()
            channels = await self.db.idle_channels(
                now=now,
                idle_sec=self.idle_sec,
                persona=persona,
                lookback_sec=self.lookback_sec,
                min_messages=self.min_messages,
                limit=self.channel_limit,
            )
            for channel in channels:
                guild_id = str(channel["guild_id"])
                channel_id = str(channel["channel_id"])
                key = f"{guild_id}:{channel_id}"
                while result.batches < self.max_batches:
                    if not force and await self._chat_active(self.now_fn()):
                        result.skipped_reason = "chat_active"
                        break
                    cursor = await self.db.get_dream_cursor(
                        guild_id, channel_id, persona
                    )
                    messages = await self.db.fetch_dream_messages(
                        guild_id, channel_id, persona,
                        after_id=cursor, limit=self.batch_size,
                    )
                    if not messages:
                        break
                    # On the first pass, wait until there is enough material.
                    # Once a channel is in progress, finish small tails.
                    if cursor == 0 and len(messages) < self.min_messages:
                        break

                    lang = self.lang_fn(guild_id)
                    prompt = await self._build_prompt(
                        guild_id, persona, messages, lang
                    )
                    try:
                        parsed = self.llm_call(prompt, lang)
                        if inspect.isawaitable(parsed):
                            parsed = await parsed
                    except InferencePreempted:
                        result.preempted = True
                        return result
                    except Exception as exc:
                        logger.warning(
                            "Dream batch failed for %s/%s: %s",
                            guild_id, channel_id, exc,
                        )
                        break
                    if not isinstance(parsed, dict):
                        break

                    await self._apply_result(guild_id, persona, parsed)
                    await self.db.set_dream_cursor(
                        guild_id, channel_id, persona,
                        int(messages[-1]["id"]),
                    )
                    result.batches += 1
                    result.processed_messages += len(messages)
                    if key not in result.processed_channels:
                        result.processed_channels.append(key)
                    if not force and await self._chat_active(self.now_fn()):
                        result.skipped_reason = "chat_active"
                        break
                if result.batches >= self.max_batches:
                    break

            # Vision-aware sticker backlog: only a vision-capable persona
            # may drain pending_tag, and only while the room is quiet.
            character = CHARACTER_KEY_BY_PERSONA.get(persona)
            vision = bool(VISION_CAPABILITY.get(character, False))
            if vision and self.sticker_vault is not None:
                pending_guilds = await self.db.pending_sticker_guilds(
                    persona, limit=20
                )
                for guild_id in pending_guilds:
                    if result.preempted:
                        break
                    if not force and await self._chat_active(self.now_fn()):
                        result.skipped_reason = "chat_active"
                        break
                    lang = self.lang_fn(guild_id)

                    async def sticker_llm(
                        data, content_type, row, _lang=lang,
                    ):
                        return await self.sticker_llm_call(
                            data, content_type, row, _lang
                        )

                    try:
                        tagged = await self.sticker_vault.drain_pending(
                            guild_id, persona,
                            vision_capable=True,
                            llm_call=sticker_llm,
                        )
                    except InferencePreempted:
                        result.preempted = True
                        break
                    result.tagged_stickers += tagged
            return result

    async def _build_prompt(
        self,
        guild_id: str,
        persona: str,
        messages: list[dict],
        lang: str,
    ) -> str:
        display = PERSONA_DISPLAY_NAMES.get(persona, persona)
        memory_row = await self.db.get_persona_memory(
            guild_id, persona, "guild", "guild"
        )
        memory = memory_row["content"] if memory_row else ""
        impressions_rows = await self.db.list_persona_memories(
            guild_id, persona, scope="user"
        )
        impressions = "\n".join(
            f"- {row['subject_id']}: {row['content']}"
            for row in impressions_rows
        )
        profiles = await self.db.list_user_profiles(guild_id, limit=20)
        profile_text = "\n".join(
            f"- user_id={row['user_id']} name={row['display_name']} "
            f"profile={row['profile']} tags={row['tags']}"
            for row in profiles
        )
        jargon_rows = await self.db.list_jargon(
            guild_id,
            statuses=("candidate", "jargon"),
            limit=50,
        ) if JARGON_LEARN_ENABLED else []
        jargon_text = "\n".join(
            f"- {row['term']} [{row['status']}]: {row['meaning']}"
            for row in jargon_rows
        )
        transcript = "\n".join(
            f"[{row['speaker_name'] or row['speaker_role'] or '群友'}] "
            f"{row['content']}"
            + (" [图片]" if row.get("has_media") else "")
            for row in messages
        )
        if lang == "zh":
            return (
                f"当前当值少女：{display}\n"
                f"【她当前的长期记忆】\n{memory or '(空)'}\n"
                f"【她此前的私有印象】\n{impressions or '(空)'}\n"
                f"【群友公开档案】\n{profile_text or '(空)'}\n"
                f"【当前黑话词典】\n{jargon_text or '(空)'}\n"
                f"【只包含她自己参与过的近期对话】\n{transcript}\n\n"
                "请只整理当前当值少女的感受与记忆，不要把别的角色的话"
                "写成她自己的口癖；公开档案只写可以公开的标签/简介，"
                "私密吐槽只放进 impressions；表达样本必须符合当前角色，"
                "不要学习其他角色的专属雷点。"
            )
        return (
            f"Current on-duty persona: {display}\n"
            f"[Her current long-term memory]\n{memory or '(empty)'}\n"
            f"[Her previous private impressions]\n{impressions or '(empty)'}\n"
            f"[Public member profiles]\n{profile_text or '(empty)'}\n"
            f"[Current jargon dictionary]\n{jargon_text or '(empty)'}\n"
            f"[Recent dialogue involving only her]\n{transcript}\n\n"
            "Consolidate only this persona's feelings and memories. Do not "
            "attribute another persona's voice to her; public profiles may "
            "contain only public tags/summary, private impressions go in "
            "impressions, and expression samples must stay in this persona's "
            "voice (never learn another persona's exclusive catchphrase)."
        )

    async def _apply_result(
        self, guild_id: str, persona: str, result: dict,
    ) -> None:
        memory = result.get("persona_memory")
        if isinstance(memory, str) and memory.strip():
            await self.db.upsert_persona_memory(
                guild_id, persona, "guild", "guild", memory.strip()
            )

        impressions = result.get("impressions")
        if isinstance(impressions, list):
            for item in impressions:
                if not isinstance(item, dict):
                    continue
                user_id = item.get("user_id")
                if user_id is None:
                    continue
                content = str(item.get("content") or "").strip()
                affinity = item.get("affinity")
                try:
                    affinity = float(affinity) if affinity is not None else None
                except (TypeError, ValueError):
                    affinity = None
                if content or affinity is not None:
                    await self.db.upsert_persona_memory(
                        guild_id, persona, "user", str(user_id), content,
                        affinity=affinity,
                    )
                tags = item.get("tags")
                if isinstance(tags, list):
                    tags = [str(tag).strip() for tag in tags if str(tag).strip()]
                else:
                    tags = None
                profile = item.get("public_profile")
                display_name = str(item.get("display_name") or "")
                if tags or profile or display_name:
                    await self.db.upsert_user_profile(
                        guild_id, str(user_id),
                        display_name=display_name,
                        profile=str(profile or ""),
                        tags=tags,
                    )

        if JARGON_LEARN_ENABLED:
            jargon = result.get("jargon")
            if isinstance(jargon, list):
                for item in jargon:
                    if not isinstance(item, dict):
                        continue
                    term = str(item.get("term") or "").strip()
                    if not term:
                        continue
                    status = str(item.get("status") or "candidate").lower()
                    if status not in ("candidate", "jargon", "rejected"):
                        status = "candidate"
                    try:
                        confidence = float(item.get("confidence") or 0.0)
                    except (TypeError, ValueError):
                        confidence = 0.0
                    await self.db.upsert_jargon(
                        guild_id, term,
                        status=status,
                        meaning=str(item.get("meaning") or ""),
                        evidence=str(item.get("evidence") or ""),
                        confidence=confidence,
                    )

        expressions = result.get("expressions")
        if isinstance(expressions, list):
            for item in expressions:
                if not isinstance(item, dict):
                    continue
                expression = str(item.get("expression") or "").strip()
                if not expression:
                    continue
                await self.db.upsert_persona_expression(
                    guild_id, persona, expression,
                    situation=str(item.get("situation") or ""),
                    source="dream",
                )

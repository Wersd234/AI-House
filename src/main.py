"""
VRAM Suite (显卡单间) — Discord Bot Entry Point.

A "shared-room" AI girl Discord bot. Three girls (千问大小姐 / 小鲸鱼 /
小狐狸) share a single VRAM bed and take shifts. The bot does NOT let users
switch characters — it sniffs which model the host loaded and swaps
the on-duty girl automatically.

Key behaviours:
  - Background model sniffer (sniffer.py) probes GET /v1/models every
    SNIFFER_INTERVAL_SEC seconds. A single failed probe is treated as
    "model loading" (加载中); only SNIFFER_FAILURES_TO_SLEEP consecutive
    failures flip the suite to ALL_SLEEP (全员断电休眠).
  - On character change: updates Discord presence + posts a handover
    announcement *as the newly-awake girl* (via webhook) in the
    configured broadcast channel.
  - Replies are sent through a channel Webhook carrying the on-duty
    girl's name + avatar (webhook.py) — dodge name/avatar rate limits.
  - Phase 1: messages are debounced into bounded batches, pre-gated
    without VRAM, and all local LLM calls pass through one priority-aware
    single-card scheduler (vram_scheduler.py).
  - Phase 2: chat flow, public profiles/jargon and persona-isolated
    memories live in async SQLite (db.py); idle dreaming consolidates
    them only after the room goes quiet; stickers are collected into a
    deduplicated public/persona vault and tagged only when vision is on.
  - When everyone is asleep (ALL_SLEEP), incoming messages get an
    immersive "别墅打烊" refusal.
"""

import asyncio
import base64
import random
import re
import time
from collections import deque
from datetime import timedelta

import discord
from discord.ext import tasks

from config import (
    logger, DISCORD_TOKEN, HISTORY_MAXLEN, HISTORY_FILE,
    SNIFFER_INTERVAL_SEC, SNIFFER_FAILURES_TO_SLEEP,
    PRESENCE_BY_CHARACTER, PRESENCE_REFRESH_SEC, PRESENCE_MAX_CHARS,
    MEMORY_ENABLED,
    FOLLOWUP_WINDOW_SEC,
    OWNER_USER_ID, INTERJECT_ENABLED, INTERJECT_CHANCE,
    INTERJECT_COOLDOWN_SEC,
    VISION_CAPABILITY, IMAGE_INLINE_MAX_BYTES, MAX_IMAGE_ATTACHMENTS,
    EMOJI_ROSTER_SIZE, STEAL_STICKER_ENABLED, STICKER_MAX_FILE_BYTES,
    REACTIONS_ENABLED,
    SLEEP_REPLY, LOADING_REPLY, LLM_ERROR_REPLY, OOM_REPLY_BY_CHARACTER,
    BUFFER_DEBOUNCE_SEC, BUFFER_MAX_WAIT_SEC, BUFFER_MAX_MESSAGES,
    LOADING_CACHE_TTL_SEC, BUBBLE_MIN_DELAY_SEC, BUBBLE_MAX_DELAY_SEC,
    MAX_BUBBLES, TYPO_RATE_BY_CHARACTER,
    CHAT_MODE, IDLE_BACKOFF_MIN_SEC, IDLE_BACKOFF_MAX_SEC,
    IDLE_BACKOFF_FACTOR, IDLE_BACKOFF_SILENCE_THRESHOLD,
    ROLE_NAME_KEYWORDS, ROLE_TABOO_KEYWORDS,
    IDLE_DREAM_CHECK_INTERVAL_SEC, PERSONA_DISPLAY_NAMES,
    SCHEDULE_CHECK_INTERVAL_SEC,
)
import preprocess
from db import database, persona_key
from dreaming import DreamingEngine
from schedule import ScheduleManager
from sticker_vault import sticker_vault
from debounce import (
    BufferedMessage, DebounceBuffer, DebounceConfig, LoadingMessageCache,
    MessageBatch,
)
from heart_flow import (
    ReplyGate, detect_triggers, is_topic_drifted, maybe_apply_typo,
    split_bubbles,
)
from utils import (
    run_startup_check, get_server_language, get_broadcast_channel,
    load_history, save_history, now_local,
)
from state import (
    get_change_history, get_character, get_dormant_mode,
    set_active_model_id, set_dormant_mode, update_character,
)
from llama_swap import (
    AutoWakeupController, WakeupDecision, probe_running,
)
from sniffer import (
    get_active_model_id, get_sniffed_model,
    resolve_runtime_state, sniff_character,
)
from prompts import (
    build_system_prompt, build_handover_note,
    build_memory_note, build_owner_note, build_interject_note,
    build_persona_memory_note, build_public_profile_note,
    build_jargon_note, build_persona_expressions_note,
    build_schedule_note,
)
from llm_api import (
    LLMModelNotFoundError, LLMTimeoutError, LLMOutOfMemoryError,
    generate_reply, is_model_route_not_found,
)
from personas import log_role_prompt_source
from webhook import is_own_webhook_message, send_as
from commands import setup_commands


def collect_media(message: discord.Message) -> tuple[list, list[str]]:
    """
    Gather media sources on/around a message (GAP #9.9) — Discord images
    live in FOUR places, QQ only had one:

      attachments        uploaded images (incl. forwarded-snapshot ones)
      message.stickers   server stickers (Lottie/JSON filtered out, PNG only)
      embeds             Tenor/Giphy GIFs and link previews land here
      custom emoji       <:name:id> inside text → its CDN png

    Returns (attachments, plain_urls), capped at MAX_IMAGE_ATTACHMENTS total.
    """
    cap = max(MAX_IMAGE_ATTACHMENTS, 1)
    atts: list = []
    urls: list[str] = []

    def full() -> bool:
        return len(atts) + len(urls) >= cap

    def add_att(a):
        ctype = getattr(a, "content_type", None) or ""
        if ctype.startswith("image/") and not full():
            atts.append(a)

    for a in (message.attachments or []):
        add_att(a)
    # forwarded message snapshots (discord.py ≥ 2.4)
    for snap in (getattr(message, "message_snapshots", None) or []):
        for a in (getattr(snap, "attachments", None) or []):
            add_att(a)
    # server stickers — PNG preview only (Lottie/JSON animation can't be
    # fed to a vision model)
    for st in (getattr(message, "stickers", None) or []):
        if not full():
            urls.append(f"https://cdn.discordapp.com/stickers/{st.id}.png")
    # embeds (Tenor/Giphy)
    for e in (getattr(message, "embeds", None) or []):
        im = getattr(e, "image", None)
        url = getattr(im, "url", None) if im else None
        if url and not full():
            urls.append(url)
    # custom emoji mentioned inside text
    for m in preprocess.GUILD_EMOJI_RE.finditer(message.content or ""):
        if not full():
            urls.append(f"https://cdn.discordapp.com/emojis/{m.group(3)}.png")
    return atts, urls


async def _image_part(att) -> dict:
    """
    Build an OpenAI multimodal image_url part from a discord.Attachment.

    Small images are inlined as base64 data URLs (self-contained — the LLM
    host need not reach Discord's CDN, which is often blocked on CN LANs).
    Oversized images fall back to the plain URL.
    """
    try:
        if att.size and att.size <= IMAGE_INLINE_MAX_BYTES:
            data = await att.read()
            if data and len(data) <= IMAGE_INLINE_MAX_BYTES:
                b64 = base64.b64encode(data).decode("ascii")
                ctype = att.content_type or "image/png"
                return {"type": "image_url",
                        "image_url": {"url": f"data:{ctype};base64,{b64}"}}
    except Exception as exc:
        logger.warning("Inline image failed (%s): %s — using URL", att.filename, exc)
    return {"type": "image_url", "image_url": {"url": att.url}}


async def _url_data_url(url: str) -> dict:
    """
    Fetch a plain media URL (sticker preview / Tenor embed / emoji CDN)
    and inline it as a base64 data URL; fall back to the raw URL.
    """
    try:
        import httpx
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
            resp = await client.get(url)
            ctype = resp.headers.get("content-type", "image/png").split(";")[0]
            if resp.status_code == 200 and ctype.startswith("image/") \
                    and 0 < len(resp.content) <= IMAGE_INLINE_MAX_BYTES:
                b64 = base64.b64encode(resp.content).decode("ascii")
                return {"type": "image_url",
                        "image_url": {"url": f"data:{ctype};base64,{b64}"}}
    except Exception as exc:
        logger.debug("Media url inline failed (%s): %s", url, exc)
    return {"type": "image_url", "image_url": {"url": url}}


def build_user_content(display_name: str, user_text: str, images: list,
                       vision: bool, lang: str = "zh"):
    """
    Assemble the user message content for the LLM.

    images interpretation depends on vision:
      vision=True  → images = prepared multimodal parts (from _image_part);
                     result is the OpenAI list [text, image_url...].
      vision=False → images = raw attachments; result is plain text plus a
                     note, so a text-only model knows the images exist but
                     are invisible — and must not hallucinate their content.
      no images    → plain "{name}: {text}" string (as before).
    """
    label = f"{display_name}: {user_text or '...'}"
    if not images:
        return label
    if vision:
        text_part = {"type": "text",
                     "text": f"{display_name}: {user_text or ('（有人发了图片）' if lang == 'zh' else '(someone sent an image)')}"}
        return [text_part, *images]
    # Vision-less: describe the images in text, forbid making things up.
    n = len(images)
    if lang == "zh":
        note = (f"（注：{display_name} 发来 {n} 张图片，但你没有视觉模块、看不到图内容，"
                f"绝不许编造图里有什么；需要时让对方自己描述，或按看不到图自然接话。）")
    else:
        note = (f"(Note: {display_name} sent {n} image(s), but you have no vision module "
                f"and cannot see them. NEVER invent their content — ask the sender to "
                f"describe them, or reply naturally as someone who can't see the picture.)")
    return f"{label}\n{note}"


def build_batch_user_content(text: str, images: list,
                             vision: bool, lang: str = "zh") -> str | list:
    """Build the user content for a merged debounce batch."""
    if not images:
        return text
    if vision:
        return [{"type": "text", "text": text}, *images]
    count = len(images)
    if lang == "zh":
        note = (
            f"（注：这批消息合计带了 {count} 张图片，但你没有视觉模块、"
            f"看不到图内容，绝不许编造图里有什么；需要时让对方自己描述，"
            f"或按看不到图自然接话。）"
        )
    else:
        note = (
            f"(Note: this batch carried {count} image(s), but you have no "
            f"vision module and cannot see them. NEVER invent their content — "
            f"ask the sender to describe them, or reply naturally as someone "
            f"who can't see the picture.)"
        )
    return f"{text}\n{note}"


def build_text_maps(message: discord.Message):
    """
    Resolve the readable-name maps for one message (GAP #9.1 / #9.10).

    Returns (user_names, channel_names, emoji_map, emoji_roster):
      user_names    {id: displayName} — member nickname > global name > username
      channel_names {id: name}
      emoji_map     {name: (id, animated)} — used to turn :name: back into
                    real server emoji on the way out
      emoji_roster  ", "-joined ":name:" list for the system prompt ("" if none)
    """
    guild = message.guild
    user_names: dict = {}
    channel_names: dict = {}
    emoji_map: dict = {}
    if guild is not None:
        for u in (getattr(message, "mentions", None) or []):
            if isinstance(u, discord.Member):
                user_names[str(u.id)] = u.display_name
            elif isinstance(u, discord.User):
                user_names[str(u.id)] = u.global_name or u.name
        for uid in preprocess.USER_MENTION_RE.findall(message.content or ""):
            if uid not in user_names:
                try:
                    mem = guild.get_member(int(uid))
                except (ValueError, TypeError):
                    mem = None
                if mem is not None:
                    user_names[uid] = mem.display_name
        for cid in preprocess.CHANNEL_MENTION_RE.findall(message.content or ""):
            try:
                ch = guild.get_channel(int(cid))
            except (ValueError, TypeError):
                ch = None
            if ch is not None:
                channel_names[cid] = getattr(ch, "name", cid)
        for i, e in enumerate(guild.emojis):
            if i >= EMOJI_ROSTER_SIZE:
                break
            emoji_map.setdefault(e.name, (str(e.id), bool(e.animated)))
    roster = ", ".join(f":{n}:" for n in list(emoji_map)[:EMOJI_ROSTER_SIZE])
    return user_names, channel_names, emoji_map, roster


class VrSuiteBot(discord.Client):
    def __init__(self, *args, **kwargs):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True  # needed to resolve nicknames for <@id> (GAP 9.1/9.4)
        kwargs["intents"] = intents
        super().__init__(*args, **kwargs)

        self.tree = discord.app_commands.CommandTree(self)

        # Per-channel: conversation history with the bot — loaded from
        # data/history.json so restarts no longer wipe the girls' memory
        # of the conversation (GAP #11).
        self.history: dict[str, deque] = load_history(HISTORY_FILE, HISTORY_MAXLEN)

        # Per-channel: unix time of the girl's last reply — powers the hot
        # conversation window (follow-ups answered without an @mention).
        self._last_reply_ts: dict[str, float] = {}

        # Sniffer failure counter — consecutive failures before sleep
        self._sniff_failures: int = 0
        # Last character/model pair written to the startup/switch log.
        self._logged_model_id: tuple[str, str | None] | None = None

        # Guard: only announce a handover once per distinct change
        self._handover_announced: tuple[str, str] | None = None  # (from, to)

        # Phase 1: bounded debounce + short loading cache + pre-gate.
        self._debounce = DebounceBuffer(
            DebounceConfig(
                debounce_sec=BUFFER_DEBOUNCE_SEC,
                max_wait_sec=BUFFER_MAX_WAIT_SEC,
                max_messages=BUFFER_MAX_MESSAGES,
            ),
            on_flush=self._handle_batch,
        )
        self._loading_cache = LoadingMessageCache(
            ttl_sec=LOADING_CACHE_TTL_SEC
        )
        # One loading reply per channel per loading window (avoid spam).
        self._loading_reply_sent: set[str] = set()
        self._gate = ReplyGate(
            chance=INTERJECT_CHANCE,
            cooldown_sec=INTERJECT_COOLDOWN_SEC,
            idle_min_sec=IDLE_BACKOFF_MIN_SEC,
            idle_max_sec=IDLE_BACKOFF_MAX_SEC,
            idle_factor=IDLE_BACKOFF_FACTOR,
            silence_threshold=IDLE_BACKOFF_SILENCE_THRESHOLD,
            enabled=INTERJECT_ENABLED,
            mode=CHAT_MODE,
        )
        # Phase 2: DB-backed sticker vault + idle dreaming worker.
        self._sticker_vault = sticker_vault
        self._dreamer = DreamingEngine(
            database,
            sticker_vault=self._sticker_vault,
            runtime_state_fn=self._runtime_state,
        )
        # Phase 3: unified schedule drives both chat context and Presence.
        self._schedule = ScheduleManager(
            database,
            runtime_state_fn=self._runtime_state,
        )
        self._presence_schedule_signature: tuple[str, str, float] | None = None
        # Phase 5: llama-swap empty-GPU auto-wakeup state.
        self._wakeup_loading = False
        self._wakeup = AutoWakeupController()

    # ── Lifecycle ───────────────────────────────────────────────

    async def setup_hook(self):
        await database.initialize()
        setup_commands(self)
        self.model_sniffer_loop.start()
        self.presence_refresh_loop.start()
        self.dream_loop.start()
        self.schedule_loop.start()
        await self.tree.sync()
        logger.info("Command tree synced.")

    async def on_ready(self):
        # Prime the sniffer once so the model ID is known before the
        # first LLM presence/chat call (SDK requires the model field).
        try:
            await self._sniff_once()
        except Exception as exc:
            logger.warning("Startup sniff failed: %s", exc)

        char = get_character()
        model_id = get_active_model_id()
        self._log_current_model(char, model_id)
        logger.info(
            "✅ VRS '%s' Online | 当前当值: %s (model=%s)",
            self.user.name, char, model_id or "-",
        )
        await self._apply_presence(char)
        # Guild-scoped command sync = instant propagation
        for guild in self.guilds:
            try:
                await self.tree.sync(guild=guild)
            except Exception as exc:
                logger.warning("Guild command sync failed for %s: %s", guild.id, exc)

    # ── Presence ────────────────────────────────────────────────

    async def _apply_presence(self, character: str, schedule=None):
        """Update the bot's signature status to match the on-duty girl.

        Phase 3: the signature follows the current slot of the unified
        villa schedule for the on-duty persona. Static PRESENCE_BY_CHARACTER
        remains the fallback when the schedule is unavailable (ALL_SLEEP
        always uses the static copy).
        """
        activity = PRESENCE_BY_CHARACTER.get(character, PRESENCE_BY_CHARACTER["ALL_SLEEP"])
        persona = persona_key(character)
        if character != "ALL_SLEEP" and persona:
            try:
                current_schedule = schedule or await self._schedule.ensure_today()
                scheduled = current_schedule.activity(
                    persona, now_local().hour
                )
                self._presence_schedule_signature = (
                    current_schedule.date,
                    current_schedule.source,
                    current_schedule.generated_at,
                )
                if scheduled:
                    activity = scheduled[:PRESENCE_MAX_CHARS].strip()
            except Exception as exc:
                logger.warning("Schedule presence unavailable, using static: %s", exc)

        try:
            await self.change_presence(activity=discord.Game(name=activity))
            logger.info("Presence updated → %s: '%s'", character, activity)
        except Exception as exc:
            logger.warning("Presence update failed: %s", exc)

    # ── Runtime state / trigger helpers ─────────────────────────

    def _runtime_state(self) -> str:
        """ONLINE character / LOADING / ALL_SLEEP for the current probe state."""
        if getattr(self, "_wakeup_loading", False):
            return "LOADING"
        return resolve_runtime_state(
            get_character(),
            self._sniff_failures,
            SNIFFER_FAILURES_TO_SLEEP,
        )

    def _interject_possible(self) -> bool:
        return self._gate.enabled and self._gate.mode != "normal"

    @staticmethod
    def _author_name(author) -> str:
        return (
            getattr(author, "display_name", None)
            or getattr(author, "global_name", None)
            or getattr(author, "name", None)
            or "某人"
        )

    def _is_reply_to_bot(self, message: discord.Message) -> bool:
        reference = getattr(message, "reference", None)
        resolved = getattr(reference, "resolved", None) if reference else None
        if resolved is None:
            return False
        author = getattr(resolved, "author", None)
        if self.user is not None and author == self.user:
            return True
        # Reply to a webhook bubble: its author is not self.user.
        return is_own_webhook_message(resolved)

    def _message_trigger(self, message: discord.Message, content: str):
        channel_id = str(message.channel.id)
        is_hot = (
            FOLLOWUP_WINDOW_SEC > 0
            and time.time() - self._last_reply_ts.get(channel_id, 0)
            < FOLLOWUP_WINDOW_SEC
        )
        info = detect_triggers(
            content,
            character=get_character(),
            is_mention=bool(self.user and self.user in (message.mentions or [])),
            is_reply_to_bot=self._is_reply_to_bot(message),
            is_owner=bool(OWNER_USER_ID)
            and str(message.author.id) == OWNER_USER_ID,
            is_hot=is_hot,
            role_names=ROLE_NAME_KEYWORDS,
            role_taboos=ROLE_TABOO_KEYWORDS,
        )
        return info

    @staticmethod
    def _metadata_for(info) -> dict:
        return {
            "is_mention": info.is_mention,
            "is_reply_to_bot": info.is_reply_to_bot,
            "is_name_call": info.is_name_call,
            "is_owner": info.is_owner,
            "is_hot": info.is_hot,
            "taboo_hit": info.taboo_hit,
            "taboo_role": info.taboo_role,
            "strong": info.strong,
            "should_process": info.should_process,
        }

    async def _flush_loading_cache(self, character: str) -> None:
        """Deliver cached strong triggers after a model becomes ready.

        Entries older than LOADING_CACHE_TTL_SEC are dropped. An ALL_SLEEP
        transition turns cached messages into one immersive sleep reply per
        channel instead of replaying stale @ mentions.
        """
        now = time.monotonic()
        for stream_id in self._loading_cache.stream_ids():
            entries = self._loading_cache.pop_ready(stream_id, now=now)
            if not entries:
                continue
            if character == "ALL_SLEEP":
                try:
                    await entries[0].message.channel.send(SLEEP_REPLY)
                except Exception as exc:
                    logger.warning("Sleep reply for cached trigger failed: %s", exc)
                continue
            batch = MessageBatch(
                stream_id=stream_id,
                items=tuple(
                    BufferedMessage(
                        message=entry.message,
                        received_at=entry.received_at,
                        metadata=entry.metadata,
                    )
                    for entry in entries
                ),
                created_at=time.monotonic(),
            )
            await self._handle_batch(batch)
        self._loading_reply_sent.clear()

    # ── Model Sniffer Loop (心跳嗅探器) ─────────────────────────

    def _log_current_model(
        self, character: str, model_id: str | None = None,
    ) -> None:
        """Log the exact model route only when character/model changes."""
        model_id = model_id or get_active_model_id()
        key = (character, model_id)
        if getattr(self, "_logged_model_id", None) == key:
            return
        self._logged_model_id = key
        logger.info(
            "当前当值: %s (model=%s)",
            character, model_id or "-",
        )
        if character in ("QWEN", "DEEPSEEK", "GLM"):
            log_role_prompt_source(character, "zh")

    async def _apply_character_transition(
        self, new_char: str, model_id: str | None = None,
    ) -> None:
        """Update state/presence/handover and deliver cached triggers."""
        old_char = get_character()
        if model_id is None and new_char != "ALL_SLEEP":
            model_id = get_active_model_id()
        if new_char != old_char:
            changed = update_character(new_char, model_id=model_id)
            if changed:
                await self._apply_presence(new_char)
                await self._announce_handover(old_char, new_char)
        elif new_char == "ALL_SLEEP":
            set_active_model_id(None)
        elif model_id:
            # Same character but a different real route (model swap).
            set_active_model_id(model_id)
        self._log_current_model(new_char, model_id)
        await self._flush_loading_cache(new_char)

    async def _mark_wakeup_loading(self) -> None:
        self._wakeup_loading = True
        logger.info("💤 GPU empty — requesting default Qwen wakeup")

    async def _sniff_direct_model(self) -> WakeupDecision:
        """Original /v1/models path for a native single-model service."""
        new_char = await asyncio.to_thread(sniff_character)
        if new_char == "ALL_SLEEP":
            self._sniff_failures += 1
            if self._sniff_failures < SNIFFER_FAILURES_TO_SLEEP:
                logger.info(
                    "Probe failed %d/%d — 模型加载中，保持当前角色",
                    self._sniff_failures, SNIFFER_FAILURES_TO_SLEEP,
                )
                return WakeupDecision("loading", reason="direct probe failed")
            self._sniff_failures = SNIFFER_FAILURES_TO_SLEEP
        else:
            self._sniff_failures = 0
        await self._apply_character_transition(
            new_char, model_id=get_sniffed_model()
        )
        if new_char == "ALL_SLEEP":
            return WakeupDecision(
                "unreachable", reason="native model unavailable"
            )
        return WakeupDecision(
            "switch", character=new_char, reason="native model ready"
        )

    async def _sniff_once(
        self, *, force_wakeup: bool = False,
    ) -> WakeupDecision:
        """One llama-swap / native-service probe cycle."""
        if get_dormant_mode():
            self._wakeup_loading = False
            await self._apply_character_transition("ALL_SLEEP")
            return WakeupDecision("dormant")

        probe = await probe_running()
        if probe.status == "unreachable":
            self._wakeup_loading = False
            self._sniff_failures = 0
            await self._apply_character_transition("ALL_SLEEP")
            logger.info(
                "llama-swap /running unreachable — ALL_SLEEP, no wakeup (%s)",
                probe.error or "connection failed",
            )
            return WakeupDecision("unreachable", reason=probe.error)

        if probe.status == "not_found":
            self._wakeup_loading = False
            return await self._sniff_direct_model()

        decision = await self._wakeup.handle_probe(
            probe,
            force=force_wakeup,
            on_loading=self._mark_wakeup_loading,
        )
        if decision.action == "switch":
            self._wakeup_loading = False
            self._sniff_failures = 0
            await self._apply_character_transition(
                decision.character or "ALL_SLEEP",
                model_id=decision.model_id,
            )
        elif decision.action in (
            "loading", "wake_requested", "cooldown",
            "wake_failed", "wake_in_flight",
        ):
            self._wakeup_loading = True
            self._sniff_failures = 0
            # Only a real model matched from /running may stay active while
            # loading. A default wakeup target is intentionally not active.
            if decision.action == "loading":
                set_active_model_id(get_active_model_id())
            else:
                set_active_model_id(None)
            logger.info(
                "llama-swap state: %s (%s)",
                decision.action, decision.model_id or "-",
            )
        elif decision.action in ("circuit_open", "disabled", "no_model"):
            self._wakeup_loading = False
            self._sniff_failures = 0
            await self._apply_character_transition("ALL_SLEEP")
            logger.warning(
                "llama-swap auto-wakeup stopped: %s (%s)",
                decision.action, decision.reason,
            )
        else:
            self._wakeup_loading = False
            if get_character() != "ALL_SLEEP":
                await self._apply_character_transition("ALL_SLEEP")
        return decision

    @tasks.loop(seconds=SNIFFER_INTERVAL_SEC)
    async def model_sniffer_loop(self):
        await self.wait_until_ready()
        try:
            await self._sniff_once()
        except Exception as exc:
            logger.warning("Sniffer tick failed: %s", exc)

    async def enter_dormant(self) -> str:
        """Host lock-door: pause auto-wakeup and force ALL_SLEEP immediately."""
        set_dormant_mode(True)
        self._wakeup_loading = False
        self._sniff_failures = 0
        await self._wakeup.cancel_pending()
        await self._apply_character_transition("ALL_SLEEP")
        return "🔒 房东锁门休眠：自动唤醒已暂停，别墅打烊。"

    async def leave_dormant_and_wakeup(self) -> str:
        """Host unlock: clear dormant mode and trigger a force wakeup cycle."""
        set_dormant_mode(False)
        self._wakeup_loading = False

        async def _resume() -> None:
            try:
                decision = await self._sniff_once(force_wakeup=True)
                logger.info(
                    "🔓 /wakeup resume → %s (%s)",
                    decision.action, decision.model_id or "-",
                )
            except Exception as exc:
                logger.warning("/wakeup resume failed: %s", exc)

        asyncio.create_task(_resume())
        return "🔓 已解除休眠，正在检查空载模型并按需唤醒默认 Qwen。"

    @model_sniffer_loop.before_loop
    async def _before_sniffer(self):
        await self.wait_until_ready()

    # ── Presence Auto-Refresh (签名定时刷新) ──────────────────────
    # Keeps the on-duty girl's signature aligned with the current slot of
    # the unified villa schedule: every PRESENCE_REFRESH_SEC (default 2h)
    # it re-reads the schedule and updates Presence.

    @tasks.loop(seconds=PRESENCE_REFRESH_SEC)
    async def presence_refresh_loop(self):
        await self.wait_until_ready()
        char = get_character()
        if char == "ALL_SLEEP":
            # Nobody awake — the static sleep copy is already correct.
            return
        logger.info("⏰ Refreshing time-aware presence for %s", char)
        await self._apply_presence(char)

    @presence_refresh_loop.before_loop
    async def _before_presence_refresh(self):
        await self.wait_until_ready()

    # ── Unified Villa Schedule (每日24小时日程) ──────────────────

    @tasks.loop(seconds=SCHEDULE_CHECK_INTERVAL_SEC)
    async def schedule_loop(self):
        await self.wait_until_ready()
        try:
            schedule = await self._schedule.ensure_today()
            signature = (schedule.date, schedule.source, schedule.generated_at)
            if signature != self._presence_schedule_signature:
                self._presence_schedule_signature = signature
                char = get_character()
                if char != "ALL_SLEEP":
                    await self._apply_presence(char, schedule=schedule)
        except Exception as exc:
            logger.warning("Schedule tick failed: %s", exc)

    # ── Idle Dreaming (闲时做梦) ─────────────────────────────────

    @tasks.loop(seconds=IDLE_DREAM_CHECK_INTERVAL_SEC)
    async def dream_loop(self):
        await self.wait_until_ready()
        try:
            result = await self._dreamer.tick()
            if result.batches or result.tagged_stickers:
                logger.info(
                    "🌙 Dream tick: batches=%d messages=%d tagged=%d "
                    "preempted=%s skipped=%s",
                    result.batches,
                    result.processed_messages,
                    result.tagged_stickers,
                    result.preempted,
                    result.skipped_reason or "-",
                )
        except Exception as exc:
            logger.warning("Dream tick failed: %s", exc)

    # ── Handover Announcement (交接班公告) ───────────────────────

    async def _announce_handover(self, old_char: str, new_char: str):
        """Post an in-character handover line, sent AS the newly-awake girl."""
        if new_char == "ALL_SLEEP":
            # Everyone left — post a generic "别墅打烊" note instead.
            await self._announce_power_off()
            return
        if self._handover_announced == (old_char, new_char):
            return
        self._handover_announced = (old_char, new_char)

        for guild in self.guilds:
            gid = str(guild.id)
            cid = get_broadcast_channel(gid)
            if not cid:
                continue
            ch = guild.get_channel(int(cid))
            if ch and ch.permissions_for(guild.me).send_messages:
                try:
                    lang = get_server_language(gid)
                    note = build_handover_note(lang, old_char, new_char)
                    # Send AS the newly-awake girl (webhook identity)
                    await send_as(ch, new_char, note)
                    logger.info("📡 Handover %s→%s → guild %s", old_char, new_char, gid)
                except discord.HTTPException as e:
                    logger.warning("Handover announce fail: %s", e)

    async def _announce_power_off(self):
        """Post a generic '别墅打烊' note when everyone falls asleep."""
        if self._handover_announced == ("*", "ALL_SLEEP"):
            return
        self._handover_announced = ("*", "ALL_SLEEP")
        for guild in self.guilds:
            gid = str(guild.id)
            cid = get_broadcast_channel(gid)
            if not cid:
                continue
            ch = guild.get_channel(int(cid))
            if ch and ch.permissions_for(guild.me).send_messages:
                try:
                    lang = get_server_language(gid)
                    note = (
                        "🔌 别墅的灯熄灭了，大门反锁。千问大小姐、小鲸鱼和小狐狸都回房睡下了。"
                        if lang == "zh" else
                        "🔌 Power cut — the villa is locked up. Miss Qwen, Little Whale and Little Fox are all asleep."
                    )
                    await ch.send(note)
                    logger.info("📡 Power-off announce → guild %s", gid)
                except discord.HTTPException as e:
                    logger.warning("Power-off announce fail: %s", e)

    # ── Helpers ─────────────────────────────────────────────────

    async def _record_human_message(
        self, message: discord.Message, guild_id: str, channel_id: str,
    ) -> None:
        """Persist a human message into the public chat flow."""
        try:
            created_at = (
                message.created_at.timestamp()
                if getattr(message, "created_at", None) else time.time()
            )
            has_media = bool(
                getattr(message, "attachments", None)
                or getattr(message, "stickers", None)
                or getattr(message, "embeds", None)
                or getattr(message, "message_snapshots", None)
            )
            await database.add_chat_message(
                guild_id=guild_id,
                channel_id=channel_id,
                message_id=str(message.id),
                speaker_id=str(message.author.id),
                speaker_name=self._author_name(message.author),
                speaker_role="",
                content=message.content or "",
                has_media=has_media,
                created_at=created_at,
            )
        except Exception as exc:
            logger.debug("Chat flow record failed: %s", exc)

    async def _steal_message_media(
        self, message: discord.Message, guild_id: str,
    ) -> None:
        """Auto-collect image attachments / downloadable media into the vault."""
        if not STEAL_STICKER_ENABLED:
            return
        try:
            attachments, urls = collect_media(message)
        except Exception as exc:
            logger.debug("Media collection failed: %s", exc)
            return

        for attachment in attachments:
            try:
                size = getattr(attachment, "size", 0) or 0
                if size and size > STICKER_MAX_FILE_BYTES:
                    continue
                data = await attachment.read()
                await self._sticker_vault.collect_bytes(
                    guild_id,
                    data,
                    getattr(attachment, "content_type", "") or "",
                    pool="public",
                    name=getattr(attachment, "filename", "") or "",
                    source=f"discord:{message.id}",
                )
            except Exception as exc:
                logger.debug("Attachment steal failed: %s", exc)

        for url in urls:
            try:
                await self._sticker_vault.collect_url(
                    guild_id, url, pool="public",
                    source=f"discord:{message.id}",
                )
            except Exception as exc:
                logger.debug("URL steal failed (%s): %s", url, exc)

    def _history_as_messages(self, channel_id: str, current_name: str) -> list[dict]:
        out = []
        for entry in self.history[channel_id]:
            if entry.get("role") == "user":
                name = entry.get("name") or current_name
                out.append({
                    "role": "user",
                    "content": f"{name}: {entry.get('content', '')}",
                })
            else:
                out.append({"role": "assistant", "content": entry.get("content", "")})
        return out

    async def _react_safe(self, message: discord.Message, react: str) -> None:
        """Attach one reaction (unicode or this-guild custom emoji), never crash."""
        try:
            em = preprocess.CUSTOM_EMOJI_RE.fullmatch(react)
            if em:
                # discord.py 2.7: Emoji() can't be built by hand; prefer the
                # real cached GuildEmote (authorization), else PartialEmoji.
                eid = int(em.group(3))
                emoji_obj = (message.guild.get_emoji(eid)
                             if message.guild else None)
                if emoji_obj is None:
                    emoji_obj = discord.PartialEmoji(
                        name=em.group(2), id=eid, animated=em.group(1) == "a")
                await message.add_reaction(emoji_obj)
            else:
                await message.add_reaction(react)
        except Exception as exc:
            logger.debug("Reaction failed on msg %s: %s", message.id, exc)

    def _owner_name(self, message: discord.Message) -> str:
        """Display name of OWNER_USER_ID (cached member > trigger author > '主人')."""
        try:
            oid = int(OWNER_USER_ID)
        except (TypeError, ValueError):
            return "主人"
        if message.guild is not None:
            mem = message.guild.get_member(oid)
            if mem is not None:
                return mem.display_name
        if message.author.id == oid:
            return message.author.display_name
        return "主人"

    async def _ambient_lines(
        self,
        message: discord.Message,
        exclude_ids: set[int] | None = None,
    ) -> str:
        """
        Ambient feed: human chatter she MISSED since her last reply —
        labeled `昵称: 内容` line by line, in order. Without this she only
        ever sees her own Q&A turns and honestly cannot tell what B and C
        were arguing about two floors up (multi-person rooms).
        """
        if message.guild is None:
            return ""
        ts = self._last_reply_ts.get(str(message.channel.id), 0)
        cutoff = (discord.utils.utcnow() - timedelta(seconds=max(time.time() - ts, 0))
                  if ts else None)
        exclude_ids = exclude_ids or set()
        human: list = []
        try:
            async for m in message.channel.history(limit=12, before=message):
                if m.author.bot or m.id == message.id or m.id in exclude_ids:
                    continue
                if cutoff is not None and m.created_at < cutoff:
                    break
                human.append(m)
                if len(human) >= 6:
                    break
        except discord.HTTPException as exc:
            logger.debug("Ambient history fetch failed: %s", exc)
            return ""
        if not human:
            return ""
        human.reverse()
        names: dict[str, str] = {}
        for m in human:
            a = m.author
            names[str(a.id)] = (a.display_name if isinstance(a, discord.Member)
                                 else (a.global_name or a.name))
        lines = []
        for m in human:
            txt = preprocess.prettify_text(m.content or "", names, {})
            if not txt:
                continue
            lines.append(f"{names.get(str(m.author.id), '?')}: {txt[:100]}")
        return "\n".join(lines)

    def _batch_text_maps(self, batch: MessageBatch):
        user_names: dict = {}
        channel_names: dict = {}
        emoji_map: dict = {}
        emoji_roster = ""
        for item in batch.items:
            names, channels, emojis, roster = build_text_maps(item.message)
            user_names.update(names)
            channel_names.update(channels)
            for name, value in emojis.items():
                emoji_map.setdefault(name, value)
            if roster:
                emoji_roster = roster
        return user_names, channel_names, emoji_map, emoji_roster

    @staticmethod
    async def _resolve_quote_message(channel, quote_id, batch: MessageBatch):
        if not quote_id:
            return None
        for item in batch.items:
            if str(item.message.id) == str(quote_id):
                return item.message
        try:
            return await channel.fetch_message(int(quote_id))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException,
                TypeError, ValueError):
            return None

    async def _recent_text_since_batch(
        self,
        channel,
        batch: MessageBatch,
        exclude_ids: set[int],
    ) -> str:
        """Text of human messages that arrived after the batch while waiting."""
        if not batch.items:
            return ""
        last = batch.items[-1].message
        try:
            recent = [
                m async for m in channel.history(limit=8)
                if not m.author.bot
                and m.id not in exclude_ids
                and m.id != last.id
                and m.created_at > last.created_at
            ]
        except discord.HTTPException as exc:
            logger.debug("Drift history fetch failed: %s", exc)
            return ""
        if not recent:
            return ""
        recent.reverse()
        names = {
            str(m.author.id): self._author_name(m.author) for m in recent
        }
        return "\n".join(
            f"{names.get(str(m.author.id), '?')}: "
            f"{preprocess.prettify_text(m.content or '', names, {})[:100]}"
            for m in recent
        )

    async def _send_oom_reply(self, channel, character: str) -> None:
        copy = OOM_REPLY_BY_CHARACTER.get(
            character, "显存爆了，先让我喘口气……"
        )
        try:
            await send_as(channel, character, copy)
        except Exception as exc:
            logger.warning("OOM reply send failed: %s", exc)
            try:
                await channel.send(copy)
            except Exception as inner:
                logger.debug("OOM fallback send failed: %s", inner)

    async def _reply_llm_failure(
        self, channel, character: str, error: Exception | None,
    ) -> None:
        """Send the right failure copy for the real runtime state.

        LOADING_REPLY is reserved for a state machine that is genuinely
        LOADING (or a connection timeout). A 404 from llama-swap while the
        model is ready is logged with the requested model, re-sniffed once,
        and answered with the neutral LLM_ERROR_REPLY instead of pretending
        the model is still loading.
        """
        runtime_state = self._runtime_state()
        route_error = isinstance(error, LLMModelNotFoundError) or (
            error is not None and is_model_route_not_found(error)
        )
        requested = (
            getattr(error, "requested_model", None)
            or get_active_model_id()
            or "-"
        )
        if route_error:
            logger.error(
                "LLM chat failed with HTTP 404 (no router for requested "
                "model): requested model=%s runtime_state=%s — %s",
                requested, runtime_state, error,
            )
            if runtime_state != "LOADING":
                try:
                    await self._sniff_once()
                except Exception as exc:
                    logger.warning(
                        "Re-sniff after model route 404 failed: %s", exc
                    )
                runtime_state = self._runtime_state()
            reply = (
                LOADING_REPLY if runtime_state == "LOADING"
                else LLM_ERROR_REPLY
            )
        elif isinstance(error, LLMTimeoutError):
            logger.warning(
                "LLM chat timed out: requested model=%s runtime_state=%s — "
                "using loading reply",
                requested, runtime_state,
            )
            reply = LOADING_REPLY
        elif runtime_state == "LOADING":
            reply = LOADING_REPLY
        else:
            if error is None:
                logger.warning(
                    "LLM chat returned no answer while runtime_state=%s; "
                    "using failure reply",
                    runtime_state,
                )
            else:
                logger.error(
                    "LLM chat failed while runtime_state=%s "
                    "(requested model=%s): %s",
                    runtime_state, requested, error,
                )
            reply = LLM_ERROR_REPLY
        try:
            await channel.send(reply)
        except Exception as exc:
            logger.debug("LLM failure reply send failed: %s", exc)

    async def _handle_batch(self, batch: MessageBatch) -> None:
        """Process one merged debounce batch under the single-card scheduler."""
        if not batch:
            return

        channel = batch.items[-1].message.channel
        channel_id = batch.stream_id
        guild_id = (
            str(channel.guild.id) if channel.guild
            else str(batch.items[-1].message.author.id)
        )
        lang = get_server_language(guild_id)
        state = self._runtime_state()
        character = get_character()

        if state == "ALL_SLEEP":
            try:
                await channel.send(SLEEP_REPLY)
            except Exception as exc:
                logger.debug("Sleep reply failed: %s", exc)
            return

        if state == "LOADING":
            queued = 0
            for item in batch.items:
                if item.metadata.get("strong"):
                    self._loading_cache.add(
                        channel_id, item.message, item.metadata,
                        now=item.received_at,
                    )
                    queued += 1
            if queued and channel_id not in self._loading_reply_sent:
                self._loading_reply_sent.add(channel_id)
                try:
                    await channel.send(LOADING_REPLY)
                except Exception as exc:
                    logger.debug("Loading reply failed: %s", exc)
            return

        if channel_id not in self.history:
            self.history[channel_id] = deque(maxlen=HISTORY_MAXLEN)

        strong = batch.has_metadata("strong")
        hot = batch.has_metadata("is_hot")
        interject = not (strong or hot)
        now = time.monotonic()
        if interject and not self._gate.can_interject(channel_id, now):
            return

        trigger_item = next(
            (item for item in reversed(batch.items)
             if item.metadata.get("strong")),
            batch.items[-1],
        )
        trigger_message = trigger_item.message

        user_names, channel_names, emoji_map, emoji_roster = (
            self._batch_text_maps(batch)
        )
        lines: list[str] = []
        item_texts: list[str] = []
        item_media_counts: list[int] = []
        media_atts: list = []
        media_urls: list[str] = []
        for item in batch.items:
            msg = item.message
            text = (msg.content or "").strip()
            if self.user is not None:
                text = re.sub(rf"<@!?{self.user.id}>", "", text).strip()
            snap_text = preprocess.format_snapshots(
                getattr(msg, "message_snapshots", None)
            )
            if snap_text:
                text = f"{text}\n{snap_text}" if text else snap_text
            text = preprocess.prettify_text(text, user_names, channel_names)
            atts, urls = collect_media(msg)
            item_media_counts.append(len(atts) + len(urls))
            media_atts.extend(atts)
            media_urls.extend(urls)
            line_text = text or (
                "（发了图片）" if lang == "zh" else "(sent an image)"
            )
            name = self._author_name(msg.author)
            lines.append(f"[id:{msg.id}] {name}: {line_text}")
            item_texts.append(text)

        media_atts = media_atts[:MAX_IMAGE_ATTACHMENTS]
        media_urls = media_urls[
            :max(0, MAX_IMAGE_ATTACHMENTS - len(media_atts))
        ]
        n_media = len(media_atts) + len(media_urls)

        ambient = await self._ambient_lines(
            trigger_message,
            exclude_ids={msg.id for msg in batch.messages},
        )
        if interject:
            header = (
                "【频道闲聊·最近】以下消息没人 @ 你，是你自己凑过来听的；"
                "每条带消息 id（可用于 quote_msg_id）："
                if lang == "zh" else
                "[Overheard chatter] Nobody @-ed you; you are eavesdropping. "
                "Each line carries a message id usable as quote_msg_id:"
            )
        else:
            header = (
                "【本轮合并消息】按时间顺序合并处理，每条带消息 id（可用于 quote_msg_id）："
                if lang == "zh" else
                "[Merged batch] Process these messages in order; each line "
                "carries a message id usable as quote_msg_id:"
            )
        batch_text = f"{header}\n" + "\n".join(lines)
        if ambient:
            label = (
                "【旁听·自你上次说话以来的楼层】\n"
                if lang == "zh"
                else "[Overheard since you last spoke, in order]\n"
            )
            batch_text = f"{label}{ambient}\n---\n{batch_text}"

        extra = ""
        persona = persona_key(character) or ""
        history_len = len(self.history[channel_id])
        if history_len == 0 and get_change_history():
            latest = get_change_history()[0]
            if latest["to"] == character:
                extra += build_handover_note(lang, latest["from"], character)
        if MEMORY_ENABLED:
            shared_memory = await database.get_shared_memory(guild_id)
            extra += build_memory_note(lang, shared_memory)
            persona_memory = (
                await database.get_persona_memory(
                    guild_id, persona, "guild", "guild"
                ) if persona else None
            )
            impression = (
                await database.get_persona_memory(
                    guild_id, persona, "user", str(trigger_message.author.id)
                ) if persona else None
            )
            memory_text = (
                persona_memory["content"] if persona_memory else ""
            )
            impression_text = (
                impression["content"] if impression else ""
            )
            if impression and impression.get("affinity") is not None:
                impression_text += (
                    f"（好感/态度={float(impression['affinity']):+.2f}）"
                )
            extra += build_persona_memory_note(
                lang, persona, memory_text, impression_text
            )
            profile_row = await database.get_user_profile(
                guild_id, str(trigger_message.author.id)
            )
            extra += build_public_profile_note(lang, profile_row)
            expression_rows = (
                await database.list_persona_expressions(
                    guild_id, persona, limit=10
                ) if persona else []
            )
            extra += build_persona_expressions_note(lang, expression_rows)
        jargon_rows = await database.list_jargon(
            guild_id, statuses=("candidate", "jargon"), limit=20
        )
        extra += build_jargon_note(lang, jargon_rows)
        if persona:
            current_schedule = await self._schedule.get_schedule()
            hour = now_local().hour
            extra += build_schedule_note(
                lang,
                current_schedule.activity(persona, hour),
                current_schedule.roommates(persona, hour),
            )
        if OWNER_USER_ID:
            extra += build_owner_note(
                lang, self._owner_name(trigger_message), character
            )
        if emoji_roster:
            extra += (
                ("\n[可用服务器表情] 回复里写 :名字: 会自动变成本服务器表情："
                 + emoji_roster)
                if lang == "zh" else
                ("\n[Server emoji] write :name: in replies, it renders as the "
                 "server's emoji: " + emoji_roster)
            )
        sticker_list = (
            await self._sticker_vault.roster(guild_id, persona)
            if persona else ""
        )
        if sticker_list:
            extra += (
                ("\n[表情包库存] 回复里写 [sticker:tag]（最多一个）会附上对应梗图："
                 + sticker_list)
                if lang == "zh" else
                ("\n[Meme library] write [sticker:tag] (max one) in your reply "
                 "to attach that meme: " + sticker_list)
            )
        known_tags = (
            await self._sticker_vault.known_tags(guild_id, persona)
            if persona else set()
        )
        if interject:
            extra += build_interject_note(lang)

        system_prompt = build_system_prompt(character, lang, extra_notes=extra)

        vision = VISION_CAPABILITY.get(character, False)
        if n_media and vision:
            image_input = (
                [await _image_part(att) for att in media_atts]
                + [await _url_data_url(url) for url in media_urls]
            )
        else:
            image_input = media_atts + list(media_urls)
        user_content = build_batch_user_content(
            batch_text, image_input, vision, lang
        )

        messages = [{"role": "system", "content": system_prompt}]
        messages.extend(
            self._history_as_messages(
                channel_id, self._author_name(trigger_message.author)
            )
        )
        messages.append({"role": "user", "content": user_content})

        oom = False
        llm_error: Exception | None = None
        async with channel.typing():
            try:
                llm_resp = await generate_reply(messages)
            except LLMOutOfMemoryError:
                llm_resp = None
                oom = True
            except LLMModelNotFoundError as exc:
                llm_resp = None
                llm_error = exc
            except LLMTimeoutError as exc:
                llm_resp = None
                llm_error = exc
            except Exception as exc:
                # generate_reply normally swallows ordinary backend errors;
                # this is a defensive path for custom/monkeypatched callers.
                llm_resp = None
                llm_error = exc
        if oom:
            await self._send_oom_reply(channel, character)
            self._gate.note_silent(channel_id, now)
            return
        if llm_resp is None:
            await self._reply_llm_failure(channel, character, llm_error)
            self._gate.note_silent(channel_id, now)
            return

        should_reply = bool(llm_resp.get("should_reply", True))
        memo = (llm_resp.get("desc") or "").strip()
        quote_id = llm_resp.get("quote_msg_id")
        reaction_raw = (
            llm_resp.get("reaction_emoji")
            or llm_resp.get("poke_reaction")
            or llm_resp.get("reaction")
        )

        sticker_tags: list[str] = []
        bubbles: list[str] = []
        if should_reply:
            for bubble in (llm_resp.get("bubbles") or []):
                if not isinstance(bubble, str):
                    continue
                clean, tags = preprocess.extract_stickers(bubble, known_tags)
                sticker_tags.extend(tags)
                if clean:
                    bubbles.append(clean)
            if not bubbles:
                fallback = (llm_resp.get("reply") or "").strip()
                if fallback:
                    clean, tags = preprocess.extract_stickers(
                        fallback, known_tags
                    )
                    sticker_tags.extend(tags)
                    bubbles = split_bubbles(clean, max_bubbles=MAX_BUBBLES)
        sticker_intent = llm_resp.get("sticker_intent")
        if sticker_intent:
            selected = await self._sticker_vault.select_for_intent(
                guild_id, persona, sticker_intent
            )
            if selected is not None:
                sticker_tags.append(selected["tag"])
        # Preserve order and send at most one meme.
        sticker_tags = list(dict.fromkeys(sticker_tags))[:1]
        sticker_rows = []
        for tag in sticker_tags:
            selected = await self._sticker_vault.select_tag(
                guild_id, persona, tag
            )
            if selected is not None:
                sticker_rows.append(selected)
                break

        # Attention drift: only abandon a non-strong summon.
        if not strong:
            if llm_resp.get("attention_drift"):
                self._gate.note_silent(channel_id, now)
                logger.info("Attention drift flag — dropping reply for #%s",
                            channel_id)
                return
            recent_text = await self._recent_text_since_batch(
                channel, batch, {msg.id for msg in batch.messages}
            )
            if recent_text and is_topic_drifted(batch_text, recent_text):
                self._gate.note_silent(channel_id, now)
                logger.info("Topic drifted while waiting — dropping reply for #%s",
                            channel_id)
                return

        quote_message = await self._resolve_quote_message(
            channel, quote_id, batch
        )
        reaction = (
            preprocess.resolve_role_reaction(character, reaction_raw)
            if REACTIONS_ENABLED else None
        )
        reaction_target = quote_message or trigger_message

        sent_text = False
        sent_sticker = False
        assistant_message_id = None
        assistant_history_text = ""
        if should_reply and bubbles:
            bubbles = maybe_apply_typo(
                bubbles, character, TYPO_RATE_BY_CHARACTER
            )
            assistant_history_text = " ".join(bubbles)
            bubbles = [
                preprocess.apply_guild_emojis(bubble, emoji_map)
                for bubble in bubbles
            ]
            for index, bubble in enumerate(bubbles):
                sent = await send_as(
                    channel,
                    character,
                    bubble,
                    quote_message=quote_message if index == 0 else None,
                )
                sent_text = True
                if assistant_message_id is None and sent is not None:
                    assistant_message_id = getattr(sent, "id", None)
                if index < len(bubbles) - 1:
                    await asyncio.sleep(
                        random.uniform(
                            BUBBLE_MIN_DELAY_SEC, BUBBLE_MAX_DELAY_SEC
                        )
                    )

        for row in sticker_rows:
            path = self._sticker_vault.path_for(row)
            if path:
                await send_as(
                    channel, character, "", files=[discord.File(path)]
                )
                await self._sticker_vault.mark_used(row)
                sent_sticker = True

        if reaction:
            await self._react_safe(reaction_target, reaction)

        participated = sent_text or sent_sticker or reaction is not None
        if not participated:
            self._gate.note_silent(channel_id, now)
            return

        if sent_text or sent_sticker:
            self._last_reply_ts[channel_id] = time.time()
            for item, text, media_count in zip(
                batch.items, item_texts, item_media_counts
            ):
                hist_text = text
                if memo and media_count:
                    hist_text = f"{hist_text} [图片: {memo}]"
                self.history[channel_id].append({
                    "role": "user",
                    "content": hist_text,
                    "name": self._author_name(item.message.author),
                })
            assistant_text = assistant_history_text
            if assistant_text:
                self.history[channel_id].append({
                    "role": "assistant",
                    "content": assistant_text,
                })
            save_history(HISTORY_FILE, self.history)
            speaker_name = PERSONA_DISPLAY_NAMES.get(persona, character)
            try:
                await database.add_chat_message(
                    guild_id=guild_id,
                    channel_id=channel_id,
                    message_id=f"assistant-{assistant_message_id or time.time_ns()}",
                    speaker_id="",
                    speaker_name=speaker_name,
                    speaker_role=persona,
                    content=assistant_text,
                    has_media=bool(sent_sticker),
                    created_at=time.time(),
                )
            except Exception as exc:
                logger.debug("Assistant chat flow record failed: %s", exc)

        if sent_text or sent_sticker:
            self._gate.note_reply(channel_id, now)
        else:
            # Reaction-only participation: acknowledge but keep the hot window off.
            self._gate.note_silent(channel_id, now)
        logger.info(
            "💬 %s batch #%s: %s",
            character,
            channel_id,
            (" ".join(bubbles) or "[sticker/reaction]")[:60],
        )

    @staticmethod
    def _split_bubbles(
        text: str,
        max_len: int = 40,
        max_bubbles: int = MAX_BUBBLES,
    ) -> list[str]:
        """Split a reply into short 'chat bubbles' like a real member typing."""
        return split_bubbles(
            text, max_len=max_len, max_bubbles=max_bubbles
        )

    # ═════════════════════════════════════════════════════════════
    # Message Handler
    # ═════════════════════════════════════════════════════════════

    async def on_message(self, message: discord.Message):
        if message.author == self.user or message.author.bot:
            return

        guild_id = (
            str(message.guild.id) if message.guild else str(message.author.id)
        )
        channel_id = str(message.channel.id)
        await self._record_human_message(message, guild_id, channel_id)
        if STEAL_STICKER_ENABLED and (
            getattr(message, "attachments", None)
            or getattr(message, "stickers", None)
            or getattr(message, "embeds", None)
            or getattr(message, "message_snapshots", None)
            or preprocess.GUILD_EMOJI_RE.search(message.content or "")
        ):
            asyncio.create_task(
                self._steal_message_media(message, guild_id)
            )

        content = message.content or ""
        info = self._message_trigger(message, content)
        state = self._runtime_state()

        if state == "ALL_SLEEP":
            if info.should_process:
                try:
                    await message.channel.send(SLEEP_REPLY)
                except Exception as exc:
                    logger.debug("Sleep reply failed: %s", exc)
            return

        metadata = self._metadata_for(info)
        if state == "LOADING":
            if not info.strong:
                return
            self._loading_cache.purge_expired()
            self._loading_cache.add(channel_id, message, metadata)
            if channel_id not in self._loading_reply_sent:
                self._loading_reply_sent.add(channel_id)
                try:
                    await message.channel.send(LOADING_REPLY)
                except Exception as exc:
                    logger.debug("Loading reply failed: %s", exc)
            return

        if not info.should_process and not self._interject_possible():
            return

        # Debounce: do not answer per message; wait for the burst to settle.
        self._debounce.submit(channel_id, message, metadata=metadata)


# ═══════════════════════════════════════════════════════════════════
# Entry Point
# ═══════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    run_startup_check()
    bot = VrSuiteBot()
    bot.run(DISCORD_TOKEN)

"""
Webhook Identity Engine (Webhook 身份拟态引擎).

To dodge Discord's severe rate limits on renaming / re-avataring the bot
itself, every character's messages are forged through a per-guild channel
Webhook that carries the character's name + avatar.

Responsibilities:
  - Lazily find-or-create one webhook per (guild, character) and cache it
    in data/webhooks.json (keyed by guild_id → {character: webhook_id}).
  - send_as(character, ...) posts a message with the character's name +
    avatar through the webhook, so replies "become" whichever girl is awake.

Webhook creation requires manage_webhooks permission; the bot degrades
gracefully to sending as the bot itself if it lacks permission.
"""

import os
import json
from typing import Optional

import discord

from config import logger, WEBHOOK_IDENTITY, WEBHOOKS_FILE, PROJECT_ROOT


def _display_name(user) -> str:
    """Best-effort readable name for a Discord user/webhook author."""
    if user is None:
        return "某人"
    return (
        getattr(user, "display_name", None)
        or getattr(user, "global_name", None)
        or getattr(user, "name", None)
        or "某人"
    )


def build_quote_prefix(message, max_chars: int = 20) -> str:
    """
    Build the Discord markdown quote block used as a webhook-native reply
    substitute: ``> @name first 20 chars...\\n``.

    Discord incoming webhooks cannot use ``message_reference``, so the
    output engine prepends this block to the first bubble instead. Newlines
    are collapsed and empty content degrades to a name-only quote.
    """
    if message is None:
        return ""
    name = _display_name(getattr(message, "author", None))
    content = (getattr(message, "content", "") or "").strip()
    content = " ".join(content.split())
    if not content:
        return f"> @{name}\n"
    snippet = content[:max_chars]
    if len(content) > max_chars:
        snippet += "..."
    return f"> @{name} {snippet}\n"


def is_own_webhook_message(message) -> bool:
    """True when ``message`` was posted by one of our cached webhooks."""
    webhook_id = getattr(message, "webhook_id", None)
    if webhook_id is None:
        return False
    cache = _load_webhooks()
    target = str(webhook_id)
    for guild_cache in cache.values():
        if isinstance(guild_cache, dict) and target in guild_cache.values():
            return True
    return False


# ── Webhook cache persistence ───────────────────────────────────────

def _load_webhooks() -> dict:
    """Load {guild_id: {character: webhook_id}} from disk."""
    try:
        if os.path.exists(WEBHOOKS_FILE):
            with open(WEBHOOKS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
    except (json.JSONDecodeError, OSError) as exc:
        logger.error("Failed to read webhook cache: %s", exc)
    return {}


def _save_webhooks(data: dict) -> None:
    os.makedirs(os.path.dirname(WEBHOOKS_FILE), exist_ok=True)
    tmp = WEBHOOKS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, WEBHOOKS_FILE)


# ── Webhook lookup / creation ───────────────────────────────────────

async def _get_or_create_webhook(
    channel: discord.TextChannel,
    character: str,
) -> Optional[discord.Webhook]:
    """
    Return a cached webhook for (channel.guild, character), or create one.

    The webhook name/avatar are pulled from WEBHOOK_IDENTITY[character].
    """
    guild_id = str(channel.guild.id)
    cache = _load_webhooks()
    char_cache = cache.setdefault(guild_id, {})

    identity = WEBHOOK_IDENTITY.get(character, {})
    name = identity.get("name", "少女")[:80]
    avatar_url = identity.get("avatar_url") or None

    # 1. Reuse an existing webhook on THIS channel — prefer the cached id,
    #    fall back to our character's name (self-heals a lost/stale cache
    #    file without creating duplicate webhooks).
    #    NOTE: discord.py 2.7 lists webhooks via TextChannel.webhooks();
    #    there is NO Guild.fetch_webhook(id) — it raised AttributeError.
    cached_id = char_cache.get(character)
    try:
        whs = await channel.webhooks()
        wh = discord.utils.get(whs, id=int(cached_id)) if cached_id else None
        if wh is None:
            wh = discord.utils.get(whs, name=name)
        if wh is not None:
            if str(wh.id) != cached_id:
                char_cache[character] = str(wh.id)
                _save_webhooks(cache)
            return wh
    except (discord.HTTPException, discord.Forbidden, TypeError, ValueError) as exc:
        logger.warning("Webhook listing failed in #%s (%s): %s — will create",
                       channel.name, guild_id, exc)

    # 2. Create a fresh webhook on this channel
    avatar_bytes = await _fetch_avatar_bytes(avatar_url) if avatar_url else None

    try:
        wh = await channel.create_webhook(name=name, avatar=avatar_bytes)
    except (discord.Forbidden, discord.HTTPException) as exc:
        logger.warning("Webhook create failed in #%s (%s): %s", channel.name, guild_id, exc)
        return None

    char_cache[character] = str(wh.id)
    _save_webhooks(cache)
    logger.info("🪄 Created webhook '%s' in guild %s", name, guild_id)
    return wh


async def _fetch_avatar_bytes(url_or_path: str) -> Optional[bytes]:
    """
    Load an avatar image into bytes for use as a webhook avatar.

    discord.py's create_webhook accepts a bytes payload for the avatar,
    not a URL — so we load it ourselves. Two sources are supported:

      - http(s)://…   remote image, downloaded with httpx
      - anything else local file path (relative paths resolve against
                      the project root, e.g. "resource/qwen.png" which
                      ships inside the Docker image)

    Returns None on any failure (the webhook then uses Discord's
    default avatar).
    """
    source = (url_or_path or "").strip()
    if not source:
        return None

    if source.lower().startswith(("http://", "https://")):
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(source)
                if resp.status_code == 200 and resp.content:
                    if len(resp.content) <= 1024 * 1024:  # 1 MB
                        return resp.content
                    logger.warning("Avatar too large (%d bytes) — skipped", len(resp.content))
                else:
                    logger.warning("Avatar download got HTTP %s — skipped", resp.status_code)
        except Exception as exc:
            logger.warning("Avatar download failed (%s): %s", source, exc)
        return None

    # Local file path
    path = source if os.path.isabs(source) else os.path.join(PROJECT_ROOT, source)
    try:
        if os.path.isfile(path):
            size = os.path.getsize(path)
            if size > 1024 * 1024:
                logger.warning("Avatar file too large (%d bytes) — skipped", size)
                return None
            with open(path, "rb") as f:
                return f.read()
        logger.warning("Avatar file not found (%s) — using default", path)
    except OSError as exc:
        logger.warning("Avatar file read failed (%s): %s", path, exc)
    return None


async def send_as(
    channel: discord.TextChannel,
    character: str,
    content: str,
    *,
    embed: Optional[discord.Embed] = None,
    reference: Optional[discord.Message] = None,
    files: Optional[list] = None,
    quote_message: Optional[discord.Message] = None,
) -> Optional[discord.Message]:
    """
    Send a message AS the given character (name + avatar via webhook).

    reference : discord.Message | None
        Native reply/quote — supported ONLY on the bot-identity fallback
        path. Discord incoming webhooks CANNOT create reply/quote messages
        (discord.py 2.7.1's Webhook.send has no `reference`; the capability
        is an open request, discord-api-docs#3282). On the webhook path we
        simply post in-channel — her bubble naturally lands right under the
        message that woke her, which reads as a reply in practice.

    files : list[discord.File] | None
        Image attachments (e.g. a [sticker:tag] meme) — webhooks support these.

    allowed_mentions is always muted so reply text never pings anyone by
    accident. Degrades to the bot's own identity if webhooks are unavailable.
    """
    if quote_message is not None:
        content = build_quote_prefix(quote_message) + content

    silent_mentions = discord.AllowedMentions(
        everyone=False, users=False, roles=False, replied_user=False
    )
    wh = await _get_or_create_webhook(channel, character)
    if wh is None:
        # Fallback: send as the bot itself (this path CAN quote natively).
        return await channel.send(content=content, embed=embed,
                                  reference=reference, files=files,
                                  allowed_mentions=silent_mentions)

    kwargs = {"content": content, "wait": True,
              "allowed_mentions": silent_mentions}
    if embed is not None:
        kwargs["embed"] = embed
    if files:
        kwargs["files"] = files
    try:
        return await wh.send(**kwargs)
    except discord.HTTPException as exc:
        logger.warning("Webhook send failed: %s — falling back to bot message", exc)
        return await channel.send(content=content, embed=embed,
                                  reference=reference, files=files,
                                  allowed_mentions=silent_mentions)

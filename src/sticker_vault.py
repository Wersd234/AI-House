"""
Local sticker vault with two pools and vision-aware tagging.

  public steal pool  — automatically collected from group images
  persona pool       — curated images for one persona

Every image is deduplicated by MD5 and an 8x8 perceptual hash before it is
written to disk and the ``stickers`` table. New images enter
``pending_tag``; a vision-capable on-duty persona can later drain that
queue during idle time and attach a description + emotion tags.

The vault never calls the model for a non-vision persona. It only exposes
the pending queue; the dreaming/idle worker decides when a vision-capable
persona may process it.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import mimetypes
import os
import time
from typing import Any, Awaitable, Callable, Optional, Sequence

import httpx
from PIL import Image, UnidentifiedImageError

from config import (
    STICKER_DIR, STICKER_MAX, STICKER_ROSTER_SIZE,
    STICKER_COOLDOWN_SEC, STICKER_PENDING_BATCH_SIZE,
    STICKER_PHASH_MAX_DISTANCE, STICKER_MAX_FILE_BYTES,
)
from db import Database, database, persona_key
from vram_scheduler import InferencePreempted

logger = logging.getLogger("vrsuite.stickers")

_EXT_BY_TYPE = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}


def _content_type(data: bytes, content_type: str = "") -> str:
    ctype = (content_type or "").lower().split(";")[0].strip()
    if ctype.startswith("image/"):
        return ctype
    try:
        with Image.open(io.BytesIO(data)) as image:
            fmt = (image.format or "").lower()
    except (UnidentifiedImageError, OSError):
        return ""
    return {
        "png": "image/png",
        "jpeg": "image/jpeg",
        "jpg": "image/jpeg",
        "gif": "image/gif",
        "webp": "image/webp",
    }.get(fmt, "")


def _extension(data: bytes, content_type: str = "") -> Optional[str]:
    ctype = _content_type(data, content_type)
    return _EXT_BY_TYPE.get(ctype)


def perceptual_hash(data: bytes) -> str:
    """Return a 64-bit average-hash as 16 hex chars, or '' on failure."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            image = image.convert("L").resize(
                (8, 8), Image.Resampling.LANCZOS
            )
            pixels = list(image.tobytes())
    except (UnidentifiedImageError, OSError):
        return ""
    average = sum(pixels) / max(1, len(pixels))
    bits = 0
    for pixel in pixels:
        bits = (bits << 1) | (1 if pixel >= average else 0)
    return f"{bits:016x}"


def _phash_distance(left: str, right: str) -> int:
    try:
        return (int(left, 16) ^ int(right, 16)).bit_count()
    except (TypeError, ValueError):
        return 64


class StickerVault:
    def __init__(
        self,
        db: Optional[Database] = None,
        *,
        sticker_dir: Optional[str] = None,
    ) -> None:
        self.db = db or database
        self.sticker_dir = sticker_dir or STICKER_DIR

    # ── File helpers ────────────────────────────────────────────

    @staticmethod
    def _write_file(path: str, data: bytes) -> None:
        tmp = path + ".tmp"
        with open(tmp, "wb") as handle:
            handle.write(data)
        os.replace(tmp, path)

    @staticmethod
    def _read_file(path: str) -> bytes:
        with open(path, "rb") as handle:
            return handle.read()

    def path_for(self, row: dict) -> Optional[str]:
        file_name = row.get("file")
        if not file_name:
            return None
        path = os.path.join(self.sticker_dir, file_name)
        return path if os.path.isfile(path) else None

    # ── Collection ──────────────────────────────────────────────

    async def collect_bytes(
        self,
        guild_id: str,
        data: bytes,
        content_type: str = "",
        *,
        pool: str = "public",
        persona: str = "",
        name: str = "",
        source: str = "",
        description: str = "",
        emotion_tags: Optional[Sequence[str]] = None,
    ) -> Optional[dict]:
        if not data or len(data) > STICKER_MAX_FILE_BYTES:
            return None
        extension = _extension(data, content_type)
        if not extension:
            return None
        if pool not in ("public", "persona"):
            return None
        persona = persona_key(persona) or ""
        if pool == "persona" and not persona:
            return None
        if pool == "public":
            persona = ""

        digest = hashlib.md5(data).hexdigest()
        existing = await self.db.get_sticker_by_hash(
            guild_id, digest, pool, persona
        )
        if existing is not None:
            if description and existing.get("status") != "ready":
                await self.db.update_sticker_tags(
                    guild_id, digest, pool, persona,
                    description=description,
                    emotion_tags=list(emotion_tags or []),
                    status="ready",
                )
                existing = await self.db.get_sticker_by_hash(
                    guild_id, digest, pool, persona
                )
            return existing

        phash = perceptual_hash(data)
        if phash:
            candidate = await self.db.find_sticker_by_phash(
                guild_id, phash, pool, persona,
                max_distance=STICKER_PHASH_MAX_DISTANCE,
            )
            if candidate is not None:
                # Exact same content already has a row, or a near duplicate
                # exists in this scope; reuse it instead of growing the vault.
                return candidate

        counts = await self.db.sticker_count(guild_id, persona)
        if sum(counts.values()) >= STICKER_MAX:
            logger.info("Sticker vault full (%d) for guild %s",
                        STICKER_MAX, guild_id)
            return None

        os.makedirs(self.sticker_dir, exist_ok=True)
        file_name = digest + extension
        path = os.path.join(self.sticker_dir, file_name)
        await asyncio.to_thread(self._write_file, path, data)

        tags = list(emotion_tags or [])
        status = "ready" if description or tags else "pending_tag"
        record = await self.db.upsert_sticker(
            guild_id,
            digest,
            file_name,
            perceptual_hash=phash,
            pool=pool,
            persona=persona,
            tag=f"st{digest[:10]}",
            name=(name or "")[:80],
            description=description.strip()[:240],
            emotion_tags=tags,
            status=status,
            source=source[:240],
        )
        logger.info(
            "Sticker collected: guild=%s pool=%s persona=%s tag=%s status=%s",
            guild_id, pool, persona or "-", record["tag"], status,
        )
        return record

    async def collect_url(
        self,
        guild_id: str,
        url: str,
        *,
        pool: str = "public",
        persona: str = "",
        name: str = "",
        description: str = "",
        emotion_tags: Optional[Sequence[str]] = None,
    ) -> Optional[dict]:
        if not url or not url.lower().startswith(("http://", "https://")):
            return None
        try:
            async with httpx.AsyncClient(
                timeout=10, follow_redirects=True
            ) as client:
                response = await client.get(url)
            ctype = response.headers.get("content-type", "").split(";")[0].strip()
            if response.status_code != 200:
                return None
            if not ctype.startswith("image/"):
                return None
            if len(response.content) > STICKER_MAX_FILE_BYTES:
                return None
            return await self.collect_bytes(
                guild_id,
                response.content,
                ctype,
                pool=pool,
                persona=persona,
                name=name or url.rsplit("/", 1)[-1][:80],
                source=url,
                description=description,
                emotion_tags=emotion_tags,
            )
        except Exception as exc:
            logger.debug("Sticker URL collection failed (%s): %s", url, exc)
            return None

    # ── Selection / roster ──────────────────────────────────────

    async def roster(
        self,
        guild_id: str,
        persona: str,
        *,
        limit: Optional[int] = None,
    ) -> str:
        now = time.time()
        rows = await self.db.list_stickers(
            guild_id, persona_key(persona) or "",
            status="ready",
            limit=limit or STICKER_ROSTER_SIZE,
        )
        rows = [
            row for row in rows
            if now - float(row.get("last_used_at") or 0.0)
            >= STICKER_COOLDOWN_SEC
        ]
        parts: list[str] = []
        seen: set[str] = set()
        for row in rows:
            tag = row["tag"]
            if tag in seen:
                continue
            seen.add(tag)
            description = (row.get("description") or "").strip()
            emotion = ", ".join(row.get("emotion_tags") or [])
            if description:
                parts.append(f"[sticker:{tag}] {description}")
            elif emotion:
                parts.append(f"[sticker:{tag}] {emotion}")
            else:
                parts.append(f"[sticker:{tag}]")
        return ", ".join(parts)

    async def known_tags(
        self, guild_id: str, persona: str
    ) -> set[str]:
        rows = await self.db.list_stickers(
            guild_id, persona_key(persona) or "", status="ready",
            limit=200,
        )
        return {row["tag"] for row in rows}

    @staticmethod
    def _score_intent(intent: str, row: dict) -> float:
        lowered = intent.lower()
        haystack = " ".join(
            str(row.get(key) or "")
            for key in ("tag", "name", "description")
        )
        haystack += " " + " ".join(row.get("emotion_tags") or [])
        haystack = haystack.lower()
        if lowered and lowered in haystack:
            return 10.0
        intent_chars = set(lowered)
        if not intent_chars:
            return 0.0
        hay_chars = set(haystack)
        return len(intent_chars & hay_chars) / len(intent_chars)

    async def select_for_intent(
        self,
        guild_id: str,
        persona: str,
        intent: str,
        *,
        now: Optional[float] = None,
    ) -> Optional[dict]:
        if not intent:
            return None
        now = time.time() if now is None else now
        rows = await self.db.list_stickers(
            guild_id, persona_key(persona) or "", status="ready",
            limit=200,
        )
        eligible = [
            row for row in rows
            if now - float(row.get("last_used_at") or 0.0)
            >= STICKER_COOLDOWN_SEC
        ]
        ranked = sorted(
            eligible,
            key=lambda row: self._score_intent(intent, row),
            reverse=True,
        )
        if not ranked:
            return None
        top = ranked[0]
        return top if self._score_intent(intent, top) >= 0.4 else None

    async def select_tag(
        self,
        guild_id: str,
        persona: str,
        tag: str,
        *,
        now: Optional[float] = None,
    ) -> Optional[dict]:
        now = time.time() if now is None else now
        row = await self.db.get_sticker_by_tag(
            guild_id, tag, persona_key(persona) or "",
        )
        if row is None:
            return None
        last_used = float(row.get("last_used_at") or 0.0)
        if now - last_used < STICKER_COOLDOWN_SEC:
            return None
        return row

    async def mark_used(self, row: dict) -> None:
        if row and row.get("id") is not None:
            await self.db.mark_sticker_used(int(row["id"]))

    # ── Vision-aware pending queue ──────────────────────────────

    async def drain_pending(
        self,
        guild_id: str,
        persona: str,
        *,
        vision_capable: bool,
        llm_call: Optional[
            Callable[[bytes, str, dict], Awaitable[Optional[dict]]]
        ] = None,
        limit: Optional[int] = None,
    ) -> int:
        """
        Tag pending images only when the current persona can see.

        A non-vision persona leaves every row in ``pending_tag``. The
        caller runs this only during idle time; ``llm_call`` is expected to
        use the BACKGROUND scheduler priority.
        """
        if not vision_capable or llm_call is None:
            return 0
        persona_key_value = persona_key(persona) or ""
        rows = await self.db.list_stickers(
            guild_id, persona_key_value,
            status="pending_tag",
            limit=limit or STICKER_PENDING_BATCH_SIZE,
        )
        tagged = 0
        for row in rows:
            path = self.path_for(row)
            if path is None:
                continue
            try:
                data = await asyncio.to_thread(self._read_file, path)
            except OSError as exc:
                logger.warning("Sticker pending read failed (%s): %s",
                               path, exc)
                continue
            content_type = (
                mimetypes.guess_type(path)[0]
                or "image/png"
            )
            try:
                result = await llm_call(data, str(content_type), row)
            except InferencePreempted:
                # The chat turn won the GPU; leave this row pending.
                raise
            except Exception as exc:
                logger.debug(
                    "Sticker tag call interrupted (%s): %s",
                    row.get("tag"), exc,
                )
                break
            if not isinstance(result, dict):
                continue
            description = str(result.get("description") or "").strip()
            tags = result.get("emotion_tags")
            if not isinstance(tags, list):
                tags = []
            tags = [str(tag).strip() for tag in tags if str(tag).strip()]
            if not description and not tags:
                continue
            await self.db.update_sticker_tags(
                guild_id,
                row["hash"],
                row["pool"],
                row["persona"],
                description=description[:240],
                emotion_tags=tags[:8],
                status="ready",
            )
            tagged += 1
        return tagged


sticker_vault = StickerVault()

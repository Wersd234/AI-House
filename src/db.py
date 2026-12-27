"""
Async SQLite storage layer for Phase 2.

Two layers of state live here:

  Public base (shared by every persona)
    chat_messages       rolling channel transcript with real speaker labels
    user_profiles       public member profiles / tags
    jargon_dict         candidate -> jargon / rejected vocabulary
    guild_shared_memory legacy data/memory.json migration target

  Persona sandboxes (strictly isolated)
    persona_memories    long-term memory + private impressions/affinity
    persona_expressions filtered expression samples

The DB also owns the sticker vault metadata (public steal pool + persona
pool). Sticker files themselves live on disk under STICKER_DIR.

No module imports MaiBot-main. The schema and stage names are our own
adaptation of the ideas in MaiBot's learner/emoji systems.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any, Iterable, Optional, Sequence

import aiosqlite

from config import (
    DB_FILE, MEMORY_FILE, STICKER_DIR, STICKER_MANIFEST,
    PERSONA_KEYS, PERSONA_KEY_BY_CHARACTER,
    PERSONA_EXPRESSION_FORBIDDEN,
)

logger = logging.getLogger("vrsuite.db")

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    speaker_id TEXT NOT NULL DEFAULT '',
    speaker_name TEXT NOT NULL DEFAULT '',
    speaker_role TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    has_media INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    UNIQUE(guild_id, channel_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_chat_messages_channel_time
    ON chat_messages(guild_id, channel_id, created_at);
CREATE INDEX IF NOT EXISTS idx_chat_messages_time
    ON chat_messages(created_at);

CREATE TABLE IF NOT EXISTS user_profiles (
    guild_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    profile TEXT NOT NULL DEFAULT '',
    tags TEXT NOT NULL DEFAULT '[]',
    updated_at REAL NOT NULL,
    PRIMARY KEY(guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS jargon_dict (
    guild_id TEXT NOT NULL,
    term TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'candidate'
        CHECK(status IN ('candidate', 'jargon', 'rejected')),
    meaning TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 0.0,
    evidence_count INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY(guild_id, term)
);

CREATE TABLE IF NOT EXISTS persona_memories (
    guild_id TEXT NOT NULL,
    persona TEXT NOT NULL CHECK(persona IN ('qwen', 'deepseek', 'glm')),
    scope TEXT NOT NULL CHECK(scope IN ('guild', 'channel', 'user')),
    subject_id TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    affinity REAL,
    updated_at REAL NOT NULL,
    PRIMARY KEY(guild_id, persona, scope, subject_id)
);

CREATE TABLE IF NOT EXISTS persona_expressions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id TEXT NOT NULL,
    persona TEXT NOT NULL CHECK(persona IN ('qwen', 'deepseek', 'glm')),
    expression TEXT NOT NULL,
    situation TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    UNIQUE(guild_id, persona, expression)
);

CREATE TABLE IF NOT EXISTS guild_shared_memory (
    guild_id TEXT PRIMARY KEY,
    content TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS dream_cursors (
    guild_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    persona TEXT NOT NULL CHECK(persona IN ('qwen', 'deepseek', 'glm')),
    last_message_id INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    PRIMARY KEY(guild_id, channel_id, persona)
);

CREATE TABLE IF NOT EXISTS villa_schedule (
    schedule_date TEXT PRIMARY KEY,
    source TEXT NOT NULL DEFAULT 'fallback'
        CHECK(source IN ('llm', 'fallback')),
    schedule_json TEXT NOT NULL,
    generated_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS stickers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id TEXT NOT NULL,
    hash TEXT NOT NULL,
    perceptual_hash TEXT NOT NULL DEFAULT '',
    file TEXT NOT NULL,
    pool TEXT NOT NULL DEFAULT 'public'
        CHECK(pool IN ('public', 'persona')),
    persona TEXT NOT NULL DEFAULT ''
        CHECK(persona = '' OR persona IN ('qwen', 'deepseek', 'glm')),
    tag TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    emotion_tags TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'pending_tag'
        CHECK(status IN ('pending_tag', 'ready', 'rejected')),
    source TEXT NOT NULL DEFAULT '',
    uses INTEGER NOT NULL DEFAULT 0,
    last_used_at REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(guild_id, hash, pool, persona)
);
CREATE INDEX IF NOT EXISTS idx_stickers_guild_tag
    ON stickers(guild_id, tag);
CREATE INDEX IF NOT EXISTS idx_stickers_status
    ON stickers(status);
"""

JARGON_STATUSES = ("candidate", "jargon", "rejected")
STICKER_STATUSES = ("pending_tag", "ready", "rejected")


def persona_key(character: str) -> Optional[str]:
    """Map a character key (QWEN) or persona key (qwen) to a persona key."""
    if not character:
        return None
    mapped = PERSONA_KEY_BY_CHARACTER.get(character.upper())
    if mapped is not None:
        return mapped
    lowered = character.lower()
    return lowered if lowered in PERSONA_KEYS else None


def _json_list(value: Any) -> list:
    if isinstance(value, list):
        return value
    if not value:
        return []
    try:
        parsed = json.loads(value)
        return parsed if isinstance(parsed, list) else []
    except (TypeError, json.JSONDecodeError):
        return []


def _row_to_dict(row: Optional[aiosqlite.Row]) -> Optional[dict]:
    if row is None:
        return None
    data = dict(row)
    if "tags" in data:
        data["tags"] = _json_list(data["tags"])
    if "emotion_tags" in data:
        data["emotion_tags"] = _json_list(data["emotion_tags"])
    if "schedule_json" in data:
        try:
            data["schedule"] = json.loads(data["schedule_json"])
        except (TypeError, json.JSONDecodeError):
            data["schedule"] = None
    return data


class Database:
    """Single-connection async SQLite repository."""

    def __init__(
        self,
        path: Optional[str] = None,
        *,
        legacy_memory_file: Optional[str] = None,
        legacy_sticker_manifest: Optional[str] = None,
        sticker_dir: Optional[str] = None,
    ) -> None:
        self.path = str(path or DB_FILE)
        self.legacy_memory_file = str(
            legacy_memory_file if legacy_memory_file is not None else MEMORY_FILE
        )
        self.legacy_sticker_manifest = str(
            legacy_sticker_manifest
            if legacy_sticker_manifest is not None else STICKER_MANIFEST
        )
        self.sticker_dir = str(sticker_dir or STICKER_DIR)
        self._conn: Optional[aiosqlite.Connection] = None
        self._lock = asyncio.Lock()
        self._init_lock = asyncio.Lock()
        self._initialized = False

    # ── Lifecycle ───────────────────────────────────────────────

    async def initialize(self) -> None:
        async with self._init_lock:
            if self._initialized:
                return
            parent = os.path.dirname(os.path.abspath(self.path))
            os.makedirs(parent, exist_ok=True)
            self._conn = await aiosqlite.connect(self.path)
            self._conn.row_factory = aiosqlite.Row
            await self._conn.execute("PRAGMA journal_mode=WAL")
            await self._conn.execute("PRAGMA foreign_keys=ON")
            await self._conn.executescript(SCHEMA)
            await self._conn.commit()
            await self._migrate_legacy_memory()
            await self._migrate_legacy_stickers()
            await self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            await self._conn.commit()
            self._initialized = True

    async def ensure_initialized(self) -> None:
        if not self._initialized:
            await self.initialize()

    async def close(self) -> None:
        async with self._init_lock:
            if self._conn is not None:
                await self._conn.close()
            self._conn = None
            self._initialized = False

    # ── Internal SQL helpers ────────────────────────────────────

    async def _fetchone(self, sql: str, params: Sequence[Any] = ()):
        await self.ensure_initialized()
        async with self._lock:
            cursor = await self._conn.execute(sql, params)
            row = await cursor.fetchone()
            await cursor.close()
            return _row_to_dict(row)

    async def _fetchall(self, sql: str, params: Sequence[Any] = ()):
        await self.ensure_initialized()
        async with self._lock:
            cursor = await self._conn.execute(sql, params)
            rows = await cursor.fetchall()
            await cursor.close()
            return [_row_to_dict(row) for row in rows]

    async def _execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        await self.ensure_initialized()
        async with self._lock:
            cursor = await self._conn.execute(sql, params)
            await self._conn.commit()
            rowcount = cursor.rowcount
            await cursor.close()
            return rowcount

    async def _meta(self, key: str) -> Optional[str]:
        row = await self._fetchone("SELECT value FROM meta WHERE key = ?", (key,))
        return row["value"] if row else None

    async def _set_meta(self, key: str, value: str) -> None:
        await self._execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
            (key, value),
        )

    # ── Legacy migration ────────────────────────────────────────

    async def _migrate_legacy_memory(self) -> None:
        """Migrate data/memory.json ({guild_id: text}) exactly once."""
        if not self.legacy_memory_file or not os.path.isfile(self.legacy_memory_file):
            return
        try:
            with open(self.legacy_memory_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                logger.warning("Legacy memory file is not a dict: %s",
                               self.legacy_memory_file)
                return
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Legacy memory migration failed to read %s: %s",
                           self.legacy_memory_file, exc)
            return

        now = time.time()
        for guild_id, text in data.items():
            if not isinstance(text, str) or not text.strip():
                continue
            await self._conn.execute(
                "INSERT OR IGNORE INTO guild_shared_memory"
                "(guild_id, content, updated_at) VALUES(?, ?, ?)",
                (str(guild_id), text.strip(), now),
            )
        await self._conn.execute(
            "INSERT OR REPLACE INTO meta(key, value)"
            " VALUES('legacy_memory_migrated', ?)",
            (str(int(now)),),
        )
        await self._conn.commit()
        logger.info("Migrated legacy memory.json → guild_shared_memory")

    async def _migrate_legacy_stickers(self) -> None:
        """Migrate the old stickers.json manifest into the sticker table.

        Legacy stickers are global; they are inserted under guild_id='*'
        and are visible to every guild. Files remain in STICKER_DIR.
        """
        manifest = self.legacy_sticker_manifest
        if not manifest or not os.path.isfile(manifest):
            return
        try:
            with open(manifest, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Legacy sticker migration failed to read %s: %s",
                           manifest, exc)
            return

        now = time.time()
        for tag, entry in data.items():
            if not isinstance(entry, dict):
                continue
            file_name = str(entry.get("file") or f"{tag}.png")
            if not os.path.isfile(os.path.join(self.sticker_dir, file_name)):
                continue
            digest = str(entry.get("sha") or tag)
            description = str(entry.get("desc") or "")
            await self._conn.execute(
                "INSERT OR IGNORE INTO stickers("
                "guild_id, hash, perceptual_hash, file, pool, persona, tag,"
                " name, description, emotion_tags, status, source, uses,"
                " last_used_at, created_at, updated_at"
                ") VALUES('*', ?, '', ?, 'public', '', ?, ?, ?, ?, ?,"
                " 'legacy_manifest', ?, 0, ?, ?)",
                (
                    digest,
                    file_name,
                    tag,
                    str(entry.get("name") or ""),
                    description,
                    json.dumps([], ensure_ascii=False),
                    "ready" if description else "pending_tag",
                    int(entry.get("uses") or 0),
                    now,
                    now,
                ),
            )
        await self._conn.execute(
            "INSERT OR REPLACE INTO meta(key, value)"
            " VALUES('legacy_stickers_migrated', ?)",
            (str(int(now)),),
        )
        await self._conn.commit()
        logger.info("Migrated legacy stickers.json → stickers table")

    # ── Chat flow ───────────────────────────────────────────────

    async def add_chat_message(
        self,
        guild_id: str,
        channel_id: str,
        message_id: str,
        speaker_id: str = "",
        speaker_name: str = "",
        speaker_role: str = "",
        content: str = "",
        *,
        has_media: bool = False,
        created_at: Optional[float] = None,
    ) -> Optional[int]:
        await self.ensure_initialized()
        created_at = time.time() if created_at is None else created_at
        async with self._lock:
            await self._conn.execute(
                "INSERT INTO chat_messages("
                "guild_id, channel_id, message_id, speaker_id, speaker_name,"
                " speaker_role, content, has_media, created_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(guild_id, channel_id, message_id) DO UPDATE SET"
                " speaker_id=excluded.speaker_id,"
                " speaker_name=excluded.speaker_name,"
                " speaker_role=excluded.speaker_role,"
                " content=excluded.content,"
                " has_media=excluded.has_media,"
                " created_at=excluded.created_at",
                (
                    str(guild_id), str(channel_id), str(message_id),
                    str(speaker_id), str(speaker_name), str(speaker_role),
                    str(content), 1 if has_media else 0, float(created_at),
                ),
            )
            await self._conn.commit()
            cursor = await self._conn.execute(
                "SELECT id FROM chat_messages"
                " WHERE guild_id=? AND channel_id=? AND message_id=?",
                (str(guild_id), str(channel_id), str(message_id)),
            )
            row = await cursor.fetchone()
            await cursor.close()
            return int(row["id"]) if row else None

    async def recent_chat_messages(
        self, guild_id: str, channel_id: str, limit: int = 20
    ) -> list[dict]:
        return await self._fetchall(
            "SELECT * FROM chat_messages"
            " WHERE guild_id=? AND channel_id=?"
            " ORDER BY created_at DESC, id DESC LIMIT ?",
            (str(guild_id), str(channel_id), limit),
        )

    async def idle_channels(
        self,
        *,
        now: float,
        idle_sec: int,
        persona: str,
        lookback_sec: int,
        min_messages: int = 1,
        limit: int = 20,
    ) -> list[dict]:
        """Channels quiet for idle_sec where persona has participated."""
        lookback_start = now - max(lookback_sec, idle_sec)
        idle_cutoff = now - idle_sec
        return await self._fetchall(
            "SELECT c.guild_id, c.channel_id,"
            " MAX(c.created_at) AS last_at, COUNT(*) AS count"
            " FROM chat_messages c"
            " WHERE c.created_at >= ? AND (c.speaker_role='' OR c.speaker_role=?)"
            " GROUP BY c.guild_id, c.channel_id"
            " HAVING MAX(c.created_at) <= ? AND COUNT(*) >= ?"
            " AND EXISTS ("
            "   SELECT 1 FROM chat_messages p"
            "   WHERE p.guild_id=c.guild_id AND p.channel_id=c.channel_id"
            "     AND p.speaker_role=? AND p.created_at >= ?"
            " )"
            " ORDER BY last_at ASC LIMIT ?",
            (
                lookback_start, persona, idle_cutoff, min_messages,
                persona, lookback_start, limit,
            ),
        )

    async def has_recent_activity(
        self, now: float, window_sec: int, guild_id: Optional[str] = None
    ) -> bool:
        params: list[Any] = [now - window_sec]
        sql = "SELECT 1 FROM chat_messages WHERE created_at > ?"
        if guild_id is not None:
            sql += " AND guild_id=?"
            params.append(str(guild_id))
        sql += " LIMIT 1"
        row = await self._fetchone(sql, params)
        return row is not None

    async def fetch_dream_messages(
        self,
        guild_id: str,
        channel_id: str,
        persona: str,
        after_id: int = 0,
        limit: int = 12,
    ) -> list[dict]:
        """Messages the current persona may consolidate (human + her own)."""
        return await self._fetchall(
            "SELECT * FROM chat_messages"
            " WHERE guild_id=? AND channel_id=? AND id > ?"
            "   AND (speaker_role='' OR speaker_role=?)"
            " ORDER BY id ASC LIMIT ?",
            (str(guild_id), str(channel_id), after_id, persona, limit),
        )

    async def get_dream_cursor(
        self, guild_id: str, channel_id: str, persona: str
    ) -> int:
        row = await self._fetchone(
            "SELECT last_message_id FROM dream_cursors"
            " WHERE guild_id=? AND channel_id=? AND persona=?",
            (str(guild_id), str(channel_id), persona),
        )
        return int(row["last_message_id"]) if row else 0

    async def set_dream_cursor(
        self, guild_id: str, channel_id: str, persona: str,
        last_message_id: int,
    ) -> None:
        await self._execute(
            "INSERT INTO dream_cursors("
            "guild_id, channel_id, persona, last_message_id, updated_at"
            ") VALUES(?, ?, ?, ?, ?)"
            " ON CONFLICT(guild_id, channel_id, persona) DO UPDATE SET"
            " last_message_id=excluded.last_message_id,"
            " updated_at=excluded.updated_at",
            (str(guild_id), str(channel_id), persona,
             int(last_message_id), time.time()),
        )

    # ── Unified villa schedule ───────────────────────────────────

    async def get_schedule(self, schedule_date: str) -> Optional[dict]:
        return await self._fetchone(
            "SELECT * FROM villa_schedule WHERE schedule_date=?",
            (str(schedule_date),),
        )

    async def upsert_schedule(
        self,
        schedule_date: str,
        schedule: dict,
        *,
        source: str = "llm",
        generated_at: Optional[float] = None,
    ) -> None:
        source = source if source in ("llm", "fallback") else "fallback"
        generated_at = time.time() if generated_at is None else float(generated_at)
        now = time.time()
        await self._execute(
            "INSERT INTO villa_schedule("
            "schedule_date, source, schedule_json, generated_at, updated_at"
            ") VALUES(?, ?, ?, ?, ?)"
            " ON CONFLICT(schedule_date) DO UPDATE SET"
            " source=excluded.source,"
            " schedule_json=excluded.schedule_json,"
            " generated_at=excluded.generated_at,"
            " updated_at=excluded.updated_at",
            (
                str(schedule_date),
                source,
                json.dumps(schedule, ensure_ascii=False),
                generated_at,
                now,
            ),
        )

    # ── Public profiles ─────────────────────────────────────────

    async def upsert_user_profile(
        self,
        guild_id: str,
        user_id: str,
        *,
        display_name: str = "",
        profile: str = "",
        tags: Optional[Sequence[str]] = None,
    ) -> None:
        now = time.time()
        await self._execute(
            "INSERT INTO user_profiles("
            "guild_id, user_id, display_name, profile, tags, updated_at"
            ") VALUES(?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(guild_id, user_id) DO UPDATE SET"
            " display_name=CASE WHEN excluded.display_name != ''"
            "   THEN excluded.display_name ELSE user_profiles.display_name END,"
            " profile=CASE WHEN excluded.profile != ''"
            "   THEN excluded.profile ELSE user_profiles.profile END,"
            " tags=CASE WHEN excluded.tags != '[]'"
            "   THEN excluded.tags ELSE user_profiles.tags END,"
            " updated_at=excluded.updated_at",
            (
                str(guild_id), str(user_id), display_name.strip(),
                profile.strip(),
                json.dumps(list(tags or []), ensure_ascii=False),
                now,
            ),
        )

    async def get_user_profile(self, guild_id: str, user_id: str) -> Optional[dict]:
        return await self._fetchone(
            "SELECT * FROM user_profiles WHERE guild_id=? AND user_id=?",
            (str(guild_id), str(user_id)),
        )

    async def list_user_profiles(self, guild_id: str, limit: int = 50) -> list[dict]:
        return await self._fetchall(
            "SELECT * FROM user_profiles WHERE guild_id=?"
            " ORDER BY updated_at DESC LIMIT ?",
            (str(guild_id), limit),
        )

    # ── Public jargon dictionary ────────────────────────────────

    async def upsert_jargon(
        self,
        guild_id: str,
        term: str,
        *,
        status: str = "candidate",
        meaning: str = "",
        evidence: str = "",
        confidence: float = 0.0,
    ) -> Optional[dict]:
        term = term.strip()
        if not term:
            return None
        status = status.lower()
        if status not in JARGON_STATUSES:
            status = "candidate"
        await self.ensure_initialized()
        async with self._lock:
            cursor = await self._conn.execute(
                "SELECT * FROM jargon_dict WHERE guild_id=? AND term=?",
                (str(guild_id), term),
            )
            existing_row = await cursor.fetchone()
            await cursor.close()
            existing = dict(existing_row) if existing_row else None

            evidence_count = int(existing["evidence_count"]) if existing else 0
            if status == "candidate":
                evidence_count += 1
                if existing and existing["status"] == "jargon":
                    status = "jargon"
                elif evidence_count >= 2 and confidence >= 0.75:
                    status = "jargon"
            elif status == "jargon":
                evidence_count = max(evidence_count, 1)
            elif status == "rejected":
                evidence_count = max(evidence_count, 1)

            meaning = meaning.strip() or (
                existing["meaning"] if existing else ""
            )
            evidence = evidence.strip() or (
                existing["evidence"] if existing else ""
            )
            confidence = max(float(confidence), float(
                existing["confidence"] if existing else 0.0
            ))
            now = time.time()
            await self._conn.execute(
                "INSERT INTO jargon_dict("
                "guild_id, term, status, meaning, evidence, confidence,"
                " evidence_count, created_at, updated_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(guild_id, term) DO UPDATE SET"
                " status=excluded.status, meaning=excluded.meaning,"
                " evidence=excluded.evidence, confidence=excluded.confidence,"
                " evidence_count=excluded.evidence_count,"
                " updated_at=excluded.updated_at",
                (
                    str(guild_id), term, status, meaning, evidence,
                    confidence, evidence_count, now, now,
                ),
            )
            await self._conn.commit()
            cursor = await self._conn.execute(
                "SELECT * FROM jargon_dict WHERE guild_id=? AND term=?",
                (str(guild_id), term),
            )
            row = await cursor.fetchone()
            await cursor.close()
            return dict(row) if row else None

    async def list_jargon(
        self,
        guild_id: str,
        *,
        statuses: Optional[Iterable[str]] = None,
        limit: int = 100,
    ) -> list[dict]:
        params: list[Any] = [str(guild_id)]
        sql = "SELECT * FROM jargon_dict WHERE guild_id=?"
        if statuses:
            statuses = list(statuses)
            placeholders = ",".join("?" for _ in statuses)
            sql += f" AND status IN ({placeholders})"
            params.extend(statuses)
        sql += " ORDER BY confidence DESC, updated_at DESC LIMIT ?"
        params.append(limit)
        return await self._fetchall(sql, params)

    # ── Persona-scoped long-term memory ─────────────────────────

    async def upsert_persona_memory(
        self,
        guild_id: str,
        persona: str,
        scope: str,
        subject_id: str,
        content: str,
        *,
        affinity: Optional[float] = None,
    ) -> bool:
        persona = persona_key(persona)
        if persona is None or scope not in ("guild", "channel", "user"):
            return False
        if not content.strip() and affinity is None:
            return False
        await self._execute(
            "INSERT INTO persona_memories("
            "guild_id, persona, scope, subject_id, content, affinity, updated_at"
            ") VALUES(?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(guild_id, persona, scope, subject_id) DO UPDATE SET"
            " content=excluded.content,"
            " affinity=COALESCE(excluded.affinity, persona_memories.affinity),"
            " updated_at=excluded.updated_at",
            (
                str(guild_id), persona, scope, str(subject_id),
                content.strip(), affinity, time.time(),
            ),
        )
        return True

    async def get_persona_memory(
        self, guild_id: str, persona: str, scope: str, subject_id: str
    ) -> Optional[dict]:
        persona = persona_key(persona)
        if persona is None:
            return None
        return await self._fetchone(
            "SELECT * FROM persona_memories"
            " WHERE guild_id=? AND persona=? AND scope=? AND subject_id=?",
            (str(guild_id), persona, scope, str(subject_id)),
        )

    async def list_persona_memories(
        self, guild_id: str, persona: str,
        *, scope: Optional[str] = None,
    ) -> list[dict]:
        persona = persona_key(persona)
        if persona is None:
            return []
        params: list[Any] = [str(guild_id), persona]
        sql = "SELECT * FROM persona_memories WHERE guild_id=? AND persona=?"
        if scope is not None:
            sql += " AND scope=?"
            params.append(scope)
        sql += " ORDER BY updated_at DESC"
        return await self._fetchall(sql, params)

    # ── Persona expression samples ───────────────────────────────

    @staticmethod
    def expression_allowed(persona: str, expression: str) -> bool:
        persona = persona_key(persona) or persona
        lowered = (expression or "").lower()
        if not lowered.strip():
            return False
        forbidden = PERSONA_EXPRESSION_FORBIDDEN.get(persona, ())
        return not any(token.lower() in lowered for token in forbidden)

    async def upsert_persona_expression(
        self,
        guild_id: str,
        persona: str,
        expression: str,
        *,
        situation: str = "",
        source: str = "",
    ) -> bool:
        persona = persona_key(persona)
        if persona is None or not self.expression_allowed(persona, expression):
            return False
        await self._execute(
            "INSERT INTO persona_expressions("
            "guild_id, persona, expression, situation, source, created_at"
            ") VALUES(?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(guild_id, persona, expression) DO UPDATE SET"
            " situation=excluded.situation, source=excluded.source",
            (
                str(guild_id), persona, expression.strip(),
                situation.strip(), source.strip(), time.time(),
            ),
        )
        return True

    async def list_persona_expressions(
        self, guild_id: str, persona: str, limit: int = 50
    ) -> list[dict]:
        persona = persona_key(persona)
        if persona is None:
            return []
        return await self._fetchall(
            "SELECT * FROM persona_expressions"
            " WHERE guild_id=? AND persona=?"
            " ORDER BY created_at DESC LIMIT ?",
            (str(guild_id), persona, limit),
        )

    # ── Legacy shared memory ─────────────────────────────────────

    async def get_shared_memory(self, guild_id: str) -> str:
        row = await self._fetchone(
            "SELECT content FROM guild_shared_memory WHERE guild_id=?",
            (str(guild_id),),
        )
        return row["content"] if row else ""

    async def upsert_shared_memory(self, guild_id: str, content: str) -> None:
        await self._execute(
            "INSERT INTO guild_shared_memory(guild_id, content, updated_at)"
            " VALUES(?, ?, ?)"
            " ON CONFLICT(guild_id) DO UPDATE SET"
            " content=excluded.content, updated_at=excluded.updated_at",
            (str(guild_id), content.strip(), time.time()),
        )

    # ── Sticker vault metadata ───────────────────────────────────

    @staticmethod
    def _sticker_scope_sql(include_global: bool = True) -> str:
        return (
            "(guild_id=? OR guild_id='*')"
            if include_global else "guild_id=?"
        )

    async def get_sticker_by_hash(
        self, guild_id: str, digest: str,
        pool: str = "public", persona: str = "",
    ) -> Optional[dict]:
        return await self._fetchone(
            "SELECT * FROM stickers"
            " WHERE guild_id=? AND hash=? AND pool=? AND persona=?",
            (str(guild_id), digest, pool, persona),
        )

    async def find_sticker_by_phash(
        self, guild_id: str, phash: str, pool: str, persona: str,
        max_distance: int = 4,
    ) -> Optional[dict]:
        """Find a near-duplicate image in the same pool/persona scope."""
        if not phash:
            return None
        candidates = await self.list_stickers(
            guild_id, persona, pool=pool, limit=200
        )
        target = int(phash, 16)
        for row in candidates:
            candidate = row.get("perceptual_hash")
            if not candidate:
                continue
            try:
                distance = (target ^ int(candidate, 16)).bit_count()
            except ValueError:
                continue
            if distance <= max_distance:
                return row
        return None

    async def upsert_sticker(
        self,
        guild_id: str,
        digest: str,
        file: str,
        *,
        perceptual_hash: str = "",
        pool: str = "public",
        persona: str = "",
        tag: str = "",
        name: str = "",
        description: str = "",
        emotion_tags: Optional[Sequence[str]] = None,
        status: str = "pending_tag",
        source: str = "",
    ) -> dict:
        if status not in STICKER_STATUSES:
            status = "pending_tag"
        now = time.time()
        tag = tag or f"st{digest[:10]}"
        await self._execute(
            "INSERT INTO stickers("
            "guild_id, hash, perceptual_hash, file, pool, persona, tag, name,"
            " description, emotion_tags, status, source, uses, last_used_at,"
            " created_at, updated_at"
            ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?)"
            " ON CONFLICT(guild_id, hash, pool, persona) DO UPDATE SET"
            " perceptual_hash=excluded.perceptual_hash,"
            " file=excluded.file, tag=excluded.tag, name=excluded.name,"
            " description=excluded.description,"
            " emotion_tags=excluded.emotion_tags,"
            " status=CASE WHEN stickers.status='ready' THEN 'ready'"
            "   ELSE excluded.status END,"
            " source=excluded.source, updated_at=excluded.updated_at",
            (
                str(guild_id), digest, perceptual_hash, file, pool,
                persona, tag, name, description,
                json.dumps(list(emotion_tags or []), ensure_ascii=False),
                status, source, now, now,
            ),
        )
        row = await self.get_sticker_by_hash(guild_id, digest, pool, persona)
        if row is None:
            raise RuntimeError("sticker upsert did not produce a row")
        return row

    async def update_sticker_tags(
        self, guild_id: str, digest: str, pool: str, persona: str,
        *, description: str, emotion_tags: Sequence[str],
        status: str = "ready",
    ) -> None:
        if status not in STICKER_STATUSES:
            status = "ready"
        await self._execute(
            "UPDATE stickers SET description=?, emotion_tags=?, status=?,"
            " updated_at=? WHERE guild_id=? AND hash=? AND pool=? AND persona=?",
            (
                description.strip(),
                json.dumps(list(emotion_tags), ensure_ascii=False),
                status,
                time.time(),
                str(guild_id), digest, pool, persona,
            ),
        )

    async def mark_sticker_used(self, sticker_id: int) -> None:
        now = time.time()
        await self._execute(
            "UPDATE stickers SET uses=uses+1, last_used_at=?, updated_at=?"
            " WHERE id=?",
            (now, now, int(sticker_id)),
        )

    async def get_sticker_by_tag(
        self, guild_id: str, tag: str, persona: str = "",
    ) -> Optional[dict]:
        return await self._fetchone(
            "SELECT * FROM stickers"
            " WHERE (guild_id=? OR guild_id='*') AND tag=?"
            "   AND status='ready'"
            "   AND (pool='public' OR (pool='persona' AND persona=?))"
            " ORDER BY CASE WHEN guild_id=? THEN 0 ELSE 1 END,"
            "          CASE WHEN pool='persona' THEN 0 ELSE 1 END,"
            "          id DESC LIMIT 1",
            (str(guild_id), tag, persona, str(guild_id)),
        )

    async def list_stickers(
        self,
        guild_id: str,
        persona: str = "",
        *,
        status: Optional[str] = None,
        pool: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> list[dict]:
        params: list[Any] = [str(guild_id), persona]
        sql = (
            "SELECT * FROM stickers"
            " WHERE (guild_id=? OR guild_id='*')"
            "   AND (pool='public' OR (pool='persona' AND persona=?))"
        )
        if status is not None:
            sql += " AND status=?"
            params.append(status)
        if pool is not None:
            sql += " AND pool=?"
            params.append(pool)
        sql += (
            " ORDER BY CASE WHEN guild_id=? THEN 0 ELSE 1 END,"
            "          CASE WHEN pool='persona' THEN 0 ELSE 1 END, id DESC"
        )
        params.append(str(guild_id))
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        return await self._fetchall(sql, params)

    async def pending_sticker_guilds(
        self, persona: str = "", limit: int = 20
    ) -> list[str]:
        rows = await self._fetchall(
            "SELECT DISTINCT guild_id FROM stickers"
            " WHERE status='pending_tag'"
            "   AND (pool='public' OR (pool='persona' AND persona=?))"
            " LIMIT ?",
            (persona, limit),
        )
        return [row["guild_id"] for row in rows]

    async def pending_sticker_count(
        self, guild_id: str, persona: str = ""
    ) -> int:
        row = await self._fetchone(
            "SELECT COUNT(*) AS count FROM stickers"
            " WHERE (guild_id=? OR guild_id='*') AND status='pending_tag'"
            "   AND (pool='public' OR (pool='persona' AND persona=?))",
            (str(guild_id), persona),
        )
        return int(row["count"]) if row else 0

    async def sticker_count(self, guild_id: str, persona: str = "") -> dict:
        rows = await self._fetchall(
            "SELECT status, COUNT(*) AS count FROM stickers"
            " WHERE (guild_id=? OR guild_id='*')"
            "   AND (pool='public' OR (pool='persona' AND persona=?))"
            " GROUP BY status",
            (str(guild_id), persona),
        )
        return {row["status"]: int(row["count"]) for row in rows}

    async def sticker_vault_summary(self, guild_id: str) -> list[dict]:
        """Aggregate sticker rows by pool/persona/status for the vault kanban."""
        return await self._fetchall(
            "SELECT pool, persona, status, COUNT(*) AS count FROM stickers"
            " WHERE (guild_id=? OR guild_id='*')"
            " GROUP BY pool, persona, status",
            (str(guild_id),),
        )


# Process-wide database used by the Discord bot and the sticker vault.
database = Database()

"""Phase 2 tests: async SQLite migration, persona isolation, dreaming, stickers."""

import asyncio
import io
import json

from PIL import Image

import config
from db import Database
from dreaming import DreamingEngine
from sticker_vault import StickerVault, perceptual_hash
from vram_scheduler import (
    InferencePreempted, InferencePriority, InferenceScheduler,
)


def make_png(color=(255, 0, 0), size=(16, 16)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, "PNG")
    return buffer.getvalue()


def new_db(tmp_path):
    return Database(
        str(tmp_path / "vrsuite.db"),
        legacy_memory_file="",
        legacy_sticker_manifest="",
        sticker_dir=str(tmp_path / "stickers"),
    )


def test_legacy_memory_json_is_migrated_once(tmp_path):
    legacy = tmp_path / "memory.json"
    legacy.write_text(
        json.dumps({"g1": "小明喜欢可乐"}, ensure_ascii=False),
        encoding="utf-8",
    )
    db = Database(
        str(tmp_path / "vrsuite.db"),
        legacy_memory_file=str(legacy),
        legacy_sticker_manifest="",
        sticker_dir=str(tmp_path / "stickers"),
    )

    async def scenario():
        await db.initialize()
        assert await db.get_shared_memory("g1") == "小明喜欢可乐"
        # Migration is idempotent and must not duplicate/overwrite newer data.
        await db.upsert_shared_memory("g1", "新的记忆")
        await db.close()
        await db.initialize()
        assert await db.get_shared_memory("g1") == "新的记忆"
        await db.close()

    asyncio.run(scenario())


def test_persona_memory_isolation_and_expression_filter(tmp_path):
    db = new_db(tmp_path)

    async def scenario():
        await db.initialize()
        await db.upsert_persona_memory(
            "g1", "qwen", "guild", "guild", "千问只记得折扇"
        )
        await db.upsert_persona_memory(
            "g1", "deepseek", "guild", "guild", "小鲸鱼只记得泳池"
        )
        await db.upsert_persona_memory(
            "g1", "glm", "guild", "guild", "清言只记得冰美式"
        )

        qwen = await db.get_persona_memory("g1", "qwen", "guild", "guild")
        whale = await db.get_persona_memory("g1", "deepseek", "guild", "guild")
        qingyan = await db.get_persona_memory("g1", "glm", "guild", "guild")
        assert qwen["content"] == "千问只记得折扇"
        assert whale["content"] == "小鲸鱼只记得泳池"
        assert qingyan["content"] == "清言只记得冰美式"

        # 小鲸鱼 / 清言 must never learn Qwen's exclusive voice.
        assert await db.upsert_persona_expression(
            "g1", "deepseek", "本小姐今天不想干活"
        ) is False
        assert await db.upsert_persona_expression(
            "g1", "glm", "本小姐今天不想干活"
        ) is False
        assert await db.upsert_persona_expression(
            "g1", "qwen", "本小姐今天不想干活"
        ) is True
        assert await db.upsert_persona_expression(
            "g1", "deepseek", "鲸鱼该有的丰满"
        ) is True

        # Public data is shared by every persona, private memories are not.
        await db.upsert_user_profile(
            "g1", "u1", display_name="小明", profile="爱喝可乐",
            tags=["程序员"],
        )
        await db.upsert_jargon(
            "g1", "ns", status="jargon", meaning="牛", confidence=0.9
        )
        await db.upsert_jargon(
            "g1", "xswl", status="candidate", meaning="笑死我了",
            confidence=0.8,
        )
        await db.upsert_jargon(
            "g1", "xswl", status="candidate", meaning="笑死我了",
            confidence=0.8,
        )
        assert (
            await db.get_user_profile("g1", "u1")
        )["tags"] == ["程序员"]
        jargon = await db.list_jargon("g1")
        assert {row["term"] for row in jargon} == {"ns", "xswl"}
        assert next(row for row in jargon if row["term"] == "xswl")[
            "status"
        ] == "jargon"
        await db.close()

    asyncio.run(scenario())


def test_legacy_sticker_manifest_is_migrated(tmp_path):
    sticker_dir = tmp_path / "stickers"
    sticker_dir.mkdir()
    (sticker_dir / "old.png").write_bytes(make_png((10, 20, 30)))
    manifest = tmp_path / "stickers.json"
    manifest.write_text(
        json.dumps(
            {
                "old": {
                    "file": "old.png",
                    "sha": "legacy-sha",
                    "name": "旧表情",
                    "uses": 2,
                    "desc": "旧的表情描述",
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    db = Database(
        str(tmp_path / "vrsuite.db"),
        legacy_memory_file="",
        legacy_sticker_manifest=str(manifest),
        sticker_dir=str(sticker_dir),
    )

    async def scenario():
        await db.initialize()
        row = await db.get_sticker_by_tag("*", "old", "")
        assert row is not None
        assert row["status"] == "ready"
        assert row["description"] == "旧的表情描述"
        assert row["uses"] == 2
        await db.close()

    asyncio.run(scenario())


def test_dreaming_skips_when_chat_active(tmp_path):
    db = new_db(tmp_path)
    calls = []

    async def fake_llm(prompt, lang):
        calls.append(prompt)
        return {}

    async def scenario():
        await db.initialize()
        vault = StickerVault(db, sticker_dir=str(tmp_path / "stickers"))
        engine = DreamingEngine(
            db,
            sticker_vault=vault,
            runtime_state_fn=lambda: "QWEN",
            chat_active_fn=lambda now: True,
            llm_call=fake_llm,
            now_fn=lambda: 1000.0,
        )
        result = await engine.tick()
        assert result.skipped_reason == "chat_active"
        assert calls == []

        asleep = DreamingEngine(
            db,
            sticker_vault=vault,
            runtime_state_fn=lambda: "ALL_SLEEP",
            chat_active_fn=lambda now: False,
            llm_call=fake_llm,
            now_fn=lambda: 1000.0,
        )
        result = await asleep.tick(force=True)
        assert result.skipped_reason == "model_not_active"
        assert calls == []
        await db.close()

    asyncio.run(scenario())


def test_dreaming_updates_only_current_persona(tmp_path):
    db = new_db(tmp_path)
    prompts = []

    async def fake_llm(prompt, lang):
        prompts.append(prompt)
        return {
            "persona_memory": "千问整理后的长期记忆",
            "impressions": [{
                "user_id": "u2",
                "display_name": "小明",
                "content": "千问觉得小明爱喝可乐",
                "affinity": 0.7,
                "tags": ["程序员"],
                "public_profile": "爱写代码",
            }],
            "jargon": [{
                "term": "ns",
                "status": "jargon",
                "meaning": "牛",
                "confidence": 0.9,
            }],
            "expressions": [{
                "expression": "扇子合上是礼数",
                "situation": "摆架子",
            }],
        }

    async def scenario():
        await db.initialize()
        await db.upsert_persona_memory(
            "g1", "deepseek", "guild", "guild", "鲸鱼原来的记忆"
        )
        await db.add_chat_message(
            "g1", "ch1", "m1", speaker_id="u1",
            speaker_name="小明", speaker_role="", content="你好千问",
            created_at=100.0,
        )
        await db.add_chat_message(
            "g1", "ch1", "m2", speaker_id="w",
            speaker_name="小鲸鱼", speaker_role="deepseek",
            content="鲸鱼专属记忆不应出现", created_at=101.0,
        )
        await db.add_chat_message(
            "g1", "ch1", "m3", speaker_id="b",
            speaker_name="千问大小姐", speaker_role="qwen",
            content="嗯", created_at=102.0,
        )
        vault = StickerVault(db, sticker_dir=str(tmp_path / "stickers"))
        engine = DreamingEngine(
            db,
            sticker_vault=vault,
            runtime_state_fn=lambda: "QWEN",
            chat_active_fn=lambda now: False,
            llm_call=fake_llm,
            now_fn=lambda: 1000.0,
            batch_size=10,
            min_messages=2,
            idle_sec=600,
        )
        result = await engine.tick()
        assert result.batches == 1
        assert result.processed_messages == 2
        assert prompts
        assert "鲸鱼专属记忆不应出现" not in prompts[0]
        assert "你好千问" in prompts[0]

        qwen = await db.get_persona_memory("g1", "qwen", "guild", "guild")
        whale = await db.get_persona_memory("g1", "deepseek", "guild", "guild")
        assert qwen["content"] == "千问整理后的长期记忆"
        assert whale["content"] == "鲸鱼原来的记忆"
        assert await db.get_user_profile("g1", "u2") is not None
        assert (await db.get_user_profile("g1", "u2"))["tags"] == ["程序员"]
        assert (await db.get_user_profile("g1", "u2"))["profile"] == "爱写代码"
        assert await db.list_jargon("g1", statuses=("jargon",)) != []
        assert await db.list_persona_expressions("g1", "qwen") != []
        await db.close()

    asyncio.run(scenario())


def test_scheduler_preempts_background_for_chat():
    async def scenario():
        scheduler = InferenceScheduler()
        background_started = asyncio.Event()

        async def background_job():
            background_started.set()
            await asyncio.Event().wait()

        async def chat_job():
            return "chat"

        async def run_background():
            try:
                await scheduler.run(
                    lambda: background_job(),
                    priority=InferencePriority.BACKGROUND,
                    preemptible=True,
                )
            except InferencePreempted:
                return "preempted"

        background = asyncio.create_task(run_background())
        await background_started.wait()
        chat = asyncio.create_task(
            scheduler.run(
                lambda: chat_job(),
                priority=InferencePriority.CHAT,
            )
        )
        assert await asyncio.wait_for(chat, timeout=1.0) == "chat"
        assert await background == "preempted"
        assert scheduler.stats["preempted"] >= 1

    asyncio.run(scenario())


def test_pending_sticker_tag_is_deferred_until_vision(tmp_path):
    db = new_db(tmp_path)
    vault = StickerVault(db, sticker_dir=str(tmp_path / "stickers"))
    png = make_png((255, 0, 0))
    calls = []

    async def fake_tag(data, content_type, row):
        calls.append(row["tag"])
        return {
            "description": "红色方块",
            "emotion_tags": ["无语", "白眼"],
        }

    async def scenario():
        await db.initialize()
        row = await vault.collect_bytes(
            "g1", png, "image/png", pool="public", name="red"
        )
        assert row["status"] == "pending_tag"
        assert perceptual_hash(png) == perceptual_hash(png)
        assert await vault.known_tags("g1", "qwen") == set()

        tagged = await vault.drain_pending(
            "g1", "qwen", vision_capable=False, llm_call=fake_tag
        )
        assert tagged == 0
        assert calls == []
        still = await db.get_sticker_by_hash("g1", row["hash"], "public", "")
        assert still["status"] == "pending_tag"

        tagged = await vault.drain_pending(
            "g1", "qwen", vision_capable=True, llm_call=fake_tag
        )
        assert tagged == 1
        assert calls == [row["tag"]]
        ready = await db.get_sticker_by_hash("g1", row["hash"], "public", "")
        assert ready["status"] == "ready"
        assert ready["description"] == "红色方块"
        assert ready["emotion_tags"] == ["无语", "白眼"]

        roster = await vault.roster("g1", "qwen")
        assert f"[sticker:{row['tag']}]" in roster
        selected = await vault.select_for_intent(
            "g1", "qwen", "红色方块"
        )
        assert selected["tag"] == row["tag"]
        await vault.mark_used(selected)
        assert await vault.select_tag("g1", "qwen", row["tag"]) is None

        # Exact MD5 duplicate is reused rather than stored twice.
        duplicate = await vault.collect_bytes("g1", png, "image/png")
        assert duplicate["id"] == row["id"]
        await db.close()

    asyncio.run(scenario())


def test_dreaming_drains_pending_when_vision_model_switches(
    tmp_path, monkeypatch,
):
    db = new_db(tmp_path)
    vault = StickerVault(db, sticker_dir=str(tmp_path / "stickers"))
    png = make_png((0, 255, 0))
    calls = []

    async def fake_dream(prompt, lang):
        return {}

    async def fake_tag(data, content_type, row, lang):
        calls.append(row["tag"])
        return {"description": "绿色方块", "emotion_tags": ["开心"]}

    monkeypatch.setitem(config.VISION_CAPABILITY, "QWEN", False)

    async def scenario():
        await db.initialize()
        row = await vault.collect_bytes("g1", png, "image/png")
        assert row["status"] == "pending_tag"
        engine = DreamingEngine(
            db,
            sticker_vault=vault,
            runtime_state_fn=lambda: "QWEN",
            chat_active_fn=lambda now: False,
            llm_call=fake_dream,
            sticker_llm_call=fake_tag,
            now_fn=lambda: 1000.0,
            min_messages=1,
        )
        first = await engine.tick(force=True)
        assert first.tagged_stickers == 0
        assert calls == []
        assert (
            await db.get_sticker_by_hash("g1", row["hash"], "public", "")
        )["status"] == "pending_tag"

        # The host switches to a vision-capable Qwen weight.
        config.VISION_CAPABILITY["QWEN"] = True
        second = await engine.tick(force=True)
        assert second.tagged_stickers == 1
        assert calls == [row["tag"]]
        ready = await db.get_sticker_by_hash("g1", row["hash"], "public", "")
        assert ready["status"] == "ready"
        assert ready["description"] == "绿色方块"
        await db.close()

    asyncio.run(scenario())

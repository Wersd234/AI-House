"""Phase 3 tests: schedule, Presence linkage, slash kanban and memory privacy."""

import asyncio
import datetime
from types import SimpleNamespace

import config
import commands
import main
import prompts
import schedule
from db import Database
from schedule import ScheduleManager
from vram_scheduler import InferencePreempted


def new_db(tmp_path):
    return Database(
        str(tmp_path / "vrsuite.db"),
        legacy_memory_file="",
        legacy_sticker_manifest="",
        sticker_dir=str(tmp_path / "stickers"),
    )


def fixed_now(hour=14):
    return datetime.datetime(2026, 12, 27, hour, 0)


def test_static_schedule_covers_24_hours():
    sched = schedule.static_schedule("2026-12-27")
    assert len(sched.slots) == 8
    for persona in ("qwen", "deepseek", "glm"):
        assert sched.activity(persona, 0)
        assert sched.activity(persona, 14)
        assert sched.activity(persona, 23)
    snapshot = sched.snapshot(14)
    assert set(snapshot) == {"qwen", "deepseek", "glm"}
    assert sched.roommates("qwen", 14).keys() == {"deepseek", "glm"}


def test_schedule_note_injects_own_and_roommates():
    note = prompts.build_schedule_note(
        "zh", "在花园露台喝茶",
        {"deepseek": "在泳池里吐泡泡", "glm": "在阁楼改脚本"},
    )
    assert "你此刻" in note
    assert "在花园露台喝茶" in note
    assert "小鲸鱼" in note
    assert "小狐狸" in note


def test_normalize_rejects_gap_and_missing_persona():
    slots = [
        {"start": "00:00", "end": "06:00",
         "qwen": "a", "deepseek": "b", "glm": "c"},
        {"start": "06:00", "end": "12:00",
         "qwen": "d", "deepseek": "e", "glm": "f"},
        {"start": "12:00", "end": "18:00",
         "qwen": "g", "deepseek": "h", "glm": "i"},
        {"start": "18:00", "end": "24:00",
         "qwen": "j", "deepseek": "k", "glm": "l"},
    ]
    assert schedule.normalize_slots(slots) is not None
    assert schedule.normalize_slots([
        {"start": "00:00", "end": "06:00",
         "qwen": "a", "deepseek": "b", "glm": "c"},
    ]) is None
    assert schedule.normalize_slots([
        {"start": "00:00", "end": "12:00",
         "qwen": "a", "deepseek": "b"},
    ]) is None


def test_schedule_manager_generates_and_persists(tmp_path):
    db = new_db(tmp_path)
    calls = []

    async def fake_llm(date_str, lang):
        calls.append((date_str, lang))
        return {"slots": config.STATIC_VILLA_SCHEDULE_SLOTS}

    async def scenario():
        await db.initialize()
        manager = ScheduleManager(
            db,
            llm_call=fake_llm,
            runtime_state_fn=lambda: "QWEN",
            now_fn=fixed_now,
            retry_sec=0,
        )
        sched = await manager.ensure_today()
        assert sched.source == "llm"
        assert calls == [("2026-12-27", "zh")]
        row = await db.get_schedule("2026-12-27")
        assert row is not None
        assert row["source"] == "llm"
        assert row["schedule"]["slots"][0]["qwen"]

        # Existing LLM schedule is reused without another model call.
        again = await manager.ensure_today()
        assert again.source == "llm"
        assert len(calls) == 1
        await db.close()

    asyncio.run(scenario())


def test_schedule_manager_falls_back_on_failure(tmp_path):
    db = new_db(tmp_path)
    calls = []

    async def fake_llm(date_str, lang):
        calls.append(date_str)
        raise RuntimeError("backend unavailable")

    async def scenario():
        await db.initialize()
        manager = ScheduleManager(
            db,
            llm_call=fake_llm,
            runtime_state_fn=lambda: "QWEN",
            now_fn=fixed_now,
            retry_sec=0,
        )
        sched = await manager.ensure_today()
        assert sched.source == "fallback"
        assert calls == ["2026-12-27"]
        row = await db.get_schedule("2026-12-27")
        assert row is not None
        assert row["source"] == "fallback"
        assert row["schedule"]["slots"]
        await db.close()

    asyncio.run(scenario())


def test_schedule_manager_offline_uses_static_without_model(tmp_path):
    db = new_db(tmp_path)
    calls = []

    async def fake_llm(date_str, lang):
        calls.append(date_str)
        return {"slots": config.STATIC_VILLA_SCHEDULE_SLOTS}

    async def scenario():
        await db.initialize()
        manager = ScheduleManager(
            db,
            llm_call=fake_llm,
            runtime_state_fn=lambda: "ALL_SLEEP",
            now_fn=fixed_now,
        )
        sched = await manager.ensure_today()
        assert sched.source == "fallback"
        assert calls == []
        assert await db.get_schedule("2026-12-27") is None
        await db.close()

    asyncio.run(scenario())


def test_schedule_manager_preemption_falls_back(tmp_path):
    db = new_db(tmp_path)

    async def fake_llm(date_str, lang):
        raise InferencePreempted("chat arrived")

    async def scenario():
        await db.initialize()
        manager = ScheduleManager(
            db,
            llm_call=fake_llm,
            runtime_state_fn=lambda: "QWEN",
            now_fn=fixed_now,
            retry_sec=0,
        )
        sched = await manager.ensure_today()
        assert sched.source == "fallback"
        assert await db.get_schedule("2026-12-27") is None
        await db.close()

    asyncio.run(scenario())


def test_presence_follows_current_schedule_slot(monkeypatch):
    sched = schedule.static_schedule("2026-12-27")

    class FakeBot:
        _schedule = SimpleNamespace(
            ensure_today=lambda: _async_return(sched)
        )

        async def change_presence(self, *, activity):
            self.activity = activity.name

    monkeypatch.setattr(main, "now_local", fixed_now)

    async def scenario():
        bot = FakeBot()
        await main.VrSuiteBot._apply_presence.__get__(bot, FakeBot)(
            "QWEN"
        )
        expected = sched.activity("qwen", 14)[:config.PRESENCE_MAX_CHARS]
        assert bot.activity == expected

    asyncio.run(scenario())


async def _async_return(value):
    return value


def test_whoishome_embed_has_schedule_vision_and_inference(tmp_path, monkeypatch):
    db = new_db(tmp_path)

    class FakeBot:
        _schedule = ScheduleManager(
            db,
            runtime_state_fn=lambda: "QWEN",
            now_fn=fixed_now,
        )

        def _runtime_state(self):
            return "QWEN"

    async def scenario():
        await db.initialize()
        monkeypatch.setattr(commands, "database", db)
        monkeypatch.setattr(commands, "get_character", lambda: "QWEN")
        monkeypatch.setattr(commands, "now_local", fixed_now)
        embed = await commands._build_whoishome_embed(FakeBot())
        names = {field.name for field in embed.fields}
        assert "当值少女" in names
        assert "别墅当前时段日程" in names
        assert "日程来源" in names
        values = "\n".join(field.value for field in embed.fields)
        assert "视觉模块" in values
        assert "推理状态" in values
        assert "千问大小姐" in values
        await db.close()

    asyncio.run(scenario())


def test_jargon_embed_filters_keyword(tmp_path, monkeypatch):
    db = new_db(tmp_path)

    async def scenario():
        await db.initialize()
        await db.upsert_jargon(
            "g1", "ns", status="jargon", meaning="牛", confidence=0.9
        )
        await db.upsert_jargon(
            "g1", "xswl", status="candidate", meaning="笑死我了",
            confidence=0.5,
        )
        monkeypatch.setattr(commands, "database", db)
        embed = await commands._build_jargon_embed("g1", "ns")
        value = embed.fields[0].value
        assert "ns" in value
        assert "xswl" not in value
        embed_all = await commands._build_jargon_embed("g1", None)
        assert "ns" in embed_all.fields[0].value
        assert "xswl" in embed_all.fields[0].value
        await db.close()

    asyncio.run(scenario())


def test_sticker_vault_embed_counts_pools_and_pending(tmp_path, monkeypatch):
    db = new_db(tmp_path)

    async def scenario():
        await db.initialize()
        await db.upsert_sticker(
            "g1", "pub1", "pub1.png", pool="public",
            status="pending_tag",
        )
        await db.upsert_sticker(
            "g1", "q1", "q1.png", pool="persona", persona="qwen",
            description="千问表情", status="ready",
        )
        monkeypatch.setattr(commands, "database", db)
        embed = await commands._build_sticker_vault_embed("g1")
        names = {field.name for field in embed.fields}
        assert "公共偷图池" in names
        assert "角色专属池" in names
        assert "积压待标队列" in names
        values = "\n".join(field.value for field in embed.fields)
        assert "千问大小姐" in values
        assert "pending_tag" in values
        await db.close()

    asyncio.run(scenario())


def test_memory_peek_only_current_persona(tmp_path, monkeypatch):
    db = new_db(tmp_path)

    class FakeBot:
        def _runtime_state(self):
            return "QWEN"

    async def scenario():
        await db.initialize()
        await db.upsert_user_profile(
            "g1", "u1", display_name="小明", profile="爱喝可乐",
            tags=["程序员"],
        )
        await db.upsert_persona_memory(
            "g1", "qwen", "user", "u1", "千问觉得小明很会写代码",
            affinity=0.7,
        )
        await db.upsert_persona_memory(
            "g1", "deepseek", "user", "u1", "小鲸鱼的私密吐槽不能泄露",
            affinity=-0.2,
        )
        monkeypatch.setattr(commands, "database", db)
        monkeypatch.setattr(commands, "get_character", lambda: "QWEN")
        embed = await commands._build_memory_peek_embed(
            FakeBot(), "g1", "u1", "小明"
        )
        values = "\n".join(field.value for field in embed.fields)
        assert "爱喝可乐" in values
        assert "千问觉得小明很会写代码" in values
        assert "小鲸鱼的私密吐槽不能泄露" not in values
        await db.close()

    asyncio.run(scenario())

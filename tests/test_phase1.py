"""Phase 1 tests: GLM, single-card scheduler, debounce/gate, structured output."""

import asyncio
import json
import random
import sys
import os
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import config
from db import Database
import debounce
import heart_flow
import llm_api
import preprocess
import sniffer
import state
import vram_scheduler
import webhook
from sticker_vault import StickerVault
from schedule import ScheduleManager


class FakeResponse:
    status_code = 200

    def __init__(self, model_id: str) -> None:
        self.model_id = model_id

    def json(self) -> dict:
        return {"data": [{"id": self.model_id}]}


def test_sniffer_detects_glm_and_caches_model(monkeypatch):
    monkeypatch.setattr(sniffer, "_last_model_id", None)
    monkeypatch.setattr(
        sniffer.httpx, "get", lambda *args, **kwargs: FakeResponse("chatglm-4v")
    )
    assert sniffer.sniff_character() == "GLM"
    assert sniffer.get_sniffed_model() == "chatglm-4v"


def test_glm_keyword_is_configurable():
    assert config.MODEL_KW_GLM == "glm"
    mapping = dict(config.CHARACTER_KEYWORDS)
    assert mapping["glm"] == "GLM"
    assert mapping["qwen"] == "QWEN"
    assert mapping["deepseek"] == "DEEPSEEK"


def test_runtime_state_from_failures():
    assert sniffer.resolve_runtime_state("GLM", 0, 3) == "GLM"
    assert sniffer.resolve_runtime_state("GLM", 1, 3) == "LOADING"
    assert sniffer.resolve_runtime_state("GLM", 2, 3) == "LOADING"
    assert sniffer.resolve_runtime_state("GLM", 3, 3) == "ALL_SLEEP"
    assert sniffer.resolve_runtime_state("ALL_SLEEP", 0, 3) == "ALL_SLEEP"


def test_state_machine_accepts_glm(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE_FILE", str(tmp_path / "state.json"))
    assert state.get_character() == "ALL_SLEEP"
    assert state.update_character("GLM") is True
    assert state.get_character() == "GLM"
    history = state.get_change_history()
    assert history[0]["to"] == "GLM"


def test_glm_role_prompts_and_config():
    zh_card = config.SYSTEM_PROMPTS["GLM"]["zh"]
    en_card = config.SYSTEM_PROMPTS["GLM"]["en"]
    assert zh_card.strip() and "小狐狸" in zh_card
    assert "小狐娘" in zh_card
    assert "心机涨价狐" in zh_card
    assert "清言" not in zh_card
    assert en_card.strip() and "Little Fox" in en_card
    for card in (zh_card, en_card):
        assert '"should_reply"' in card
        assert '"bubbles"' in card
        assert '"quote_msg_id"' in card
        assert '"reaction_emoji"' in card
        assert '"desc"' in card
    assert config.WEBHOOK_IDENTITY["GLM"]["name"] == "小狐狸"
    assert config.PERSONA_DISPLAY_NAMES["glm"] == "小狐狸"
    assert "小狐狸" in config.ROLE_NAME_KEYWORDS["GLM"]
    assert "旮旯嘛" in config.ROLE_NAME_KEYWORDS["GLM"]
    assert "清言" not in config.ROLE_NAME_KEYWORDS["GLM"]
    assert "心机涨价狐" in config.ROLE_TABOO_KEYWORDS["GLM"]
    assert "小狐狸" in config.SLEEP_REPLY
    assert "小狐狸" in config.OOM_REPLY_BY_CHARACTER["GLM"]
    assert "小狐狸" in config.PRESENCE_BY_CHARACTER["GLM"]
    assert config.WEBHOOK_IDENTITY["GLM"]["avatar_url"].endswith("glm.png")
    assert config.PRESENCE_BY_CHARACTER["GLM"]
    assert config.VISION_CAPABILITY["GLM"] is False
    assert "显存" in config.OOM_REPLY_BY_CHARACTER["GLM"]
    assert config.TYPO_RATE_BY_CHARACTER["QWEN"] == 0.0
    assert config.TYPO_RATE_BY_CHARACTER["GLM"] == config.TYPO_RATE_GLM


def test_glm_reaction_resolution():
    assert preprocess.resolve_role_reaction("GLM", "poke") == "🦊"
    assert preprocess.resolve_role_reaction("QWEN", "🍵") == "🍵"
    assert preprocess.resolve_role_reaction("DEEPSEEK", "拍一拍") == "🐳"
    assert preprocess.resolve_role_reaction("GLM", "太长不合法了啦") is None
    assert preprocess.resolve_role_reaction("UNKNOWN", "poke") is None


def test_triggers_include_glm_name_and_taboo():
    info = heart_flow.detect_triggers(
        "小狐狸又不靠谱",
        character="GLM",
        role_names=config.ROLE_NAME_KEYWORDS,
        role_taboos=config.ROLE_TABOO_KEYWORDS,
    )
    assert info.is_name_call
    assert info.taboo_hit
    assert info.taboo_role == "GLM"
    assert info.strong

    alias_info = heart_flow.detect_triggers(
        "旮旯嘛这需求靠谱吗",
        character="GLM",
        role_names=config.ROLE_NAME_KEYWORDS,
        role_taboos=config.ROLE_TABOO_KEYWORDS,
    )
    assert alias_info.is_name_call
    assert alias_info.strong


def test_priority_contextvar():
    assert vram_scheduler.current_priority() == vram_scheduler.InferencePriority.CHAT
    with vram_scheduler.inference_priority(
        vram_scheduler.InferencePriority.BACKGROUND
    ):
        assert (
            vram_scheduler.current_priority()
            == vram_scheduler.InferencePriority.BACKGROUND
        )
    assert vram_scheduler.current_priority() == vram_scheduler.InferencePriority.CHAT


def test_scheduler_serializes_and_prefers_chat():
    async def scenario():
        scheduler = vram_scheduler.InferenceScheduler()
        release = asyncio.Event()
        blocker_started = asyncio.Event()
        order = []
        active = 0
        max_active = 0

        async def job(name):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            order.append(name)
            if name == "blocker":
                blocker_started.set()
                await release.wait()
            active -= 1
            return name

        blocker = asyncio.create_task(
            scheduler.run(lambda: job("blocker"),
                          priority=vram_scheduler.InferencePriority.CHAT)
        )
        await blocker_started.wait()
        background = asyncio.create_task(
            scheduler.run(lambda: job("background"),
                          priority=vram_scheduler.InferencePriority.BACKGROUND)
        )
        chat = asyncio.create_task(
            scheduler.run(lambda: job("chat"),
                          priority=vram_scheduler.InferencePriority.CHAT)
        )
        await asyncio.sleep(0.02)
        release.set()
        await asyncio.gather(blocker, background, chat)
        assert order == ["blocker", "chat", "background"]
        assert max_active == 1

    asyncio.run(scenario())


def test_debounce_merges_burst_and_resets_deadline():
    async def scenario():
        batches = []

        async def callback(batch):
            batches.append(batch)

        buffer = debounce.DebounceBuffer(
            debounce.DebounceConfig(
                debounce_sec=0.05, max_wait_sec=1.0, max_messages=8
            ),
            callback,
        )
        buffer.submit("ch", 1, metadata={"strong": True})
        await asyncio.sleep(0.02)
        buffer.submit("ch", 2)
        await asyncio.sleep(0.12)
        assert len(batches) == 1
        assert [item.message for item in batches[0].items] == [1, 2]
        assert batches[0].has_metadata("strong")
        buffer.close()

    asyncio.run(scenario())


def test_debounce_bounded_by_max_messages():
    async def scenario():
        batches = []

        async def callback(batch):
            batches.append(batch)

        buffer = debounce.DebounceBuffer(
            debounce.DebounceConfig(
                debounce_sec=1.0, max_wait_sec=10.0, max_messages=2
            ),
            callback,
        )
        buffer.submit("ch", 1)
        buffer.submit("ch", 2)
        await asyncio.sleep(0.05)
        assert len(batches) == 1
        assert len(batches[0].items) == 2
        buffer.close()

    asyncio.run(scenario())


def test_debounce_bounded_by_max_wait():
    async def scenario():
        batches = []

        async def callback(batch):
            batches.append(batch)

        buffer = debounce.DebounceBuffer(
            debounce.DebounceConfig(
                debounce_sec=0.2, max_wait_sec=0.05, max_messages=8
            ),
            callback,
        )
        buffer.submit("ch", 1)
        await asyncio.sleep(0.03)
        buffer.submit("ch", 2)
        await asyncio.sleep(0.08)
        assert len(batches) == 1
        assert len(batches[0].items) == 2
        buffer.close()

    asyncio.run(scenario())


def test_loading_cache_ttl():
    cache = debounce.LoadingMessageCache(ttl_sec=30.0)
    cache.add("ch", "m1", {"strong": True}, now=100.0)
    assert len(cache.pop_ready("ch", now=120.0)) == 1
    cache.add("ch", "m2", {"strong": True}, now=100.0)
    assert cache.pop_ready("ch", now=131.0) == []
    cache.add("a", "x", now=0.0)
    cache.add("b", "y", now=0.0)
    assert cache.purge_expired(now=30.0) == 2
    assert len(cache) == 0


def test_reply_gate_backoff_and_cooldown():
    class FixedRng:
        def __init__(self, value):
            self.value = value

        def random(self):
            return self.value

    rng = FixedRng(0.99)
    gate = heart_flow.ReplyGate(
        chance=0.5,
        cooldown_sec=10,
        idle_min_sec=15,
        idle_max_sec=300,
        idle_factor=2.0,
        silence_threshold=2,
        enabled=True,
        mode="auto",
        rng=rng,
    )
    assert gate.can_interject("ch", now=100.0) is False
    gate_state = gate._states["ch"]
    assert gate_state.silent_streak == 1
    assert gate_state.idle_interval == 15.0
    assert gate_state.next_check_at == 115.0
    assert gate.can_interject("ch", now=110.0) is False
    assert gate.can_interject("ch", now=115.0) is False
    assert gate_state.idle_interval == 30.0

    rng.value = 0.0
    gate.note_reply("ch", now=200.0)
    assert gate.can_interject("ch", now=205.0) is False  # cooldown
    assert gate.can_interject("ch", now=211.0) is True

    normal_gate = heart_flow.ReplyGate(enabled=True, mode="normal", rng=rng)
    assert normal_gate.can_interject("x", now=0.0) is False


def test_typo_rates_and_qwen_zero():
    bubbles = ["很靠谱"]
    assert (
        heart_flow.maybe_apply_typo(
            bubbles, "QWEN", config.TYPO_RATE_BY_CHARACTER,
            rng=random.Random(0),
        )
        == bubbles
    )
    changed = heart_flow.maybe_apply_typo(
        bubbles, "GLM", {"GLM": 1.0}, rng=random.Random(0)
    )
    assert changed != bubbles
    assert len(changed[0]) == len(bubbles[0])
    assert "".join(sorted(changed[0])) == "".join(sorted(bubbles[0]))


def test_topic_drift_helpers():
    assert heart_flow.is_topic_drifted("今天吃什么火锅", "今天吃什么火锅") is False
    assert heart_flow.is_topic_drifted(
        "今天吃什么火锅", "明天去图书馆复习数学", threshold=0.5
    ) is True
    assert heart_flow.is_topic_drifted("", "任意内容") is False
    assert heart_flow.is_topic_drifted("任意内容", "") is False


def test_generate_reply_parses_new_schema(monkeypatch):
    payload = {
        "should_reply": True,
        "attention_drift": False,
        "quote_msg_id": "1234567890",
        "emotion": "angry",
        "bubbles": ["？", "就这"],
        "sticker_intent": "无语白眼",
        "reaction_emoji": "🪭",
        "desc": "一张截图",
    }

    async def fake_raw(*args, **kwargs):
        return json.dumps(payload, ensure_ascii=False)

    monkeypatch.setattr(llm_api, "_chat_once", fake_raw)
    result = asyncio.run(
        llm_api.generate_reply([{"role": "user", "content": "x"}])
    )
    assert result["should_reply"] is True
    assert result["attention_drift"] is False
    assert result["quote_msg_id"] == "1234567890"
    assert result["emotion"] == "angry"
    assert result["bubbles"] == ["？", "就这"]
    assert result["reply"] == "？ 就这"
    assert result["sticker_intent"] == "无语白眼"
    assert result["reaction_emoji"] == "🪭"
    assert result["desc"] == "一张截图"


def test_generate_reply_tolerates_plain_text(monkeypatch):
    async def fake_raw(*args, **kwargs):
        return "这不是 JSON，只是一句普通回复。"

    monkeypatch.setattr(llm_api, "_chat_once", fake_raw)
    result = asyncio.run(
        llm_api.generate_reply([{"role": "user", "content": "x"}])
    )
    assert result["should_reply"] is True
    assert result["emotion"] == "other"
    assert result["reply"] == "这不是 JSON，只是一句普通回复。"
    assert result["bubbles"] == ["这不是 JSON，只是一句普通回复。"]


def test_generate_reply_tolerates_fenced_json(monkeypatch):
    async def fake_raw(*args, **kwargs):
        return '思考完毕。\n```json\n{"emotion":"happy","reply":"行"}\n```'

    monkeypatch.setattr(llm_api, "_chat_once", fake_raw)
    result = asyncio.run(
        llm_api.generate_reply([{"role": "user", "content": "x"}])
    )
    assert result["reply"] == "行"
    assert result["bubbles"] == ["行"]
    assert result["emotion"] == "happy"


def test_generate_reply_normalizes_invalid_optional_fields(monkeypatch):
    payload = {
        "should_reply": "false",
        "quote_msg_id": "abc-not-an-id",
        "bubbles": "第一条。第二条。第三条。第四条。第五条。",
        "reaction": "not-an-emoji",
        "reaction_emoji": "poke",
    }

    async def fake_raw(*args, **kwargs):
        return json.dumps(payload, ensure_ascii=False)

    monkeypatch.setattr(llm_api, "_chat_once", fake_raw)
    result = asyncio.run(
        llm_api.generate_reply([{"role": "user", "content": "x"}])
    )
    assert result["should_reply"] is False
    assert "quote_msg_id" not in result
    assert result["reaction_emoji"] == "poke"
    assert result["reaction"] == "poke"
    assert len(result["bubbles"]) <= config.MAX_BUBBLES


def test_generate_reply_oom_is_distinct(monkeypatch):
    async def fake_raw(*args, **kwargs):
        raise RuntimeError("CUDA out of memory. Tried to allocate 2 GiB")

    monkeypatch.setattr(llm_api, "_chat_once", fake_raw)
    with pytest.raises(llm_api.LLMOutOfMemoryError):
        asyncio.run(llm_api.generate_reply([{"role": "user", "content": "x"}]))


def test_webhook_quote_prefix_truncates():
    message = SimpleNamespace(
        content="这是一个很长很长的原文，超过二十个字了，需要被截断显示才对。",
        author=SimpleNamespace(display_name="小明"),
    )
    prefix = webhook.build_quote_prefix(message, max_chars=20)
    assert prefix.startswith("> @小明 ")
    assert prefix.endswith("...\n")
    assert prefix.count(">") == 1
    assert "需要被截断" not in prefix

    empty = webhook.build_quote_prefix(
        SimpleNamespace(content="", author=SimpleNamespace(display_name="小红"))
    )
    assert empty == "> @小红\n"


def test_send_as_prepends_quote_prefix(monkeypatch):
    captured = {}

    async def fake_send(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(id=1)

    async def fake_get(channel, character):
        return SimpleNamespace(send=fake_send)

    monkeypatch.setattr(webhook, "_get_or_create_webhook", fake_get)
    quote = SimpleNamespace(
        content="原文", author=SimpleNamespace(display_name="小红")
    )
    asyncio.run(
        webhook.send_as(
            SimpleNamespace(), "GLM", "正文", quote_message=quote
        )
    )
    assert captured["content"] == "> @小红 原文\n正文"


def test_batch_visionless_content():
    from main import build_batch_user_content

    content = build_batch_user_content(
        "两条消息", [object()], vision=False, lang="zh"
    )
    assert isinstance(content, str)
    assert "1 张图片" in content
    assert "绝不许编造" in content


def test_handle_batch_sends_quote_and_role_reaction(monkeypatch, tmp_path):
    import main

    class FakeTyping:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeChannel:
        id = 456

        def __init__(self, guild):
            self.guild = guild
            self.sent = []

        def typing(self):
            return FakeTyping()

        async def send(self, content=None, **kwargs):
            self.sent.append(content)
            return SimpleNamespace(id=1)

        async def history(self, limit=None, before=None):
            if False:
                yield None

    guild = SimpleNamespace(
        id=99, emojis=[], get_member=lambda uid: None,
        get_channel=lambda cid: None,
    )
    channel = FakeChannel(guild)
    user = SimpleNamespace(id=1)
    author = SimpleNamespace(
        id=2, display_name="小明", global_name="小明", name="小明", bot=False
    )
    message = SimpleNamespace(
        id=123,
        channel=channel,
        guild=guild,
        author=author,
        content="hello",
        mentions=[user],
        reference=None,
        message_snapshots=None,
        attachments=[],
        stickers=[],
        embeds=[],
    )
    reactions = []

    async def fake_add_reaction(emoji):
        reactions.append(emoji)

    message.add_reaction = fake_add_reaction

    monkeypatch.setattr(
        main.VrSuiteBot, "user", property(lambda self: user)
    )
    bot = main.VrSuiteBot.__new__(main.VrSuiteBot)
    bot.history = {}
    bot._last_reply_ts = {}
    bot._sniff_failures = 0
    bot._memory_pending = {}
    bot._memory_locks = {}
    bot._loading_cache = debounce.LoadingMessageCache(ttl_sec=30.0)
    bot._loading_reply_sent = set()
    bot._gate = heart_flow.ReplyGate(enabled=True, mode="auto")
    test_db = Database(
        str(tmp_path / "phase1.db"),
        legacy_memory_file="",
        legacy_sticker_manifest="",
        sticker_dir=str(tmp_path / "stickers"),
    )
    bot._sticker_vault = StickerVault(
        test_db, sticker_dir=str(tmp_path / "stickers")
    )
    bot._schedule = ScheduleManager(
        test_db, runtime_state_fn=lambda: "GLM"
    )

    sent_as = []

    async def fake_generate(messages):
        assert "hello" in messages[-1]["content"]
        assert "[别墅当前日程]" in messages[0]["content"]
        return {
            "should_reply": True,
            "attention_drift": False,
            "quote_msg_id": "123",
            "emotion": "happy",
            "bubbles": ["行吧"],
            "reaction_emoji": "poke",
            "reply": "行吧",
        }

    async def fake_send_as(channel, character, content, **kwargs):
        sent_as.append((character, content, kwargs))
        return SimpleNamespace(id=1000)

    monkeypatch.setattr(main, "get_character", lambda: "GLM")
    monkeypatch.setattr(main, "get_change_history", lambda: [])
    monkeypatch.setattr(main, "get_server_language", lambda guild_id: "zh")
    monkeypatch.setattr(main, "database", test_db)
    monkeypatch.setattr(main, "save_history", lambda path, history: None)
    monkeypatch.setattr(main, "generate_reply", fake_generate)
    monkeypatch.setattr(main, "send_as", fake_send_as)
    monkeypatch.setattr(main, "MEMORY_ENABLED", False)

    batch = debounce.MessageBatch(
        stream_id="456",
        items=(
            debounce.BufferedMessage(
                message=message,
                received_at=0.0,
                metadata={"strong": True, "is_hot": False},
            ),
        ),
        created_at=0.0,
    )
    asyncio.run(bot._handle_batch(batch))

    assert sent_as[0][0] == "GLM"
    assert sent_as[0][1] == "行吧"
    assert sent_as[0][2]["quote_message"].id == 123
    assert reactions == ["🦊"]
    assert bot.history["456"][0]["content"] == "hello"
    assert bot.history["456"][1]["content"] == "行吧"
    asyncio.run(test_db.close())

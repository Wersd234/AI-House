"""Phase 4 tests: role-card files, dynamic loading, prompt sanitisation."""

import os

import config
import personas
import preprocess
import prompts


def test_role_card_files_and_persona_metadata():
    expected_ids = {
        "QWEN": "qwen",
        "DEEPSEEK": "xiaojingyu",
        "GLM": "glm",
    }
    for character, expected_id in expected_ids.items():
        raw = personas.load_raw_role_prompt(character, "zh")
        assert raw
        assert ("send_message" in raw) or ("web_search" in raw)
        meta = personas.load_role_persona(character)
        assert meta["id"] == expected_id
        assert config.ROLE_PERSONAS[character]["id"] == expected_id


def test_config_prompts_are_new_role_cards_and_tool_free():
    assert "折扇" in config.SYSTEM_PROMPTS["QWEN"]["zh"]
    assert "大肥鱼" in config.SYSTEM_PROMPTS["DEEPSEEK"]["zh"]
    assert "阔耳狐" in config.SYSTEM_PROMPTS["GLM"]["zh"]
    assert "蕾丝眼罩" in config.SYSTEM_PROMPTS["GLM"]["zh"]
    for character in ("QWEN", "DEEPSEEK", "GLM"):
        for lang in ("zh", "en"):
            card = config.SYSTEM_PROMPTS[character][lang]
            for token in personas.FORBIDDEN_TOOL_TOKENS:
                assert token not in card, f"{character}/{lang} still has {token}"


def test_sanitizer_maps_qq_tools_to_discord_protocol():
    raw = personas.load_raw_role_prompt("DEEPSEEK", "zh")
    assert "send_message" in raw
    assert "web_search" in raw

    sanitized = personas.sanitize_role_prompt(
        raw,
        lang="zh",
        capabilities={"web_search": False, "web_fetch": False},
    )
    for token in personas.FORBIDDEN_TOOL_TOKENS:
        assert token not in sanitized
    assert '"should_reply"' in sanitized
    assert '"bubbles"' in sanitized
    assert '"quote_msg_id"' in sanitized
    assert '"sticker_intent"' in sanitized
    assert '"reaction_emoji"' in sanitized
    assert '"poke_reaction"' in sanitized
    assert '"reply"' in sanitized
    assert '"desc"' in sanitized
    assert "视觉模块" in sanitized
    assert "先接话" in sanitized
    assert "答非所问" in sanitized


def test_sanitizer_removes_disabled_web_search_lines():
    raw = "可以 web_search 查资料\n正常群友发言\n再用 web_fetch 看正文"
    sanitized = personas.sanitize_role_prompt(
        raw,
        lang="zh",
        capabilities={"web_search": False, "web_fetch": False},
    )
    assert "web_search" not in sanitized
    assert "web_fetch" not in sanitized
    assert "正常群友发言" in sanitized


def test_build_system_prompt_uses_sanitized_dynamic_card():
    prompt = prompts.build_system_prompt("QWEN", "zh")
    assert "千问大小姐" in prompt
    assert "折扇" in prompt
    assert "[System Status]" in prompt
    assert '"should_reply"' in prompt
    assert "send_message" not in prompt
    assert "web_search" not in prompt


def test_dynamic_loader_reads_current_file(monkeypatch, tmp_path):
    role_dir = tmp_path / "qwen"
    role_dir.mkdir()
    (role_dir / "prompt.txt").write_text(
        "动态测试角色卡\n可以 send_message 传数组\n也可以 web_search",
        encoding="utf-8",
    )
    monkeypatch.setattr(personas, "PROPERTIES_DIR", str(tmp_path))
    loaded = personas.load_role_prompt(
        "QWEN",
        "zh",
        capabilities={"web_search": False, "web_fetch": False},
    )
    assert "动态测试角色卡" in loaded
    assert "send_message" not in loaded
    assert "web_search" not in loaded
    assert '"bubbles"' in loaded


def test_glm_role_card_and_reaction_are_fox_themed():
    assert "黑白阔耳狐" in config.SYSTEM_PROMPTS["GLM"]["zh"]
    assert "小狐狸" in config.SYSTEM_PROMPTS["GLM"]["zh"]
    assert "小狐娘" in config.SYSTEM_PROMPTS["GLM"]["zh"]
    assert config.REACTION_EMOJI_BY_CHARACTER["GLM"] == ("🦊", "☕")
    assert preprocess.resolve_role_reaction("GLM", "poke") == "🦊"
    assert preprocess.resolve_role_reaction("GLM", "☕") == "☕"

"""Regression tests for local timezone wiring and role-card loading."""

import datetime
import logging
import os
from pathlib import Path
from zoneinfo import ZoneInfo

import config
import main
import personas
import prompts
import utils


def test_now_local_uses_configured_tz():
    now = utils.now_local()
    assert now.tzinfo is not None
    expected = datetime.datetime.now(ZoneInfo(config.TIMEZONE))
    assert now.utcoffset() == expected.utcoffset()
    assert config.TIMEZONE == "Australia/Sydney"


def test_local_time_label_exposes_timezone_and_offset():
    label = utils.local_time_label()
    assert config.TIMEZONE in label
    assert "UTC+" in label or "UTC-" in label


def test_deepseek_persona_source_is_properties_prompt():
    path, chars = personas.role_prompt_source("DEEPSEEK", "zh")
    assert Path(path).resolve() == (
        Path(personas.PROPERTIES_DIR)
        / personas.ROLE_DIR_BY_CHARACTER["DEEPSEEK"]
        / "prompt.txt"
    ).resolve()
    assert chars == len(Path(path).read_text(encoding="utf-8"))
    assert chars > 5000


def test_system_prompt_uses_current_xiaojingyu_card():
    prompt = prompts.build_system_prompt("DEEPSEEK", "zh")
    # Phrase exists only in properties/xiaojingyu/prompt.txt, not the
    # legacy properties/system_prompts/deepseek_zh.txt fallback.
    assert "偶尔也会摸鱼吃饭" in prompt
    assert "角色卡：DeepSeek 小鲸鱼" in prompt


def test_persona_source_log_contains_path_and_length(caplog):
    with caplog.at_level(logging.INFO):
        rel, chars = personas.log_role_prompt_source("DEEPSEEK", "zh")
    assert rel == "properties/xiaojingyu/prompt.txt"
    assert f"Loaded persona from {rel} ({chars} chars)" in caplog.text


def test_model_log_includes_persona_source(caplog):
    bot = main.VrSuiteBot.__new__(main.VrSuiteBot)
    bot._logged_model_id = None
    with caplog.at_level(logging.INFO):
        bot._log_current_model("DEEPSEEK", "deepseek-v4.1-1214")
    assert "当前当值: DEEPSEEK (model=deepseek-v4.1-1214)" in caplog.text
    assert "Loaded persona from properties/xiaojingyu/prompt.txt" in caplog.text


def test_startup_logs_local_clock_and_all_personas(
    caplog, monkeypatch, tmp_path,
):
    monkeypatch.setattr(utils, "DISCORD_TOKEN", "test-token")
    monkeypatch.setattr(utils, "DATA_DIR", str(tmp_path))
    with caplog.at_level(logging.INFO):
        utils.run_startup_check()
    assert "Local clock:" in caplog.text
    assert config.TIMEZONE in caplog.text
    for character, rel in (
        ("QWEN", "properties/qwen/prompt.txt"),
        ("DEEPSEEK", "properties/xiaojingyu/prompt.txt"),
        ("GLM", "properties/glm/prompt.txt"),
    ):
        assert f"Loaded persona from {rel}" in caplog.text

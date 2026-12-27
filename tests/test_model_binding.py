"""Regression tests for real llama-swap model binding and 404 handling."""

import asyncio
import logging
from types import SimpleNamespace

import pytest

import config
import llm_api
import llama_swap
import main
import sniffer
import state


ACTIVE_MODEL = "deepseek-v4.1-1214"


@pytest.fixture(autouse=True)
def _isolate_model_state(monkeypatch, tmp_path):
    monkeypatch.setattr(state, "STATE_FILE", str(tmp_path / "state.json"))
    sniffer.set_active_model_id(None)
    sniffer.set_sniffed_model(None)
    yield
    sniffer.set_active_model_id(None)
    sniffer.set_sniffed_model(None)


def _completion(content: str):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content),
                finish_reason="stop",
            )
        ]
    )


def _probe_ready(model_id: str = ACTIVE_MODEL) -> llama_swap.RunningProbe:
    payload = {"running": [{"model": model_id, "state": "ready"}]}
    models = llama_swap.parse_running_payload(payload)
    probe = llama_swap.RunningProbe("ok", models)
    decision = asyncio.run(
        llama_swap.AutoWakeupController(enabled=False).handle_probe(probe)
    )
    assert decision.action == "switch"
    assert decision.character == "DEEPSEEK"
    assert decision.model_id == model_id
    return probe


def test_running_ready_records_real_active_model():
    _probe_ready()
    assert sniffer.get_active_model_id() == ACTIVE_MODEL
    assert state.get_active_model_id() == ACTIVE_MODEL


@pytest.mark.parametrize("stale_model", ["current", "old-llm-model", "default"])
def test_chat_and_schedule_ignore_stale_model_and_bind_active(
    monkeypatch, stale_model,
):
    monkeypatch.setenv("LLM_MODEL", stale_model)
    monkeypatch.setattr(config, "LLM_MODEL", stale_model, raising=False)
    _probe_ready()

    captured: list[str] = []
    contents = iter([
        '{"should_reply": true, "bubbles": ["好"], "reply": "好"}',
        '{"slots": []}',
    ])

    async def fake_create(**kwargs):
        captured.append(kwargs["model"])
        return _completion(next(contents))

    monkeypatch.setattr(
        llm_api._llm_client.chat.completions, "create", fake_create
    )

    # Main chat: even an explicit stale alias must not override /running.
    reply = asyncio.run(
        llm_api.generate_reply(
            [{"role": "user", "content": "hello"}],
            model=stale_model,
        )
    )
    assert reply["reply"] == "好"

    # 24h villa schedule generation uses the same live route.
    schedule = asyncio.run(
        llm_api.generate_villa_schedule("2026-12-28")
    )
    assert schedule == {"slots": []}
    assert captured == [ACTIVE_MODEL, ACTIVE_MODEL]


def test_404_raises_route_error_with_requested_model(monkeypatch, caplog):
    _probe_ready()

    class NotFound(Exception):
        status_code = 404

        def __init__(self):
            super().__init__(
                "Error code: 404 - no router for requested model"
            )

    async def fake_create(**kwargs):
        raise NotFound()

    monkeypatch.setattr(
        llm_api._llm_client.chat.completions, "create", fake_create
    )
    with caplog.at_level(logging.ERROR):
        with pytest.raises(llm_api.LLMModelNotFoundError) as excinfo:
            asyncio.run(
                llm_api.generate_reply(
                    [{"role": "user", "content": "hello"}]
                )
            )
    assert excinfo.value.requested_model == ACTIVE_MODEL
    assert f"requested model={ACTIVE_MODEL}" in caplog.text


class _FakeChannel:
    def __init__(self):
        self.sent: list[str] = []

    async def send(self, text: str):
        self.sent.append(text)


def test_ready_404_does_not_send_loading_reply(monkeypatch):
    monkeypatch.setattr(main, "get_character", lambda: "DEEPSEEK")
    bot = main.VrSuiteBot.__new__(main.VrSuiteBot)
    bot._wakeup_loading = False
    bot._sniff_failures = 0
    sniff_calls: list[bool] = []

    async def fake_sniff(*args, **kwargs):
        sniff_calls.append(True)
        return llama_swap.WakeupDecision(
            "switch", character="DEEPSEEK", model_id=ACTIVE_MODEL,
        )

    bot._sniff_once = fake_sniff
    channel = _FakeChannel()
    error = llm_api.LLMModelNotFoundError(
        ACTIVE_MODEL,
        "Error code: 404 - no router for requested model",
    )
    asyncio.run(bot._reply_llm_failure(channel, "DEEPSEEK", error))
    assert sniff_calls == [True]
    assert channel.sent == [main.LLM_ERROR_REPLY]
    assert main.LOADING_REPLY not in channel.sent


def test_timeout_still_uses_loading_reply(monkeypatch):
    monkeypatch.setattr(main, "get_character", lambda: "DEEPSEEK")
    bot = main.VrSuiteBot.__new__(main.VrSuiteBot)
    bot._wakeup_loading = False
    bot._sniff_failures = 0
    channel = _FakeChannel()
    error = llm_api.LLMTimeoutError(
        ACTIVE_MODEL, "connection timed out",
    )
    asyncio.run(bot._reply_llm_failure(channel, "DEEPSEEK", error))
    assert channel.sent == [main.LOADING_REPLY]

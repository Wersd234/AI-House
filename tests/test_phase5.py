"""Phase 5 tests: llama-swap empty-GPU auto-wakeup and dormant control."""

import asyncio
from types import SimpleNamespace

import commands
import llama_swap
import state
from llama_swap import (
    AutoWakeupController, RunningModel, RunningProbe,
    classify_running, is_virtual_alias, parse_running_payload,
)


def test_running_parser_filters_aliases_and_non_chat():
    models = parse_running_payload({
        "running": [
            {"id": "current", "state": "ready"},
            {"id": "nomic-embed-text", "state": "ready"},
            {"id": "qwen4-35b", "state": "ready"},
        ]
    })
    assert classify_running(models) == ("QWEN", "qwen4-35b")
    assert is_virtual_alias("current")
    assert is_virtual_alias("current/qwen")


def test_empty_running_triggers_wakeup_with_default_model_once():
    wakes = []

    async def fake_wake(model_id):
        wakes.append(model_id)
        return True

    async def scenario():
        controller = AutoWakeupController(
            enabled=True,
            default_model="qwen4-35b",
            cooldown_sec=60,
            failure_limit=3,
            now_fn=lambda: 1000.0,
            wake_fn=fake_wake,
        )
        empty = RunningProbe("ok", ())
        decision = await controller.handle_probe(empty)
        assert decision.action == "wake_requested"
        assert decision.model_id == "qwen4-35b"
        await controller.wait_for_wake()
        assert wakes == ["qwen4-35b"]
        assert "current" not in wakes

        # Immediate second cycle stays in cooldown and does not re-wake.
        second = await controller.handle_probe(empty)
        assert second.action == "cooldown"
        assert wakes == ["qwen4-35b"]

    asyncio.run(scenario())


def test_empty_default_model_discovers_non_current_qwen():
    wakes = []

    async def fake_wake(model_id):
        wakes.append(model_id)
        return True

    async def fake_discover():
        return "qwen4-35b"

    async def scenario():
        controller = AutoWakeupController(
            enabled=True,
            default_model="current",
            cooldown_sec=60,
            discover_fn=fake_discover,
            wake_fn=fake_wake,
        )
        decision = await controller.handle_probe(RunningProbe("ok", ()))
        assert decision.action == "wake_requested"
        assert decision.model_id == "qwen4-35b"
        await controller.wait_for_wake()
        assert wakes == ["qwen4-35b"]

    asyncio.run(scenario())


def test_loading_and_inflight_wake_do_not_repeat():
    wakes = []

    async def fake_wake(model_id):
        wakes.append(model_id)
        await asyncio.Event().wait()
        return True

    async def scenario():
        controller = AutoWakeupController(
            enabled=True,
            default_model="qwen4-35b",
            cooldown_sec=60,
            failure_limit=3,
            now_fn=lambda: 1000.0,
            wake_fn=fake_wake,
        )
        starting = RunningProbe(
            "ok", (RunningModel("qwen4-35b", "starting"),)
        )
        decision = await controller.handle_probe(starting)
        assert decision.action == "loading"
        assert wakes == []

        empty = RunningProbe("ok", ())
        first = await controller.handle_probe(empty)
        assert first.action == "wake_requested"
        await asyncio.sleep(0)
        in_flight = await controller.handle_probe(empty)
        assert in_flight.action == "wake_in_flight"
        assert wakes == ["qwen4-35b"]
        task = controller._wake_task
        await controller.cancel_pending()
        if task is not None:
            try:
                await task
            except asyncio.CancelledError:
                pass

    asyncio.run(scenario())


def test_failed_wakeup_circuit_breaker_after_three_attempts():
    wakes = []

    async def fake_wake(model_id):
        wakes.append(model_id)
        return False

    async def scenario():
        controller = AutoWakeupController(
            enabled=True,
            default_model="qwen4-35b",
            cooldown_sec=0,
            failure_limit=3,
            now_fn=lambda: 1000.0,
            wake_fn=fake_wake,
        )
        empty = RunningProbe("ok", ())
        for expected in range(3):
            decision = await controller.handle_probe(empty)
            assert decision.action == "wake_requested"
            await controller.wait_for_wake()
            assert len(wakes) == expected + 1
        circuit = await controller.handle_probe(empty)
        assert circuit.action == "circuit_open"
        assert len(wakes) == 3

    asyncio.run(scenario())


def test_unreachable_or_dormant_never_wakes():
    wakes = []

    async def fake_wake(model_id):
        wakes.append(model_id)
        return True

    async def scenario():
        controller = AutoWakeupController(
            enabled=True,
            default_model="qwen4-35b",
            cooldown_sec=0,
            wake_fn=fake_wake,
        )
        unreachable = await controller.handle_probe(
            RunningProbe("unreachable", error="connection refused")
        )
        assert unreachable.action == "unreachable"
        dormant = await controller.handle_probe(
            RunningProbe("ok", ()), dormant=True
        )
        assert dormant.action == "dormant"
        direct = await controller.handle_probe(RunningProbe("not_found"))
        assert direct.action == "not_found"
        assert wakes == []

    asyncio.run(scenario())


def test_wakeup_command_resets_dormant_and_forces_wake(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE_FILE", str(tmp_path / "state.json"))
    wakes = []

    async def fake_wake(model_id):
        wakes.append(model_id)
        return True

    async def scenario():
        state.set_dormant_mode(True)
        assert state.get_dormant_mode() is True
        controller = AutoWakeupController(
            enabled=False,
            default_model="qwen4-35b",
            cooldown_sec=600,
            wake_fn=fake_wake,
        )
        dormant = await controller.handle_probe(
            RunningProbe("ok", ()), dormant=True
        )
        assert dormant.action == "dormant"

        state.set_dormant_mode(False)
        assert state.get_dormant_mode() is False
        forced = await controller.handle_probe(
            RunningProbe("ok", ()), dormant=False, force=True
        )
        assert forced.action == "wake_requested"
        await controller.wait_for_wake()
        assert wakes == ["qwen4-35b"]

    asyncio.run(scenario())


def test_dormant_wakeup_permission_host_or_admin(monkeypatch):
    monkeypatch.setattr(commands, "HOST_USER_IDS", ["12345"])

    host = SimpleNamespace(
        user=SimpleNamespace(id=12345, guild_permissions=None)
    )
    admin = SimpleNamespace(
        user=SimpleNamespace(
            id=99999,
            guild_permissions=SimpleNamespace(manage_guild=True),
        )
    )
    normal = SimpleNamespace(
        user=SimpleNamespace(
            id=77777,
            guild_permissions=SimpleNamespace(manage_guild=False),
        )
    )
    assert commands._is_privileged(host) is True
    assert commands._is_privileged(admin) is True
    assert commands._is_privileged(normal) is False


def test_wakeup_post_is_minimal_and_rejects_current(monkeypatch):
    captured = {}

    class FakeResponse:
        status_code = 200

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None):
            captured["url"] = url
            captured["json"] = json
            captured["headers"] = headers
            return FakeResponse()

    monkeypatch.setattr(
        llama_swap.httpx, "AsyncClient", lambda *a, **k: FakeClient()
    )
    assert asyncio.run(llama_swap.wakeup_model("current")) is False
    assert captured == {}
    assert asyncio.run(llama_swap.wakeup_model("qwen4-35b")) is True
    assert captured["json"]["model"] == "qwen4-35b"
    assert captured["json"]["messages"] == [
        {"role": "user", "content": "."}
    ]
    assert captured["json"]["max_tokens"] == 1
    assert captured["json"]["stream"] is False

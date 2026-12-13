import asyncio
from types import SimpleNamespace

from src.llm import client as llm_client
from src.llm.client import LLMClient, is_rate_limit_error
from src.pipeline.adaptive_concurrency import AdaptiveConcurrencyGate
from src.pipeline.review_pipeline import _make_rate_limit_callback


def test_adaptive_gate_reduces_limit_without_exceeding_active_requests():
    async def scenario():
        gate = AdaptiveConcurrencyGate(3)
        await gate.acquire()
        await gate.acquire()
        await gate.acquire()
        assert gate.limit == 3

        await gate.reduce_limit()
        assert gate.limit == 2
        waiting = asyncio.create_task(gate.acquire())
        await asyncio.sleep(0)
        assert not waiting.done()

        await gate.release()
        await asyncio.sleep(0)
        assert not waiting.done()
        await gate.release()
        await asyncio.sleep(0)
        assert waiting.done()
        waiting.result()
        await gate.release()
        await gate.release()

    asyncio.run(scenario())


def test_rate_limit_callback_reduces_gate_immediately():
    async def scenario():
        gate = AdaptiveConcurrencyGate(3)
        callback = _make_rate_limit_callback("session", gate)
        await callback()
        assert gate.limit == 2

    asyncio.run(scenario())


def test_llm_client_notifies_gate_on_first_429_before_retry(monkeypatch):
    calls = []
    notifications = []

    class Completions:
        async def create(self, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise RuntimeError("Error code: 429 Too Many Requests")
            return SimpleNamespace(
                choices=[SimpleNamespace(
                    message=SimpleNamespace(content="完成", reasoning_content=""),
                    finish_reason="stop",
                )],
                usage=None,
            )

    async def no_wait(_seconds):
        return None

    config = SimpleNamespace(
        api_key="test", base_url="https://example.com", timeout=1, model="test",
        max_retries=2, max_tokens=100, thinking_enabled=False, temperature=0.2,
        reasoning_effort="low",
    )
    client = LLMClient(config)
    client._async = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))
    monkeypatch.setattr(llm_client.asyncio, "sleep", no_wait)

    async def notify():
        notifications.append("called")

    assert is_rate_limit_error("HTTP 429 rate limit")
    assert asyncio.run(client.achat("prompt", on_rate_limit=notify)) == "完成"
    assert len(calls) == 2
    assert notifications == ["called"]


def test_gate_recovers_after_stable_successes():
    async def scenario():
        gate = AdaptiveConcurrencyGate(
            3,
            recovery_successes=2,
            recovery_cooldown_seconds=0,
            reduction_debounce_seconds=0,
        )
        await gate.reduce_limit()
        assert gate.limit == 2
        assert await gate.note_success() == 2
        assert await gate.note_success() == 3
        assert gate.limit == 3

    asyncio.run(scenario())


def test_simultaneous_429s_reduce_one_level_per_wave():
    async def scenario():
        gate = AdaptiveConcurrencyGate(4, reduction_debounce_seconds=3)
        limits = await asyncio.gather(*(gate.reduce_limit() for _ in range(4)))
        assert limits == [3, 3, 3, 3]

    asyncio.run(scenario())


def test_rate_limit_error_uses_http_status_before_message():
    error = SimpleNamespace(status_code=429)
    assert is_rate_limit_error(error)

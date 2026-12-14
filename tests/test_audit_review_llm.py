"""LLM 客户端响应解析与重试测试。"""

from types import SimpleNamespace

import httpx
import pytest

import src.security.audit_review.llm as llm_module
from src.core.config import AuditLLMReviewConfig
from src.security.audit_review.constants import (
    _TRANSIENT_ATTEMPTS,
    DEFAULT_VERDICT_CONFIDENCE,
)
from src.security.audit_review.llm import call_llm_json, post_chat
from src.security.audit_review.metrics import AuditRecord, current_audit
from src.security.audit_review.prompt import SYSTEM_PROMPT, LLMReviewError
from src.security.audit_review.queue import _RateLimiter


def _review_config(**overrides) -> AuditLLMReviewConfig:
    values = {
        "model": "test-model",
        "base_url": "https://llm.example/v1",
        "api_key": "test-key",
        "max_output_tokens": 64,
        "timeout": 5.0,
        "slow_llm_seconds": 30.0,
    }
    values.update(overrides)
    return AuditLLMReviewConfig(**values)


def _status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://llm.example/v1/chat/completions")
    response = httpx.Response(status, request=request, text="boom")
    return httpx.HTTPStatusError("boom", request=request, response=response)


@pytest.fixture
def no_backoff(monkeypatch):
    """把退避 sleep 变成空操作，避免测试真的等待 3/6 秒。"""

    async def _sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(llm_module, "asyncio", SimpleNamespace(sleep=_sleep))


class TestCallLLM:
    @pytest.mark.asyncio
    async def test_call_llm_uses_system_prompt(self):
        captured: dict[str, str] = {}

        async def fake_post(client, limiter, messages):
            captured["system"] = messages[0]["content"]
            return '{"findings":[{"index":1,"is_vulnerability":true,"reason":"x"}]}'

        verdicts = await call_llm_json(
            None,
            _RateLimiter(rpm=0, tpm=0),
            "prompt",
            1,
            post=fake_post,
        )
        assert captured["system"] == SYSTEM_PROMPT
        assert verdicts[0]["is_vulnerability"] is True
        assert verdicts[0]["confidence"] == DEFAULT_VERDICT_CONFIDENCE

    @pytest.mark.asyncio
    async def test_invalid_json_retries_with_reminder(self):
        calls: list[list[dict[str, str]]] = []

        async def fake_post(client, limiter, messages):
            calls.append(messages)
            if len(calls) == 1:
                return "not json"
            return '{"findings":[{"index":1,"is_vulnerability":false,"reason":"y"}]}'

        verdicts = await call_llm_json(
            None, _RateLimiter(rpm=0, tpm=0), "prompt", 1, post=fake_post
        )
        assert len(calls) == 2
        assert calls[1][1]["content"].startswith("prompt")
        assert calls[1][1]["content"] != "prompt"
        assert verdicts[0]["is_vulnerability"] is False

    @pytest.mark.asyncio
    async def test_invalid_json_after_reminder_raises(self):
        async def fake_post(client, limiter, messages):
            return "still not json"

        with pytest.raises(LLMReviewError, match="still invalid"):
            await call_llm_json(
                None, _RateLimiter(rpm=0, tpm=0), "prompt", 1, post=fake_post
            )

    @pytest.mark.asyncio
    async def test_empty_verdicts_after_reminder_raises_when_findings_expected(self):
        async def fake_post(client, limiter, messages):
            return '{"findings":[]}'

        with pytest.raises(LLMReviewError, match="no verdicts"):
            await call_llm_json(
                None, _RateLimiter(rpm=0, tpm=0), "prompt", 2, post=fake_post
            )

    @pytest.mark.asyncio
    async def test_empty_verdicts_tolerated_when_nothing_expected(self):
        async def fake_post(client, limiter, messages):
            return '{"findings":[]}'

        assert (
            await call_llm_json(
                None, _RateLimiter(rpm=0, tpm=0), "prompt", 0, post=fake_post
            )
            == []
        )


class TestPostChat:
    @pytest.mark.asyncio
    async def test_success_returns_content(self, monkeypatch):
        captured: dict[str, object] = {}

        async def fake_completion(messages, **kwargs):
            captured.update(kwargs)
            captured["messages"] = messages
            return "content"

        monkeypatch.setattr(llm_module, "chat_completion", fake_completion)
        result = await post_chat(
            None,
            _RateLimiter(rpm=0, tpm=0),
            config=_review_config(),
            api_key="k",
            messages=[{"role": "user", "content": "hi"}],
        )
        assert result == "content"
        assert captured["model"] == "test-model"
        assert captured["response_format"] == {"type": "json_object"}

    @pytest.mark.asyncio
    async def test_success_records_call_metrics(self, monkeypatch):
        async def fake_completion(messages, **kwargs):
            return "{}"

        monkeypatch.setattr(llm_module, "chat_completion", fake_completion)
        record = AuditRecord(audit_id="a1")
        token = current_audit.set(record)
        try:
            await post_chat(
                None,
                _RateLimiter(rpm=0, tpm=0),
                config=_review_config(),
                api_key="k",
                messages=[{"role": "user", "content": "x" * 40}],
            )
        finally:
            current_audit.reset(token)
        assert record.llm_calls == 1
        assert record.estimated_tokens > 0

    @pytest.mark.asyncio
    async def test_slow_call_is_flagged(self, monkeypatch):
        timestamps = iter([0.0, 10.0])

        async def fake_completion(messages, **kwargs):
            return "{}"

        monkeypatch.setattr(llm_module, "chat_completion", fake_completion)
        # 只替换 llm 模块看到的 time，避免干扰事件循环自身的 monotonic 调用
        monkeypatch.setattr(
            llm_module,
            "time",
            SimpleNamespace(monotonic=lambda: next(timestamps)),
        )
        record = AuditRecord(audit_id="a1")
        token = current_audit.set(record)
        try:
            await post_chat(
                None,
                _RateLimiter(rpm=0, tpm=0),
                config=_review_config(slow_llm_seconds=1.0),
                api_key="k",
                messages=[{"role": "user", "content": "hi"}],
            )
        finally:
            current_audit.reset(token)
        assert record.slow_llm_calls == 1
        assert record.llm_seconds == pytest.approx(10.0)

    @pytest.mark.asyncio
    async def test_non_retryable_status_raises_immediately(self, monkeypatch, no_backoff):
        attempts = []

        async def fake_completion(messages, **kwargs):
            attempts.append(1)
            raise _status_error(400)

        monkeypatch.setattr(llm_module, "chat_completion", fake_completion)
        with pytest.raises(LLMReviewError, match="HTTP 400"):
            await post_chat(
                None,
                _RateLimiter(rpm=0, tpm=0),
                config=_review_config(),
                api_key="k",
                messages=[{"role": "user", "content": "hi"}],
            )
        assert len(attempts) == 1

    @pytest.mark.asyncio
    async def test_retryable_status_retries_then_succeeds(self, monkeypatch, no_backoff):
        attempts = []

        async def fake_completion(messages, **kwargs):
            attempts.append(1)
            if len(attempts) == 1:
                raise _status_error(429)
            return "ok"

        monkeypatch.setattr(llm_module, "chat_completion", fake_completion)
        record = AuditRecord(audit_id="a1")
        token = current_audit.set(record)
        try:
            assert (
                await post_chat(
                    None,
                    _RateLimiter(rpm=0, tpm=0),
                    config=_review_config(),
                    api_key="k",
                    messages=[{"role": "user", "content": "hi"}],
                )
                == "ok"
            )
        finally:
            current_audit.reset(token)
        assert len(attempts) == 2
        assert record.llm_retries == 1

    @pytest.mark.asyncio
    async def test_transport_errors_exhaust_attempts(self, monkeypatch, no_backoff):
        async def fake_completion(messages, **kwargs):
            raise httpx.ConnectTimeout("timeout")

        monkeypatch.setattr(llm_module, "chat_completion", fake_completion)
        with pytest.raises(LLMReviewError, match="after retries"):
            await post_chat(
                None,
                _RateLimiter(rpm=0, tpm=0),
                config=_review_config(),
                api_key="k",
                messages=[{"role": "user", "content": "hi"}],
            )
        assert _TRANSIENT_ATTEMPTS == 3

    @pytest.mark.asyncio
    async def test_value_error_is_treated_as_transient(self, monkeypatch, no_backoff):
        attempts = []

        async def fake_completion(messages, **kwargs):
            attempts.append(1)
            if len(attempts) == 1:
                raise ValueError("Expecting value: line 1 column 1")
            return "ok"

        monkeypatch.setattr(llm_module, "chat_completion", fake_completion)
        assert (
            await post_chat(
                None,
                _RateLimiter(rpm=0, tpm=0),
                config=_review_config(),
                api_key="k",
                messages=[{"role": "user", "content": "hi"}],
            )
            == "ok"
        )
        assert len(attempts) == 2

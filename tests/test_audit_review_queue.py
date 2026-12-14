"""限流器与定时时间计算原语测试。"""

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

import src.security.audit_review.queue as queue_module
from src.core.scheduling import (
    next_daily,
    parse_hhmm,
    resolve_window,
)
from src.security.audit_review.queue import _RateLimiter


class TestWindow:
    def test_parse_hhmm(self):
        assert parse_hhmm("02:00") == (2, 0)
        assert parse_hhmm("08:30") == (8, 30)

    @pytest.mark.parametrize("value", ["", "2", "24:00", "02:60", "aa:bb"])
    def test_parse_hhmm_invalid(self, value):
        with pytest.raises(ValueError):
            parse_hhmm(value)

    def test_resolve_window_inside(self):
        window = resolve_window(datetime(2026, 10, 29, 3, 0), (2, 0), (8, 0))
        assert window == (datetime(2026, 10, 29, 2, 0), datetime(2026, 10, 29, 8, 0))

    def test_resolve_window_outside(self):
        assert resolve_window(datetime(2026, 10, 29, 9, 0), (2, 0), (8, 0)) is None
        assert resolve_window(datetime(2026, 10, 29, 1, 59), (2, 0), (8, 0)) is None

    def test_next_daily(self):
        assert next_daily(datetime(2026, 10, 29, 9, 0), (2, 0)) == datetime(
            2026, 10, 30, 2, 0
        )
        assert next_daily(datetime(2026, 10, 29, 1, 0), (2, 0)) == datetime(
            2026, 10, 29, 2, 0
        )


class _FakeClock:
    """用可控时钟替代真实时间，避免限流测试真的等待 60 秒。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    # 只替换 queue 模块看到的 time/asyncio，避免影响整个进程的事件循环
    fake = _FakeClock()
    monkeypatch.setattr(queue_module, "time", SimpleNamespace(monotonic=fake.monotonic))
    monkeypatch.setattr(
        queue_module,
        "asyncio",
        SimpleNamespace(sleep=fake.sleep, Lock=asyncio.Lock),
    )
    return fake


class TestRateLimiter:
    @pytest.mark.asyncio
    async def test_unlimited_returns_without_recording(self, clock):
        limiter = _RateLimiter(rpm=0, tpm=0)
        await limiter.acquire(100)
        assert limiter.total_wait_seconds == 0.0
        assert limiter.wait_events == 0

    @pytest.mark.asyncio
    async def test_tokens_clamped_to_tpm_and_minimum_one(self, clock):
        # 超过窗口预算的请求按 tpm 截断，避免单次调用直接击穿配额
        clamped = _RateLimiter(rpm=0, tpm=3)
        await clamped.acquire(100)
        assert [tokens for _, tokens in clamped._events] == [3]

        floored = _RateLimiter(rpm=0, tpm=5)
        await floored.acquire(0)
        assert [tokens for _, tokens in floored._events] == [1]
        assert clock.sleeps == []

    @pytest.mark.asyncio
    async def test_rpm_window_blocks_until_oldest_event_expires(self, clock):
        limiter = _RateLimiter(rpm=2, tpm=0)
        await limiter.acquire(1)
        await limiter.acquire(1)
        assert clock.sleeps == []

        await limiter.acquire(1)
        assert clock.now == pytest.approx(1060.0)
        assert limiter.wait_events == 1
        assert limiter.total_wait_seconds == pytest.approx(60.0)
        # 默认 slow_wait_seconds=30，等待 60s 记为慢等待
        assert limiter.slow_wait_events == 1
        assert len(limiter._events) == 1

    @pytest.mark.asyncio
    async def test_tpm_budget_blocks_when_used_plus_tokens_exceeds_limit(self, clock):
        limiter = _RateLimiter(rpm=0, tpm=10)
        await limiter.acquire(10)
        assert clock.sleeps == []

        await limiter.acquire(5)
        assert clock.now == pytest.approx(1060.0)
        # 过窗口后重新累计，只保留本次预算
        assert [tokens for _, tokens in limiter._events] == [5]
        assert limiter.wait_events == 1

    @pytest.mark.asyncio
    async def test_fast_wait_is_counted_but_not_marked_slow(self, clock):
        limiter = _RateLimiter(rpm=1, tpm=0, slow_wait_seconds=100.0)
        await limiter.acquire(1)
        await limiter.acquire(1)
        assert limiter.wait_events == 1
        assert limiter.slow_wait_events == 0

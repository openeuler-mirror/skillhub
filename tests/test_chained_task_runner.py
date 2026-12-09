from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from src.jobs.chained_task_runner import ChainedTaskRunner

Round = Callable[[datetime | None], Awaitable[Any]]


class _Scheduler(ChainedTaskRunner):
    def __init__(
        self,
        upstream: asyncio.Event | None,
        run: Round,
        *,
        worker: Any | None = None,
        emit_round_done: bool = True,
        allow_no_upstream: bool = False,
        enforce_timeout: bool = True,
    ) -> None:
        super().__init__(
            upstream_done=upstream,
            worker=worker,
            logger=logging.getLogger(__name__),
            log_prefix="[Test]",
            emit_round_done=emit_round_done,
            allow_no_upstream=allow_no_upstream,
            enforce_timeout=enforce_timeout,
        )
        self._run = run

    async def _run_round(self, deadline: datetime | None) -> Any:
        return await self._run(deadline)


async def _wait_until(predicate: Callable[[], bool]) -> None:
    for _ in range(100):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition was not reached")


@pytest.mark.asyncio
async def test_start_is_idempotent_and_stop_releases_downstream():
    scheduler = _Scheduler(asyncio.Event(), _noop)

    await scheduler.start()
    task = scheduler._task
    await scheduler.start()

    assert scheduler._task is task
    await scheduler.stop()
    assert scheduler._task is None
    assert scheduler._running is False
    assert scheduler.round_done.is_set()


@pytest.mark.asyncio
async def test_one_upstream_signal_runs_one_round_and_is_cleared():
    upstream = asyncio.Event()
    calls: list[datetime | None] = []

    async def run(deadline: datetime | None) -> None:
        calls.append(deadline)

    scheduler = _Scheduler(upstream, run)
    await scheduler.start()
    upstream.set()
    await _wait_until(lambda: len(calls) == 1)

    assert upstream.is_set() is False
    assert scheduler.round_done.is_set()
    await scheduler.stop()


@pytest.mark.asyncio
async def test_startup_round_runs_then_timed_round_skips_past_deadline():
    upstream = asyncio.Event()
    upstream.set()
    run_count = 0
    now = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)
    worker = SimpleNamespace(start_time="00:00", end_time="08:00", timezone="UTC")

    async def run(deadline: datetime | None) -> None:
        nonlocal run_count
        run_count += 1

    scheduler = _Scheduler(upstream, run, worker=worker)
    scheduler._now = lambda: now  # type: ignore[method-assign]
    await scheduler.start()
    # 启动补跑轮不受 end_time 截止，应真正执行。
    await _wait_until(lambda: run_count == 1)
    await _wait_until(scheduler.round_done.is_set)

    # 定时轮已过 end_time，应跳过并通知下游。
    scheduler.round_done.clear()
    upstream.set()
    await _wait_until(scheduler.round_done.is_set)

    assert run_count == 1
    await scheduler.stop()


@pytest.mark.asyncio
async def test_timeout_cancels_timed_round_and_notifies_downstream():
    upstream = asyncio.Event()
    upstream.set()
    cancelled = asyncio.Event()
    call_count = 0

    async def run(deadline: datetime | None) -> None:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return  # 启动补跑轮快速结束
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    scheduler = _Scheduler(upstream, run)
    scheduler._round_deadline = (  # type: ignore[method-assign]
        lambda: datetime.now(timezone.utc) + timedelta(milliseconds=10)
    )
    scheduler._now = lambda: datetime.now(timezone.utc)  # type: ignore[method-assign]
    await scheduler.start()
    await _wait_until(lambda: call_count == 1)
    await _wait_until(scheduler.round_done.is_set)

    # 定时轮剩余窗口仅 10ms，超时应取消 sleep(10)。
    scheduler.round_done.clear()
    upstream.set()
    await asyncio.wait_for(scheduler.round_done.wait(), timeout=1)

    assert cancelled.is_set()
    await scheduler.stop()


@pytest.mark.asyncio
async def test_exception_isolated_and_next_signal_runs_again():
    upstream = asyncio.Event()
    calls = 0

    async def run(deadline: datetime | None) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("first round failed")

    scheduler = _Scheduler(upstream, run)
    await scheduler.start()
    upstream.set()
    await _wait_until(lambda: calls == 1)
    upstream.set()
    await _wait_until(lambda: calls == 2)

    assert scheduler._task is not None
    assert not scheduler._task.done()
    await scheduler.stop()


@pytest.mark.asyncio
async def test_no_downstream_event_and_one_shot_without_upstream():
    calls = 0

    async def run(deadline: datetime | None) -> None:
        nonlocal calls
        calls += 1

    scheduler = _Scheduler(
        None,
        run,
        emit_round_done=False,
        allow_no_upstream=True,
        enforce_timeout=False,
    )
    await scheduler.start()
    await asyncio.wait_for(scheduler._task, timeout=1)

    assert calls == 1
    assert not hasattr(scheduler, "round_done")
    await scheduler.stop()


async def _noop(deadline: datetime | None) -> None:
    return None

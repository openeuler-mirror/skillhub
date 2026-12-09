"""Worker 定时任务链的通用调度生命周期。"""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any

from src.core.config import WorkerConfig
from src.core.scheduling import now_in, parse_hhmm, resolve_timezone, window_deadline


class ChainedTaskRunner(ABC):
    """消费上游完成信号并串行执行单轮任务。

    子类只实现单轮业务逻辑；本类统一处理启动停止、任务链信号、worker
    截止时间、超时取消、异常隔离和下游完成通知。
    """

    def __init__(
        self,
        *,
        upstream_done: asyncio.Event | None,
        worker: WorkerConfig | None,
        logger: logging.Logger | logging.LoggerAdapter[Any],
        log_prefix: str = "",
        emit_round_done: bool = True,
        allow_no_upstream: bool = False,
        enforce_timeout: bool = True,
    ) -> None:
        if upstream_done is None and not allow_no_upstream:
            raise ValueError("upstream_done is required")

        self._upstream_done = upstream_done
        self._logger = logger
        self._log_prefix = log_prefix
        self._enforce_timeout = enforce_timeout
        self._running = False
        self._task: asyncio.Task[None] | None = None

        self._start = parse_hhmm(worker.start_time) if worker is not None else None
        self._end_time = worker.end_time if worker is not None else None
        self._end: tuple[int, int] | None = None
        self._tz = resolve_timezone(worker.timezone) if worker is not None else None

        if emit_round_done:
            self.round_done = asyncio.Event()

    async def start(self) -> None:
        """启动后台循环；重复调用幂等。"""
        if self._running:
            return
        self._ensure_schedule()
        self._running = True
        self._task = asyncio.create_task(self._loop())
        self._on_started()

    async def stop(self) -> None:
        """取消后台循环，并释放可能正在等待本任务的下游。"""
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        round_done = getattr(self, "round_done", None)
        if round_done is not None:
            round_done.set()
        self._on_stopped()

    def _now(self) -> datetime:
        if self._tz is None:
            raise RuntimeError("worker timezone is not configured")
        return now_in(self._tz)

    def _round_deadline(self) -> datetime | None:
        """返回本轮绝对截止时刻；未提供 worker 配置时不限制。"""
        self._ensure_schedule()
        if self._start is None or self._end is None or self._tz is None:
            return None
        now = self._now()
        return window_deadline(now, self._start, self._end)

    def _ensure_schedule(self) -> None:
        if self._end is None and self._end_time is not None:
            self._end = parse_hhmm(self._end_time)

    async def _loop(self) -> None:
        first_round = True
        while self._running:
            if self._upstream_done is not None:
                await self._upstream_done.wait()
                if not self._running:
                    return
                self._upstream_done.clear()

            # 启动后的第一轮是「补跑」，不受 worker.end_time 截止；
            # 之后的定时轮才受截止约束。
            if first_round:
                deadline = None
                first_round = False
            else:
                deadline = self._round_deadline()
            remaining = (deadline - self._now()).total_seconds() if deadline is not None else None
            try:
                if remaining is not None and remaining <= 0:
                    self._log_past_deadline()
                elif remaining is not None and self._enforce_timeout:
                    await asyncio.wait_for(self._run_round(deadline), timeout=remaining)
                else:
                    await self._run_round(deadline)
            except asyncio.TimeoutError:
                self._log_timeout()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self._on_round_error(exc)
            finally:
                round_done = getattr(self, "round_done", None)
                if round_done is not None:
                    round_done.set()

            if self._upstream_done is None:
                return

    @abstractmethod
    async def _run_round(self, deadline: datetime | None) -> Any:
        """执行一轮业务逻辑。"""

    def _on_started(self) -> None:
        self._logger.info("%s scheduler started (background task)", self._log_prefix)

    def _on_stopped(self) -> None:
        self._logger.info("%s scheduler stopped", self._log_prefix)

    async def _on_round_error(self, exc: Exception) -> None:
        self._logger.exception("%s round failed", self._log_prefix, exc_info=exc)

    def _log_past_deadline(self) -> None:
        if self._end is None:
            return
        self._logger.info(
            "%s skipped: past worker.end_time %02d:%02d",
            self._log_prefix,
            self._end[0],
            self._end[1],
        )

    def _log_timeout(self) -> None:
        if self._end is None:
            return
        self._logger.warning(
            "%s round stopped at worker.end_time %02d:%02d",
            self._log_prefix,
            self._end[0],
            self._end[1],
        )

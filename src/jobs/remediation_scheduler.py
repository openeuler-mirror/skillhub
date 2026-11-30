"""remediation 补齐调度器：discover 每轮结束后触发一轮补齐。

衍生字段缺口（security 风险分 / category 分类 / embedding 向量）由
``src/jobs/remediation/__init__.py`` 统一补跑。本任务作为独立后台循环，监听
``DiscoverScheduler.round_done`` 信号：每轮 discover 结束后（无论成功/失败/
被取消）触发一次 ``run_remediation_and_save()``，结果单独落盘
``remediation-<ts>.json``（不并入 discover 结果文件）。

CLI（skillcrawler）本次不跑 remediation，独立命令留待后续复用
``run_remediation_and_save()`` 补充。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from src.jobs.remediation import run_remediation_and_save

logger = logging.getLogger(__name__)
LOG_PREFIX = "[Remediation]"


class RemediationScheduler:
    """discover 每轮结束后触发一轮补齐的后台任务。

    - ``_discover_round_done``：DiscoverScheduler 每轮结束都会 set 的信号；本
      任务消费后 clear，下轮结束再次 set。clear 在运行前完成，若运行期间再有一轮
      结束（discover 每轮之间隔一天，实际不会发生），信号也不会被吞（处理完会
      回到 wait 继续等待）。
    - ``round_done``：本调度器每轮补齐结束都会 set 的信号，供 license 全量重判
      调度器消费（每轮 set，消费者 clear）。
    """

    def __init__(self, discover_round_done: asyncio.Event):
        self._discover_round_done = discover_round_done
        self._running = False
        self._task: asyncio.Task[None] | None = None
        # 本调度器首轮补齐结束信号：供依赖其完成后启动的后台任务（如 LLM
        # 审核）等待；区别于注入的 discover 每轮信号 _discover_round_done。
        self.first_round_done = asyncio.Event()
        # 本调度器每轮补齐结束信号：供 license 全量重判调度器消费（每轮 set，
        # 消费者 clear）；区别于首轮信号 first_round_done。
        self.round_done = asyncio.Event()

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop())
        logger.info("%s scheduler started", LOG_PREFIX)

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        # 释放等待者：停机可能取消尚未运行任何补齐的循环，置位首轮 / 每轮信号
        # 避免等待方挂起。
        self.first_round_done.set()
        self.round_done.set()
        logger.info("%s scheduler stopped", LOG_PREFIX)

    async def _loop(self) -> None:
        while self._running:
            await self._discover_round_done.wait()
            if not self._running:
                return
            self._discover_round_done.clear()
            try:
                await run_remediation_and_save()
            except asyncio.CancelledError:
                raise
            except Exception:
                # 单轮失败不退出调度器：记录后等待下一轮 discover 结束
                logger.exception("%s round failed", LOG_PREFIX)
            finally:
                # 首轮（无论成功 / 异常 / 被取消）一旦结束即释放等待者；
                # Event.set 幂等，后续每轮重复设置无副作用。
                self.first_round_done.set()
                # 每轮结束（无论成功 / 异常）释放 license 全量重判等待者。
                self.round_done.set()


async def start_remediation_scheduler(
    discover_scheduler: Any,
) -> RemediationScheduler | None:
    """创建并启动 remediation 补齐调度器；discover 未启用时返回 None。

    不新增独立开关，跟随 ``discover_scheduler.enabled``：discover 关闭后
    remediation 不再有触发源，单独运行也无意义。返回的调度器由 worker 持有，
    关闭时调用 ``stop``。
    """
    if discover_scheduler is None:
        logger.info("%s disabled (discover_scheduler not started)", LOG_PREFIX)
        return None
    scheduler = RemediationScheduler(discover_scheduler.round_done)
    await scheduler.start()
    return scheduler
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
from datetime import datetime

from src.core.config import WorkerConfig, get_settings
from src.core.scheduling import now_in
from src.jobs.chained_task_runner import ChainedTaskRunner
from src.jobs.remediation import run_remediation_and_save

logger = logging.getLogger(__name__)
LOG_PREFIX = "[Remediation]"


class RemediationScheduler(ChainedTaskRunner):
    """discover 每轮结束后触发一轮补齐的后台任务。

    - 上游完成信号：DiscoverScheduler 每轮结束都会 set；本任务消费后 clear，
      下轮结束再次 set。clear 在运行前完成，若运行期间再有一轮
      结束（discover 每轮之间隔一天，实际不会发生），信号也不会被吞（处理完会
      回到 wait 继续等待）。
    - ``round_done``：本调度器每轮补齐结束都会 set 的信号，供 license 全量重判
      调度器消费（每轮 set，消费者 clear）。
    """

    def __init__(
        self,
        discover_round_done: asyncio.Event,
        worker: WorkerConfig | None = None,
    ):
        super().__init__(
            upstream_done=discover_round_done,
            worker=worker,
            logger=logger,
            log_prefix=LOG_PREFIX,
        )

    def _now(self) -> datetime:
        return now_in(self._tz)

    async def _run_round(self, deadline: datetime | None) -> dict:
        return await run_remediation_and_save()


async def start_remediation_scheduler(
    upstream_round_done: asyncio.Event | None = None,
) -> RemediationScheduler | None:
    """创建并启动 remediation 补齐调度器；无上游触发源时返回 None。

    开关由 worker 按 ``worker.remediation.enabled`` 判断，触发源为上游每轮
    完成信号（正常情况下是 discover 的 ``round_done``，discover 关闭时直接
    使用定时任务链触发信号）。返回的调度器由 worker 持有，关闭时调用 ``stop``。
    """
    if upstream_round_done is None:
        logger.info("%s disabled (no upstream round_done)", LOG_PREFIX)
        return None
    scheduler = RemediationScheduler(
        upstream_round_done,
        worker=get_settings().worker,
    )
    await scheduler.start()
    return scheduler

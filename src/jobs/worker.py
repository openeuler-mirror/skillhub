"""独立后台 worker 进程。

把原先挂在 API lifespan 里的后台引导链整体迁到本进程（单副本 Deployment），
让 API 变成无状态、可多副本的纯 Web 服务：

- Skillspector 采集器（security.enable_audit 时）
- 一次性迁移 (run_migration)
- 定时任务链（启动立即一轮 + 每天 worker.start_time）：
  discover（含扫描内的 license 增量判定）→ remediation 补齐
  → license 全量重判 → LLM 复核

下游任务是串行链：每个任务等待上一个任务的 ``round_done``，任务关闭则信号
原样透传，等价于「前一个关闭就直接启动下一个」；整条链共用 worker 的统一
触发时刻（``worker.start_time`` / ``worker.timezone``）；除启动补跑轮外，
统一受 ``worker.end_time`` 截止：到点后未开始的任务跳过，执行中的任务中止本轮。
所有任务开关与参数集中在 config.yaml 的 ``worker`` 段。

单任务异常只记录日志不中断后续步骤，CancelledError 直接向上抛出以便干净
停机。

入口：

    python -m src.jobs.worker
"""

from __future__ import annotations

import asyncio
import logging
import logging.handlers
import signal
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from src.ai.embedding import close_embedding_service
from src.ai.translation import close_translation_service
from src.core.config import WorkerConfig, get_settings
from src.core.logging import log_localtime
from src.core.scheduling import next_daily, now_in, parse_hhmm, resolve_timezone
from src.jobs.audit_llm_review_scheduler import start_audit_llm_review_scheduler
from src.jobs.discover_scheduler import start_discover_scheduler
from src.jobs.license_relicensing_scheduler import start_license_relicensing_scheduler
from src.jobs.migration import run_migration
from src.jobs.remediation_scheduler import start_remediation_scheduler
from src.security.detector import start_skillspector_collector

settings = get_settings()
logger = logging.getLogger(__name__)


async def _start_scheduler(
    name: str, starter: Callable[[], Awaitable[Any | None]]
) -> Any | None:
    """启动一个后台调度器：异常只记录日志并返回 None，CancelledError 上抛。"""
    logger.info("[Worker] starting %s", name)
    try:
        scheduler = await starter()
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("[Worker] %s start failed", name)
        return None
    if scheduler is not None:
        logger.info("[Worker] %s started", name)
    return scheduler


class _ScheduledTaskChainTrigger:
    """定时任务链的每日触发器。

    所有任务共用 ``worker.start_time`` / ``worker.timezone``：启动时立即
    补跑一轮（不受 ``worker.end_time`` 截止），之后每天在 ``start_time``
    （按 ``timezone`` 解释）再触发。第一个任务消费该信号，其 ``round_done``
    再依次驱动后续任务。
    """

    def __init__(self, config: WorkerConfig):
        self._tz = resolve_timezone(config.timezone)
        self._start = parse_hhmm(config.start_time)
        self._start_time = config.start_time
        self._timezone = config.timezone
        self._task: asyncio.Task[None] | None = None
        self.tick = asyncio.Event()

    async def start(self) -> None:
        if self._task is not None:
            return
        # 启动即补跑一轮：重启后立即跑，不必等当天定时触发点。
        self.tick.set()
        self._task = asyncio.create_task(self._loop())
        logger.info(
            "[Worker] scheduled task chain trigger started (start_time=%s, timezone=%s)",
            self._start_time,
            self._timezone,
        )

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.info("[Worker] scheduled task chain trigger stopped")

    async def _loop(self) -> None:
        while True:
            now = now_in(self._tz)
            next_run = next_daily(now, self._start)
            wait_seconds = max(0.0, (next_run - now).total_seconds())
            logger.info(
                "[Worker] chain next round at %s %s (in %.0fs)",
                next_run.strftime("%Y-%m-%d %H:%M"),
                self._tz.key,
                wait_seconds,
            )
            await asyncio.sleep(wait_seconds)
            self.tick.set()  # 时间到置位下一轮


def configure_worker_logging() -> None:
    """与 api.main.configure_logging 同一套口径，但日志落在 worker.log。

    worker 与 api 现在是两个独立进程，各自持有独立的 httpx 客户端与文件句柄，
    因此不能共用 api.log（否则轮转时会互相覆盖）。
    """
    level_name = settings.logging.level.strip().upper()
    level = getattr(logging, level_name, logging.INFO)

    root_logger = logging.getLogger()
    root_logger.setLevel(level)
    if not root_logger.handlers:
        root_handler = logging.StreamHandler(sys.stdout)
        root_formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
        root_formatter.converter = log_localtime
        root_handler.setFormatter(root_formatter)
        root_logger.addHandler(root_handler)

    if not any(isinstance(h, logging.FileHandler) for h in root_logger.handlers):
        log_dir = Path(settings.storage.local_path).expanduser().resolve() / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / "worker.log"
        max_bytes = max(0, int(settings.logging.max_bytes))
        backup_count = max(0, int(settings.logging.backup_count))
        if max_bytes > 0:
            file_handler = logging.handlers.RotatingFileHandler(
                log_file,
                maxBytes=max_bytes,
                backupCount=backup_count,
                encoding="utf-8",
            )
        else:
            file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
        file_formatter.converter = log_localtime
        file_handler.setFormatter(file_formatter)
        root_logger.addHandler(file_handler)

    for handler in root_logger.handlers:
        handler.setLevel(level)

    # 压制 SQLAlchemy 池连接/归还及引擎的 DEBUG 日志，与 api 口径一致；
    # 同时压制 httpx/httpcore 的 INFO "HTTP Request" 请求日志（每发一次 HTTP 就一条）。
    for noisy_parent in (
        "httpx", "httpcore",
        "sqlalchemy.pool", "sqlalchemy.engine", "sqlalchemy.orm",
    ):
        logging.getLogger(noisy_parent).setLevel(logging.WARNING)
        for name, registered in logging.Logger.manager.loggerDict.items():
            if name.startswith(noisy_parent + ".") and isinstance(registered, logging.Logger):
                registered.setLevel(logging.NOTSET)


async def _run_background_tasks():
    """按 worker 配置启动全部后台任务。

    返回 (skillspector_collector, chain_trigger, discover_scheduler,
    remediation_scheduler, license_scheduler, audit_scheduler) 引用，供
    shutdown 阶段按逆序停止；未启动的任务返回 None。
    """
    skillspector_collector = None
    if settings.security.enable_audit:
        logger.info("[Worker] starting skillspector collector")
        try:
            skillspector_collector = await start_skillspector_collector()
            logger.info("[Worker] skillspector collector started")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[Worker] skillspector collector start failed")
    else:
        logger.info("[Worker] security.enable_audit is false, skipping skillspector collector")

    # 一次性幂等迁移先于 discover 扫描执行；失败仅记录，不阻断后续步骤。
    logger.info("[Worker] running startup migration")
    try:
        await run_migration()
        logger.info("[Worker] startup migration completed")
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("[Worker] startup migration failed")

    (
        chain_trigger,
        discover_scheduler,
        remediation_scheduler,
        license_scheduler,
        audit_scheduler,
    ) = await _start_scheduled_task_chain()

    return (
        skillspector_collector,
        chain_trigger,
        discover_scheduler,
        remediation_scheduler,
        license_scheduler,
        audit_scheduler,
    )


async def _start_scheduled_task_chain():
    """启动定时任务链。

    链内任务共用统一触发器；任务关闭或启动失败时，将当前上游
    完成信号原样传给下一个任务。

    返回 (chain_trigger, discover_scheduler, remediation_scheduler,
    license_scheduler, audit_scheduler)；未启动的调度器为 None。
    """
    discover_scheduler = None
    remediation_scheduler = None
    license_scheduler = None
    audit_scheduler = None

    # 链内所有任务共用 worker.start_time / timezone，
    # 启动立即触发一轮，之后每天同一时刻再触发。
    chain_trigger = _ScheduledTaskChainTrigger(settings.worker)
    await chain_trigger.start()

    # 启动链：upstream_done 是下一个任务要等待的上游完成信号。
    # 某个任务关闭时信号原样透传（等价于「前一个关闭就直接启动下一个」）；
    # 启动成功则换成该任务自己的每轮完成信号，供下游等待。
    upstream_done: asyncio.Event | None = chain_trigger.tick

    if settings.worker.discover.enabled:
        discover_scheduler = await _start_scheduler(
            "discover scheduler",
            lambda: start_discover_scheduler(upstream_done),
        )
        if discover_scheduler is not None:
            upstream_done = discover_scheduler.round_done
    else:
        logger.info("[Worker] worker.discover disabled, skipping discover")

    if settings.worker.remediation.enabled:
        remediation_scheduler = await _start_scheduler(
            "remediation scheduler",
            lambda: start_remediation_scheduler(upstream_done),
        )
        if remediation_scheduler is not None:
            upstream_done = remediation_scheduler.round_done
    else:
        logger.info("[Worker] worker.remediation disabled, skipping remediation scheduler")

    if settings.worker.license_relicensing.enabled:
        license_scheduler = await _start_scheduler(
            "license relicensing scheduler",
            lambda: start_license_relicensing_scheduler(upstream_done),
        )
        if license_scheduler is not None:
            upstream_done = license_scheduler.round_done
    else:
        logger.info(
            "[Worker] worker.license_relicensing disabled, skipping license relicensing scheduler"
        )

    if settings.worker.audit_llm_review.enabled:
        audit_scheduler = await _start_scheduler(
            "audit llm review scheduler",
            lambda: start_audit_llm_review_scheduler(upstream_done),
        )
    else:
        logger.info(
            "[Worker] worker.audit_llm_review disabled, skipping audit llm review scheduler"
        )

    return (
        chain_trigger,
        discover_scheduler,
        remediation_scheduler,
        license_scheduler,
        audit_scheduler,
    )


async def _worker_main() -> None:
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):
            # Windows 等无 add_signal_handler 的环境不阻断启动。
            pass

    logger.info("[Worker] skillhub worker starting up")
    (
        skillspector_collector,
        chain_trigger,
        discover_scheduler,
        remediation_scheduler,
        license_scheduler,
        audit_scheduler,
    ) = await _run_background_tasks()
    logger.info("[Worker] skillhub worker startup complete; background schedulers running")

    try:
        await stop_event.wait()
    finally:
        # 逆序停止：audit → license → remediation → discover → 定时任务链触发器 →
        # skillspector_collector → 关闭进程级 httpx 客户端。
        if audit_scheduler is not None:
            await audit_scheduler.stop()
        if license_scheduler is not None:
            await license_scheduler.stop()
        if remediation_scheduler is not None:
            await remediation_scheduler.stop()
        if discover_scheduler is not None:
            await discover_scheduler.stop()
        await chain_trigger.stop()
        if skillspector_collector is not None:
            await skillspector_collector.stop()
        await close_embedding_service()
        await close_translation_service()
        logger.info("[Worker] skillhub worker shutting down")


def main() -> int:
    configure_worker_logging()
    try:
        asyncio.run(_worker_main())
        return 0
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())

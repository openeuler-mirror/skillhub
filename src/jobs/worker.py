"""独立后台 worker 进程。

把原先挂在 API lifespan 里的后台引导链整体迁到本进程（单副本 Deployment），
让 API 变成无状态、可多副本的纯 Web 服务：

- Skillspector 采集器（security.enable_audit 时）
- 一次性迁移 (run_migration)
- discover 定时调度器（含首轮扫描与扫描内的 license 预检）
- remediation 补齐调度器（discover 每轮结束后触发，跟随 discover 开关）
- license 全量重判调度器（remediation 每轮结束后触发，跟随 license_relicensing 开关）
- LLM 审核调度器（构造注入 remediation 首轮完成信号，循环内自行等待）

启用开关与异常处理与原本挂在 API lifespan 时保持一致：单任务异常只记录日志
不中断后续步骤，CancelledError 直接向上抛出以便干净停机。

入口：

    python -m src.jobs.worker
"""

from __future__ import annotations

import asyncio
import logging
import logging.handlers
import signal
import sys
from pathlib import Path

from src.ai.embedding import close_embedding_service
from src.ai.translation import close_translation_service
from src.core.config import get_settings
from src.core.logging import log_localtime
from src.jobs.audit_llm_review_scheduler import start_audit_llm_review_scheduler
from src.jobs.discover_scheduler import start_discover_scheduler
from src.jobs.license_relicensing_scheduler import start_license_relicensing_scheduler
from src.jobs.migration import run_migration
from src.jobs.remediation_scheduler import start_remediation_scheduler
from src.security.detector import start_skillspector_collector

settings = get_settings()
logger = logging.getLogger(__name__)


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

    # 压制 SQLAlchemy 池连接/归还及引擎的 DEBUG 日志，与 api 口径一致。
    for noisy_parent in ("sqlalchemy.pool", "sqlalchemy.engine", "sqlalchemy.orm"):
        logging.getLogger(noisy_parent).setLevel(logging.WARNING)
        for name, registered in logging.Logger.manager.loggerDict.items():
            if name.startswith(noisy_parent + ".") and isinstance(registered, logging.Logger):
                registered.setLevel(logging.NOTSET)


async def _run_background_tasks():
    """按原 lifespan 的顺序与启用开关启动全部后台任务。

    返回 (skillspector_collector, discover_scheduler, remediation_scheduler,
    license_scheduler, audit_scheduler) 引用，供 shutdown 阶段按逆序停止；
    未启动的返回 None。
    """
    skillspector_collector = None
    if settings.security.enable_audit:
        logger.info("starting skillspector collector")
        try:
            skillspector_collector = await start_skillspector_collector()
            logger.info("skillspector collector started")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("skillspector collector start failed")
    else:
        logger.info("security.enable_audit is false, skipping skillspector collector")

    discover_scheduler = None
    remediation_scheduler = None
    license_scheduler = None
    audit_scheduler = None

    # 一次性幂等迁移先于 discover 扫描执行；失败仅记录，不阻断后续步骤。
    logger.info("running startup migration")
    try:
        await run_migration()
        logger.info("startup migration completed")
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("startup migration failed")

    if settings.discover_scheduler.enabled:
        logger.info("starting discover scheduler")
        try:
            discover_scheduler = await start_discover_scheduler()
            logger.info("discover scheduler started")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("discover scheduler start failed")
    else:
        logger.info("discover_scheduler disabled, skipping discover")

    # remediation 补齐：独立任务，在 discover 每轮结束后触发；不新增开关，
    # 跟随 discover_scheduler.enabled（discover 未启动则无触发源）。
    if discover_scheduler is not None:
        logger.info("starting remediation scheduler")
        try:
            remediation_scheduler = await start_remediation_scheduler(discover_scheduler)
            logger.info("remediation scheduler started")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("remediation scheduler start failed")
    else:
        logger.info("discover scheduler not started, skipping remediation scheduler")

    # license 全量重判：独立任务，在 remediation 每轮结束后触发；开关
    # license_relicensing.enabled（默认关闭，成本高），且依赖 remediation 已启动。
    if settings.license_relicensing.enabled and remediation_scheduler is not None:
        logger.info("starting license relicensing scheduler")
        try:
            license_scheduler = await start_license_relicensing_scheduler(remediation_scheduler)
            logger.info("license relicensing scheduler started")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("license relicensing scheduler start failed")
    else:
        logger.info("license_relicensing disabled or remediation not started, skipping license relicensing scheduler")

    # LLM 审核调度器：与 remediation 等待 discover round_done 同一方式——通过构造
    # 注入上游（remediation）首轮完成信号，由调度器自身在循环开始前等待。
    if settings.audit_llm_review.enabled:
        try:
            audit_scheduler = await start_audit_llm_review_scheduler(remediation_scheduler)
            logger.info("audit llm review scheduler started")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("audit llm review scheduler start failed")
    else:
        logger.info("audit_llm_review disabled, skipping audit llm review scheduler")

    return skillspector_collector, discover_scheduler, remediation_scheduler, license_scheduler, audit_scheduler


async def _worker_main() -> None:
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):
            # Windows 等无 add_signal_handler 的环境不阻断启动。
            pass

    logger.info("skillhub worker starting up")
    skillspector_collector, discover_scheduler, remediation_scheduler, license_scheduler, audit_scheduler = await _run_background_tasks()
    logger.info("skillhub worker background tasks started")

    try:
        await stop_event.wait()
    finally:
        # 逆序停止：audit → license → remediation → discover → skillspector_collector →
        # 关闭进程级 httpx 客户端。
        if audit_scheduler is not None:
            await audit_scheduler.stop()
        if license_scheduler is not None:
            await license_scheduler.stop()
        if remediation_scheduler is not None:
            await remediation_scheduler.stop()
        if discover_scheduler is not None:
            await discover_scheduler.stop()
        if skillspector_collector is not None:
            await skillspector_collector.stop()
        await close_embedding_service()
        await close_translation_service()
        logger.info("skillhub worker shutting down")


def main() -> int:
    configure_worker_logging()
    try:
        asyncio.run(_worker_main())
        return 0
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())

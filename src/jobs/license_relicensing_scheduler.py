"""license 全量重判调度器与实现。

``relicense_all`` 用 keyset 分页遍历 skills / skill_versions 全部行重新判定
license 三态并无条件覆盖写回，使历史结论随最新准入清单刷新；判定复用
``src/skills/license`` 的 checker（每轮构建一次，整轮复用，finally close）。

``LicenseRelicensingScheduler`` 监听 ``RemediationScheduler.round_done``，
remediation 每轮结束后触发一次重判，结果落盘 ``license-relicensing-<ts>.json``；
触发链为 discover 每轮 → remediation 每轮 → 本任务每轮。

并发安全：pg_advisory_lock 与其它补齐任务互斥，锁被占用时抛 LockBusyError
由调用方跳过本轮；每条记录走「短会话读一批 → 无连接逐条判定 → 短会话按 id
排序写回」三段式，判定（含 git 物化）期间不占 DB 连接；error（flag 为 None）
不写库，保留原值等下一轮。
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from operator import itemgetter
from typing import Any

from sqlalchemy import text

from src.core.config import LicenseRelicensingConfig, get_settings
from src.core.database import AsyncSessionLocal

logger = logging.getLogger(__name__)
LOG_PREFIX = "[LicenseRelicensing]"

# advisory lock 的 bigint key（pg_advisory_lock 单参数版）
_LICENSE_LOCK_KEY = 742_301_990_125

# 单批行数：批内逐条判定（含 git 物化 / 远程缓存命中），批大小只影响一次事务的写入行数
CHUNK_SIZE = 32

# 覆盖两张表：latest 行 + 各 tag 版本行。
_RECORD_TABLES = ("skills", "skill_versions")


class LockBusyError(RuntimeError):
    """另一个 license 补齐任务（或全量重建脚本）正持有锁。"""


@dataclass
class TableStats:
    """单张表（skills / skill_versions）的统计。"""

    total: int = 0           # 扫描到的行数
    checked: int = 0         # 成功写入三态的行数
    compliant: int = 0       # 判定为合规（flag=1）的行数
    non_compliant: int = 0   # 判定为不合规（flag=0）的行数
    failed: int = 0          # 判定异常或 error（本轮未写库）的行数

    def as_dict(self) -> dict[str, int]:
        return {
            "total": self.total,
            "checked": self.checked,
            "compliant": self.compliant,
            "non_compliant": self.non_compliant,
            "failed": self.failed,
        }


@dataclass
class BackfillStats:
    """一轮补 license 任务的统计。

    顶层字段是两张表的合计；``by_table`` 按表拆分，便于区分 latest 行
    （skills）与各 tag 版本行（skill_versions）的判定结果。
    """

    total: int = 0           # 扫描到的全部行数
    checked: int = 0         # 成功写入三态的行数
    compliant: int = 0       # 判定为合规（flag=1）的行数
    non_compliant: int = 0   # 判定为不合规（flag=0）的行数
    failed: int = 0          # 判定异常或 error（本轮未写库）的行数
    skipped: str | None = None  # 本轮跳过原因（锁被占用 / 开关关闭等）
    by_table: dict[str, TableStats] = field(
        default_factory=lambda: {name: TableStats() for name in _RECORD_TABLES}
    )

    def table(self, name: str) -> TableStats:
        return self.by_table.setdefault(name, TableStats())

    def add(self, name: str, **deltas: int) -> None:
        """同时累加顶层合计与指定表的计数。"""
        table_stats = self.table(name)
        for key, delta in deltas.items():
            setattr(self, key, getattr(self, key) + delta)
            setattr(table_stats, key, getattr(table_stats, key) + delta)

    def as_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "checked": self.checked,
            "compliant": self.compliant,
            "non_compliant": self.non_compliant,
            "failed": self.failed,
            "skipped": self.skipped,
            "by_table": {name: stats.as_dict() for name, stats in self.by_table.items()},
        }


@dataclass(frozen=True)
class _UncheckedRow:
    """一批读取快照中的一行待判定记录。"""

    id: uuid.UUID
    table: str
    skill_id: str
    source_url: str
    extra_metadata: dict[str, Any] = field(default_factory=dict)
    repo_url: str = ""
    repo_local_path: str | None = None


async def _fetch_chunk(
    table: str, after_id: uuid.UUID | None, limit: int
) -> list[_UncheckedRow]:
    """keyset 分页读取一张表的一批行（短会话）。"""
    cursor_cond = "WHERE s.id > :after_id" if after_id is not None else ""
    sql = text(
        f"""
        SELECT s.id, s.skill_id, s.source_url, s.extra_metadata, r.url, r.local_path
        FROM {table} s
        JOIN skill_repos r ON r.id = s.skill_repo_id
        {cursor_cond}
        ORDER BY s.id
        LIMIT :limit
        """
    )
    params: dict[str, Any] = {"limit": limit}
    if after_id is not None:
        params["after_id"] = after_id
    async with AsyncSessionLocal() as session:
        result = await session.execute(sql, params)
        rows = result.all()
    return [
        _UncheckedRow(
            id=row[0],
            table=table,
            skill_id=row[1] or "",
            source_url=row[2] or "",
            extra_metadata=dict(row[3] or {}),
            repo_url=row[4] or "",
            repo_local_path=row[5],
        )
        for row in rows
    ]


async def _judge_rows(
    rows: list[_UncheckedRow], checker: Any, stats: BackfillStats
) -> list[tuple[str, uuid.UUID, str | None, int]]:
    """逐条判定（同步 git/文件读取放线程池），返回可写库的
    ``(table, id, license_type, flag)`` 四元组。error 不写库，保留原值等下轮。"""
    from src.skills.license.runtime import verdict_to_flag, verdict_to_license
    from src.skills.license.scanner import derive_skill_dir

    pairs: list[tuple[str, uuid.UUID, str | None, int]] = []
    for row in rows:
        try:
            result = await asyncio.to_thread(
                checker.check,
                row.repo_url,
                row.repo_local_path,
                derive_skill_dir(row.source_url),
                row.extra_metadata.get("license"),
            )
        except Exception:
            stats.add(row.table, failed=1)
            logger.exception("%s judge exception: skill_id=%s", LOG_PREFIX, row.skill_id)
            continue
        flag = verdict_to_flag(result.verdict.status)
        if flag is None:
            # error：准入清单 / 仓库文件树不可用，本轮不写，保留原值等下轮自愈。
            stats.add(row.table, failed=1)
            logger.info(
                "%s unresolved: skill_id=%s repo_source=%s",
                LOG_PREFIX, row.skill_id, result.repo_source,
            )
            continue
        if flag == 1:
            stats.add(row.table, compliant=1)
        else:
            stats.add(row.table, non_compliant=1)
        pairs.append((row.table, row.id, verdict_to_license(result.verdict), flag))
    return pairs


async def _write_results(
    pairs: list[tuple[str, uuid.UUID, str | None, int]],
) -> int:
    """无条件覆盖已有结论。按 id 排序写消除并发死锁。

    license 结论纳入 is_complete 口径（见 skill_readiness.is_skill_complete）：
    写结论时联动维护 skills.is_complete，让 license_compliant=0 的行从列表/
    搜索/统计口径消失；skill_versions 无 is_complete 列，跳过。
    """
    updated = 0
    async with AsyncSessionLocal() as session:
        for table, row_id, license_type, flag in sorted(pairs, key=itemgetter(1)):
            if table == "skills":
                # flag==0（不合规）直接隐藏；flag==1（合规）恢复由
                # risk_score + category 决定的常规完备判定。
                complete_expr = (
                    "false"
                    if flag == 0
                    else "(risk_score IS NOT NULL AND category IS NOT NULL AND category <> '')"
                )
                statement = text(
                    f"UPDATE {table} SET license = :license, license_compliant = :flag, "
                    f"is_complete = {complete_expr} "
                    f"WHERE id = :id"
                )
            else:
                statement = text(
                    f"UPDATE {table} SET license = :license, license_compliant = :flag "
                    f"WHERE id = :id"
                )
            result = await session.execute(
                statement,
                {"license": license_type, "flag": flag, "id": row_id},
            )
            updated += result.rowcount or 0
        await session.commit()
    return updated


async def relicense_all(chunk_size: int = CHUNK_SIZE) -> BackfillStats:
    """全量重判所有 license 行；锁被占用时抛 LockBusyError，由调用方决定跳过。"""
    from src.skills.license.runtime import build_checker

    stats = BackfillStats()
    logger.info("%s relicense started", LOG_PREFIX)
    async with AsyncSessionLocal() as lock_session:
        locked = await lock_session.execute(
            text("SELECT pg_try_advisory_lock(:key)"), {"key": _LICENSE_LOCK_KEY}
        )
        if not locked.scalar():
            raise LockBusyError("license relicense lock is held by another task")
        try:
            try:
                checker = await asyncio.to_thread(build_checker, None, required=False)
            except Exception:
                # required=False 正常不抛；兜底防止实现变化或未知异常打断整个补齐。
                logger.exception("%s checker init failed", LOG_PREFIX)
                checker = None
            if checker is None:
                stats.skipped = "license checker unavailable"
                logger.warning("%s skipped: checker unavailable", LOG_PREFIX)
                return stats
            try:
                for table in _RECORD_TABLES:
                    after_id: uuid.UUID | None = None
                    while True:
                        rows = await _fetch_chunk(table, after_id, chunk_size)
                        if not rows:
                            break
                        # 无论判定结果如何都推进游标，避免反复读取同一批。
                        after_id = rows[-1].id
                        stats.add(table, total=len(rows))
                        logger.info(
                            "%s chunk: table=%s rows=%d cursor=%s",
                            LOG_PREFIX, table, len(rows), after_id,
                        )

                        pairs = await _judge_rows(rows, checker, stats)
                        if pairs:
                            stats.add(table, checked=await _write_results(pairs))

                        if len(rows) < chunk_size:
                            break
            finally:
                await asyncio.to_thread(checker.close)
            logger.info(
                "%s relicense finished: total=%d checked=%d compliant=%d "
                "non_compliant=%d failed=%d",
                LOG_PREFIX, stats.total, stats.checked, stats.compliant,
                stats.non_compliant, stats.failed,
            )
            for name, table_stats in stats.by_table.items():
                logger.info(
                    "%s relicense table=%s total=%d checked=%d compliant=%d "
                    "non_compliant=%d failed=%d",
                    LOG_PREFIX, name, table_stats.total, table_stats.checked,
                    table_stats.compliant, table_stats.non_compliant,
                    table_stats.failed,
                )
            return stats
        finally:
            await lock_session.execute(
                text("SELECT pg_advisory_unlock(:key)"), {"key": _LICENSE_LOCK_KEY}
            )


class LicenseRelicensingScheduler:
    """remediation 每轮结束后触发一轮 license 全量重判的后台任务。

    ``remediation_round_done`` 为 RemediationScheduler 每轮结束都会 set 的
    信号；本任务消费后 clear，下轮结束再次 set。
    """

    def __init__(
        self,
        config: LicenseRelicensingConfig,
        remediation_round_done: asyncio.Event,
    ):
        self._config = config
        self._remediation_round_done = remediation_round_done
        self._running = False
        self._task: asyncio.Task[None] | None = None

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
        logger.info("%s scheduler stopped", LOG_PREFIX)

    async def _loop(self) -> None:
        while self._running:
            await self._remediation_round_done.wait()
            if not self._running:
                return
            self._remediation_round_done.clear()
            try:
                await self._run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                # 单轮失败不退出调度器：记录后等待下一轮 remediation 结束
                logger.exception("%s round failed", LOG_PREFIX)

    async def _run_once(self) -> None:
        if not get_settings().license_check.enabled:
            logger.info("%s skipped: license check disabled", LOG_PREFIX)
            return

        started_at = datetime.now()
        try:
            stats = await relicense_all()
        except LockBusyError:
            logger.info("%s skipped: lock held by another task", LOG_PREFIX)
            return
        self._save_result(started_at, stats.as_dict())

    def _save_result(self, started_at: datetime, stats: dict[str, Any]) -> None:
        from src.skills.discover_result import save_discover_result_file

        document = {
            "started_at": started_at.isoformat(timespec="seconds"),
            "finished_at": datetime.now().isoformat(timespec="seconds"),
            "license_relicensing": stats,
        }
        saved = save_discover_result_file(
            document,
            result_dir=self._config.result_dir,
            file_prefix="license-relicensing",
            log=False,
        )
        logger.info("%s result saved to %s", LOG_PREFIX, saved or "<write failed>")


async def start_license_relicensing_scheduler(
    remediation_scheduler: Any,
) -> LicenseRelicensingScheduler | None:
    """创建并启动 license 全量重判调度器；未启用或 remediation 未启动时返回 None。

    开关 ``license_relicensing.enabled``（默认开启）；remediation 未
    启动（discover 关闭）时 license 全量重判没有触发源，也返回 None。返回的
    调度器由 worker 持有，关闭时调用 ``stop``。
    """
    settings = get_settings()
    if not settings.license_relicensing.enabled:
        logger.info("%s disabled (license_relicensing.enabled=false)", LOG_PREFIX)
        return None
    if remediation_scheduler is None:
        logger.info("%s disabled (remediation_scheduler not started)", LOG_PREFIX)
        return None
    scheduler = LicenseRelicensingScheduler(
        settings.license_relicensing, remediation_scheduler.round_done
    )
    await scheduler.start()
    return scheduler

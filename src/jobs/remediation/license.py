"""启动后台补 license：为 license_compliant 缺口的 skill 行重新判定 license。

自愈缺口：discover 扫描内的 license 预检在降级路径下会留空（准入清单不可用 /
仓库文件树不可用 / checker 构建失败），且内容不变时 reconcile 不重扫、缺口不会
自行消失；本任务独立于扫描，全局扫描缺口行并重新判定，写回三态。

缺口口径：``license_compliant IS NULL``（从未得出确定结论的行）。不能用
``license IS NULL``：missing / unknown 时 license 也是 NULL，但 flag 已是 0
（确定结论「不合规」），不该重跑。两张表 skills / skill_versions 都扫。

判定与扫描路径共用 ``LicenseChecker`` / ``verdict_to_flag`` /
``verdict_to_license``（src/skills/license），口径一致；每轮构建一次
checker（required=False），整轮复用，finally close。

并发安全：
- pg_advisory_lock 与其它补齐任务互斥，锁被占用时跳过本轮；
- 写库用 ``WHERE id=:id AND license_compliant IS NULL`` 条件更新，永不覆盖
  已判定值；error（flag 为 None）不写库，保留 NULL 等下一轮自愈。

批次短事务（与 security / category 同款三段式，判定含 git / 文件读取，
期间不占 DB 连接）：
  ① 短会话 keyset 读一批缺口行（JOIN skill_repos 取 repo_url / local_path）→ 关闭
  ② 无 DB 连接逐条判定（checker.check 放线程池）
  ③ 短会话按 id 排序条件 UPDATE → commit → 关闭
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text

from src.core.config import get_settings
from src.core.database import AsyncSessionLocal

logger = logging.getLogger(__name__)
LOG_PREFIX = "[Remediation][License]"

# advisory lock 的 bigint key（pg_advisory_lock 单参数版）
_LICENSE_LOCK_KEY = 742_301_990_125

# 单批行数：批内逐条判定（含 git 物化 / 远程缓存命中），批大小只影响一次事务的写入行数
CHUNK_SIZE = 32

# 缺口覆盖两张表：latest 行 + 各 tag 版本行。
_RECORD_TABLES = ("skills", "skill_versions")


class LockBusyError(RuntimeError):
    """另一个 license 补齐任务（或全量重建脚本）正持有锁。"""


@dataclass
class BackfillStats:
    """一轮补 license 任务的统计。"""

    total: int = 0           # 扫描到的缺口行数（license_compliant IS NULL）
    checked: int = 0         # 成功写入三态的行数
    compliant: int = 0       # 判定为合规（flag=1）的行数
    non_compliant: int = 0   # 判定为不合规（flag=0）的行数
    failed: int = 0          # 判定异常或 error（本轮未写库）的行数
    skipped: str | None = None  # 本轮跳过原因（锁被占用 / 开关关闭等）

    def as_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "checked": self.checked,
            "compliant": self.compliant,
            "non_compliant": self.non_compliant,
            "failed": self.failed,
            "skipped": self.skipped,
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
    """keyset 分页读取一张表的一批缺口行（短会话）。"""
    cursor_cond = "AND s.id > :after_id" if after_id is not None else ""
    sql = text(
        f"""
        SELECT s.id, s.skill_id, s.source_url, s.extra_metadata, r.url, r.local_path
        FROM {table} s
        JOIN skill_repos r ON r.id = s.skill_repo_id
        WHERE s.license_compliant IS NULL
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
    ``(table, id, license_type, flag)`` 四元组。error 不写库，留 NULL 等下轮。"""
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
            stats.failed += 1
            logger.exception(
                "%s judge exception: skill_id=%s", LOG_PREFIX, row.skill_id,
            )
            continue
        flag = verdict_to_flag(result.verdict.status)
        if flag is None:
            # error：准入清单 / 仓库文件树不可用，本轮不写，保留原值等下轮自愈。
            stats.failed += 1
            logger.info(
                "%s unresolved (error): skill_id=%s repo_source=%s",
                LOG_PREFIX, row.skill_id, result.repo_source,
            )
            continue
        license_type = verdict_to_license(result.verdict)
        if flag == 1:
            stats.compliant += 1
        else:
            stats.non_compliant += 1
        pairs.append((row.table, row.id, license_type, flag))
    return pairs


async def _write_results(
    pairs: list[tuple[str, uuid.UUID, str | None, int]],
) -> int:
    """条件更新：只写仍为空的行，永不覆盖已有结论。按 id 排序写消除并发死锁。

    license 结论纳入 is_complete 口径（见 skill_readiness.is_skill_complete）：
    写结论时联动维护 skills.is_complete，让 license_compliant=0 的行从列表/
    搜索/统计口径消失；skill_versions 无 is_complete 列，跳过。
    """
    updated = 0
    async with AsyncSessionLocal() as session:
        for table, row_id, license_type, flag in sorted(pairs, key=lambda pair: pair[1]):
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
                    f"WHERE id = :id AND license_compliant IS NULL"
                )
            else:
                statement = text(
                    f"UPDATE {table} SET license = :license, license_compliant = :flag "
                    f"WHERE id = :id AND license_compliant IS NULL"
                )
            result = await session.execute(
                statement,
                {"license": license_type, "flag": flag, "id": row_id},
            )
            updated += result.rowcount or 0
        await session.commit()
    return updated


async def backfill_missing_licenses(chunk_size: int = CHUNK_SIZE) -> BackfillStats:
    """补跑所有 license 缺口行；锁被占用时抛 LockBusyError，由调用方决定跳过。"""
    from src.skills.license.runtime import build_checker

    stats = BackfillStats()
    logger.info("%s backfill started", LOG_PREFIX)
    async with AsyncSessionLocal() as lock_session:
        locked = await lock_session.execute(
            text("SELECT pg_try_advisory_lock(:key)"), {"key": _LICENSE_LOCK_KEY}
        )
        if not locked.scalar():
            raise LockBusyError("license backfill lock is held by another task")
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
                        stats.total += len(rows)
                        logger.info(
                            "%s chunk: table=%s gap_rows=%d cursor=%s",
                            LOG_PREFIX, table, len(rows), after_id,
                        )

                        pairs = await _judge_rows(rows, checker, stats)
                        if pairs:
                            stats.checked += await _write_results(pairs)

                        if len(rows) < chunk_size:
                            break
            finally:
                await asyncio.to_thread(checker.close)
            logger.info(
                "%s backfill finished: total=%d checked=%d compliant=%d "
                "non_compliant=%d failed=%d",
                LOG_PREFIX, stats.total, stats.checked, stats.compliant,
                stats.non_compliant, stats.failed,
            )
            return stats
        finally:
            await lock_session.execute(
                text("SELECT pg_advisory_unlock(:key)"), {"key": _LICENSE_LOCK_KEY}
            )

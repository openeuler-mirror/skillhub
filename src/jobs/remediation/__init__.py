"""统一补齐（remediation）：衍生字段缺口的补跑编排与实现。

skills / skill_versions 上的衍生字段会在降级路径下缺失（检测触发失败、
LLM 超时、写库中断），且内容不变时 reconcile 不重扫、缺口不会自行消失。
本包把各类补跑统一为「查缺口 → 补写 → 统计」的任务，由 ``run_remediations()``
依次执行，各补齐实现同包分模块存放：

- security：``risk_score`` 缺口 → ``src/jobs/remediation/security.py``（重新触发
  检测，评分由 SkillspectorCollector 异步回填）；
- category：``category`` 缺口 → ``src/jobs/remediation/category.py``（分类器补跑）；
- embedding：``embedding`` 缺口 → ``src/jobs/remediation/embedding_indexer.py`` 的
  ``embed_missing``（向量补建）；
- orphan_cleanup：悬空的孤儿数据清理——``skill_repo_id`` 悬空的 skill /
  skill_version（``delete_orphan_skills``）与 ``resource_id`` 悬空的
  security_audits（``delete_dangling_audits``）——在衍生字段补齐前先行执行。

各类缺口互不影响（embedding 只看 risk_score 已就绪的存量行）；各任务自持
pg_advisory_lock（embedding 的锁另与全量重建脚本互斥），单任务锁被占用或
异常只记入该任务统计，不影响其余任务。

触发点：discover 每轮结束后由 ``src/jobs/remediation_scheduler.py`` 的
独立任务触发；CLI（skillcrawler）本次不跑 remediation，独立命令留待后续补充。
本轮新入库的缺口行立即补齐，不必等启动。
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any

from src.core.config import get_settings
from src.core.scheduling import now_in, resolve_timezone

logger = logging.getLogger(__name__)
LOG_PREFIX = "[Remediation]"


def _now() -> datetime:
    """结果文件时间统一按 worker.timezone 解释（与容器 TZ 无关）。"""
    return now_in(resolve_timezone(get_settings().worker.timezone))


# ── 补齐任务：run_remediations 依次执行 orphan_cleanup / security / category /
# embedding ── 各任务同款：局部导入实现 → 调用 → 锁冲突记 skipped；
# 单任务异常由 run_remediations 兜底记入该任务统计。


async def _run_orphan_cleanup() -> dict[str, Any]:
    """清理孤儿数据：悬空的 skill / skill_version 与 security_audits。

    - ``skill_repo_id`` 指向不存在仓库的 skill / skill_version——仓库删除时若
      外键 CASCADE 未生效会留下悬空行，导致后续重建同 skill_id 时触发唯一键
      冲突（``delete_orphan_skills``）；
    - ``resource_id`` 找不到任何 skill / skill_version 的 security_audits——删
      skill/version 时 delete_skill_related_records 未覆盖所有路径留下的残行
      （``delete_dangling_audits``）。

    两者幂等，无孤儿时零改动。
    """
    from src.core.database import AsyncSessionLocal
    from src.models.repository import SkillRepository

    async with AsyncSessionLocal() as session:
        repo = SkillRepository(session)
        orphan_skills = await repo.delete_orphan_skills()
        dangling_audits = await repo.delete_dangling_audits()
    return {
        "orphan_skills_deleted": orphan_skills,
        "dangling_audits_deleted": dangling_audits,
    }


async def _run_security() -> dict[str, Any]:
    from src.jobs.remediation.security import (
        LockBusyError as SecurityLockBusyError,
    )
    from src.jobs.remediation.security import (
        backfill_missing_security_audits,
    )

    try:
        stats = await backfill_missing_security_audits()
        return stats.as_dict()
    except SecurityLockBusyError:
        logger.info("%s security skipped: lock held by another task", LOG_PREFIX)
        return {"skipped": "security backfill lock held by another task"}


async def _run_category() -> dict[str, Any]:
    from src.jobs.remediation.category import (
        LockBusyError as CategoryLockBusyError,
    )
    from src.jobs.remediation.category import (
        backfill_missing_categories,
    )

    try:
        stats = await backfill_missing_categories()
        return stats.as_dict()
    except CategoryLockBusyError:
        logger.info("%s category skipped: lock held by another task", LOG_PREFIX)
        return {"skipped": "category backfill lock held by another task"}


async def _run_embedding() -> dict[str, Any]:
    if not get_settings().ai.enable_semantic_search:
        logger.info("%s embedding skipped: semantic search disabled", LOG_PREFIX)
        return {"skipped": "semantic search disabled"}

    from src.jobs.remediation.embedding_indexer import (
        LockBusyError as EmbeddingLockBusyError,
    )
    from src.jobs.remediation.embedding_indexer import (
        embed_missing,
    )

    try:
        stats = await embed_missing()
        return stats.as_dict()
    except EmbeddingLockBusyError:
        logger.info("%s embedding skipped: reindex lock held by another task", LOG_PREFIX)
        return {"skipped": "reindex lock held by another task"}


# 补齐任务执行顺序：orphan_cleanup → security → category → embedding。
# orphan_cleanup 先清孤儿行（悬空的 skill/version 及悬空的 security_audits），
# 避免后续扫描重建时触发 skill_id 唯一键冲突；其余字段缺口互不影响。
# 按函数名解析而非直接引用，便于测试替换单个任务实现。
_REMEDIATION_TASKS = (
    ("orphan_cleanup", "_run_orphan_cleanup"),
    ("security", "_run_security"),
    ("category", "_run_category"),
    ("embedding", "_run_embedding"),
)


def _format_duration(seconds: float) -> str:
    """把秒数格式化为 HH:MM:SS（时分秒），不足一秒按 00:00:00 计。"""
    total = int(seconds)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


async def run_remediations() -> dict[str, Any]:
    """依次补跑 orphan_cleanup 及 security / category / embedding 缺口。

    orphan_cleanup 先清 skill_repo_id 悬空的孤儿行，避免后续扫描重建时触发
    skill_id 唯一键冲突；三类衍生字段缺口互不影响，顺序仅为固定执行顺序。
    返回 ``{任务名: 统计 dict}``（每个任务的统计 dict 额外含 ``duration``，
    HH:MM:SS 时分秒耗时），随 discover 结果 JSON 落盘；单任务异常只记录在
    该任务的统计里，不影响后续任务。
    """
    results: dict[str, Any] = {}
    for name, func_name in _REMEDIATION_TASKS:
        logger.info("%s task started: %s", LOG_PREFIX, name)
        started_at = time.perf_counter()
        try:
            results[name] = await globals()[func_name]()
        except Exception:
            logger.exception("%s task failed: %s", LOG_PREFIX, name)
            results[name] = {"error": "remediation task failed"}
        results[name]["duration"] = _format_duration(time.perf_counter() - started_at)
        logger.info("%s task finished: %s -> %s", LOG_PREFIX, name, results[name])
    return results


async def run_remediation_and_save(result_dir: str = "") -> dict[str, Any] | None:
    """执行一轮补齐并把结果单独落盘 ``remediation-<ts>.json``。
    由 ``RemediationScheduler`` 在 discover 每轮结束后触发。
    结果单独以 ``remediation`` 前缀落盘``remediation-<ts>.json``，
    各任务字段带 ``<key>_note`` 说明内嵌。
    """
    from src.skills.discover_result import (
        remediation_run_with_notes,
        save_discover_result_file,
    )

    started_at = _now()
    results = await run_remediations()
    document = {
        "started_at": started_at.isoformat(timespec="seconds"),
        "finished_at": _now().isoformat(timespec="seconds"),
        "remediation_run": remediation_run_with_notes(results),
    }
    saved = save_discover_result_file(
        document, result_dir=result_dir, file_prefix="remediation", log=False
    )
    logger.info(
        "%s remediation result saved to %s", LOG_PREFIX, saved or "<write failed>"
    )
    return results

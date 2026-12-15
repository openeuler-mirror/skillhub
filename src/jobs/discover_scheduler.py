"""后台 discover 任务。

由 worker 定时任务链触发（启动立即一轮 + 每天
``worker.start_time``）：读取 openEuler-skills catalog 中的仓库
配置，逐仓库执行 SkillManager.discover_configured_skill_repository。

每轮结束置位 ``round_done``，驱动链上的下一个任务（remediation）。
调度基于纯 asyncio，与 SkillspectorCollector 的后台任务模式一致。
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from src.core.config import DiscoverSchedulerConfig, WorkerConfig
from src.core.database import AsyncSessionLocal
from src.core.scheduling import now_in
from src.jobs.chained_task_runner import ChainedTaskRunner
from src.models.repository import ContributorRepository, SkillRepoRepository, SkillRepository
from src.skills.config import load_contributor_profiles, sync_openEuler_skills_repo
from src.skills.discover_requests import build_configured_discover_requests
from src.skills.discover_result import (
    build_discover_result_document,
    classify_discover_result,
    collect_skill_stats,
    save_discover_result_file,
)
from src.skills.skill_manager import SkillManager

logger = logging.getLogger(__name__)
LOG_PREFIX = "[Discover]"

# security_audits 中「异步检测仍在进行」的判定条件等共享定义见skillcrawler/main.py（collect_skill_stats）；
# 结果 JSON 的 counters / skill_stats 构建与 <key>_note 说明同样由该模块提供，CLI 与自动调度共用


class DiscoverScheduler(ChainedTaskRunner):
    """等待任务链触发信号，每轮执行一次 discover 的后台任务。

    循环结构天然防重入：上游信号置位后执行一轮 ``run_discover_once``，
    结束后再置位 ``round_done`` 唤醒下一个任务；信号由 worker 定时任务链
    每天置位一次，克隆扫描耗时较长时下一轮自动顺延，不会叠加执行。
    """

    def __init__(
        self,
        config: DiscoverSchedulerConfig,
        upstream_round_done: asyncio.Event,
        worker: WorkerConfig | None = None,
    ):
        super().__init__(
            upstream_done=upstream_round_done,
            worker=worker,
            logger=logger,
            log_prefix=LOG_PREFIX,
        )
        self._config = config
        # 结果目录与其它任务共用 worker.result_dir，各任务用不同文件名前缀
        self._result_dir = worker.result_dir if worker is not None else ""

    def _on_started(self) -> None:
        logger.info(
            "%s scheduler started (triggered by scheduled task chain)", LOG_PREFIX
        )

    def _now(self) -> datetime:
        return now_in(self._tz)

    async def _run_round(self, deadline: datetime | None) -> dict[str, int]:
        return await self.run_discover_once()

    async def run_discover_once(self) -> dict[str, int]:
        """执行一轮 discover（全部配置仓库），返回分类统计。

        每轮记录开始/结束日志与总耗时；每个仓库记录处理耗时，
        结束时汇总平均耗时与最慢的仓库，便于排查慢仓库。
        每轮结果（含每仓明细）写入 result_dir 下的 JSON 文件；即使本轮被
        worker.end_time 取消，也会在 finally 中把已扫到的部分落盘
        （``interrupted=true``），避免取消时整轮结果丢失。

        扫描仓库期间复用同一个 ``SkillManager``（内含 license 增量判定 checker），
        在 ``finally`` 中统一 ``close``，确保本轮物化的临时 license 目录不会
        跨轮残留；单个仓库失败只计入 counters，不中断其余仓库。
        """
        # catalog 同步是 git 操作、请求构建是全量 YAML 解析，均放线程池执行，
        # 网络挂起或 catalog 较大时不阻塞事件循环（API / 健康检查保持可用）
        repository_path = await asyncio.to_thread(sync_openEuler_skills_repo)
        requests, config_keys = await asyncio.to_thread(
            build_configured_discover_requests,
            repository_path=repository_path,
            platforms=self._config.platforms,
        )
        run_started = time.monotonic()
        run_started_wall = self._now()
        total = len(requests)

        counters = {
            "created": 0,
            "rediscovered": 0,
            "unchanged": 0,
            "removed": 0,
            "no_skill": 0,
            "failed": 0,
        }
        repo_durations: list[tuple[str, float]] = []
        repo_details: list[dict[str, Any]] = []
        skill_stats: dict[str, Any] | None = None
        completed = False

        try:
            async with AsyncSessionLocal() as session:
                manager = SkillManager(
                    skill_repository=SkillRepository(session),
                    skill_repo_repository=SkillRepoRepository(session),
                    contributor_repository=ContributorRepository(session),
                    catalog_path=repository_path,
                )
                # 先同步隐藏 catalog 中已消失的仓库，再开始扫描新增/更新。
                # 失败仅记录日志，不阻断本轮扫描（清理属于兜底修复，非主流程）。
                try:
                    removed_repos = await manager.hide_removed_catalog_repos(
                        requests, platforms=self._config.platforms
                    )
                    removed_skills = await manager.hide_removed_catalog_skills(requests)
                    if removed_repos or removed_skills:
                        logger.info(
                            "%s synced catalog removals before scan: %d repo(s), %d skill(s) hidden",
                            LOG_PREFIX,
                            removed_repos,
                            removed_skills,
                        )
                    else:
                        logger.info("%s no catalog repo/skill removed before scan", LOG_PREFIX)
                except Exception:
                    logger.exception("%s catalog removal sync failed", LOG_PREFIX)

                logger.info(
                    "%s round started: %d repos from %s (catalog: %s)",
                    LOG_PREFIX,
                    total,
                    ", ".join(config_keys),
                    repository_path,
                )
                try:
                    for index, request in enumerate(requests, start=1):
                        label = request.url or "<missing-url>"
                        logger.info("%s [%d/%d] scanning %s", LOG_PREFIX, index, total, label)
                        repo_started = time.monotonic()
                        try:
                            result = await manager.discover_configured_skill_repository(request)
                        except Exception as exc:
                            elapsed = time.monotonic() - repo_started
                            repo_durations.append((label, elapsed))
                            counters["failed"] += 1
                            repo_details.append(
                                {
                                    "url": label,
                                    "outcome": "failed",
                                    "skill_num": 0,
                                    "duration_seconds": round(elapsed, 3),
                                    "error": str(exc),
                                }
                            )
                            logger.exception(
                                "%s failed for %s after %.1fs", LOG_PREFIX, label, elapsed
                            )
                            continue

                        elapsed = time.monotonic() - repo_started
                        repo_durations.append((label, elapsed))
                        outcome = classify_discover_result(result)
                        counters[outcome] += 1
                        repo_details.append(
                            {
                                "url": label,
                                "outcome": outcome,
                                "skill_num": getattr(result, "skill_num", 0),
                                "duration_seconds": round(elapsed, 3),
                            }
                        )
                        logger.info(
                            "%s [%d/%d] %s: %s (%d skills, took %.1fs)",
                            LOG_PREFIX,
                            index,
                            total,
                            outcome,
                            label,
                            getattr(result, "skill_num", 0),
                            elapsed,
                        )

                    # 扫描结束后同步 catalog 各 platform 的贡献者信息（name/description/
                    # git_profile）：覆盖 commit 未变被跳过的仓库，以及已登记但尚未
                    # 扫描出 skill 的组织；skill_count 始终以扫描结果为准
                    profile_count = await self._sync_contributor_profiles(session, repository_path)
                    logger.info(
                        "%s contributor profiles synced from catalog: %d entries",
                        LOG_PREFIX, profile_count,
                    )
                finally:
                    # license 增量判定 checker 只在“扫描仓库”期间需要；一轮结束即释放
                    # 本地 clone 物化出的临时目录，避免跨轮持有过期缓存/残留磁盘。
                    # close 内部已容错，不影响已提交的扫描结果。
                    await manager.close()

            # skill 级统计：分类分布 / 安全检测结果 / 索引创建状态
            try:
                async with AsyncSessionLocal() as session:
                    skill_stats = await collect_skill_stats(session)
            except Exception:
                logger.exception("%s failed to collect skill stats after discover", LOG_PREFIX)

            run_elapsed = time.monotonic() - run_started
            avg_elapsed = run_elapsed / total if total else 0.0
            slowest = sorted(repo_durations, key=lambda item: item[1], reverse=True)[:3]
            slowest_text = (
                ", ".join(f"{label}={duration:.1f}s" for label, duration in slowest) or "n/a"
            )
            logger.info(
                "%s round finished: %d repos, %s, total %.1fs, "
                "avg %.1fs/repo, slowest: %s",
                LOG_PREFIX,
                total,
                counters,
                run_elapsed,
                avg_elapsed,
                slowest_text,
            )
            completed = True
        finally:
            # 结果文档构建与保存由 skillcrawler.main 提供（CLI discover 共用）。
            # 无论正常结束还是被 end_time 取消，都落盘本轮结果；被取消时
            # interrupted=true，counters/repos 为已扫到的部分。
            save_discover_result_file(
                build_discover_result_document(
                    started_at=run_started_wall,
                    run_started=run_started,
                    total_repos=total,
                    config_keys=config_keys,
                    counters=counters,
                    repo_details=repo_details,
                    skill_stats=skill_stats,
                    interrupted=not completed,
                ),
                result_dir=self._result_dir,
            )
        return counters

    @staticmethod
    async def _sync_contributor_profiles(
        session: Any, repository_path: Path
    ) -> int:
        """把 openEuler-skills catalog 各 platform 的贡献者信息注入 contributors 表。

        读取 community/<sig>/、enterprise/<org>/、personal/<author>/ 下的
        skill.yaml（模板规范见 templates/*-skill-spec.yaml），将 name/
        description/git_profile/website 等 profile 字段 upsert 进
        contributors。
        失败只记录 warning，不影响扫描主流程；skill_count 不在同步范围
        （以扫描结果为准，新插入行默认 0）。
        """
        try:
            profiles = await asyncio.to_thread(
                load_contributor_profiles, repository_path,
            )
        except Exception:
            logger.warning(
                "[Discover] Failed to load contributor profiles from %s", repository_path, exc_info=True
            )
            return 0

        repo = ContributorRepository(session)
        synced = 0
        try:
            for profile in profiles:
                if not profile["source"]:
                    # 未登记任何仓库，无法确定 (source, author) 键，跳过
                    continue
                await repo.upsert(
                    source=profile["source"],
                    author=profile["author"],
                    platform=profile["platform"],
                    name=profile["name"],
                    description=profile["description"],
                    git_profile=profile["git_profile"],
                    website=profile["website"],
                    repo_url=profile["repo_url"],
                    commit=False,
                )
                synced += 1
            await session.commit()
        except Exception:
            await session.rollback()
            logger.warning("[Discover] Failed to sync contributor profiles", exc_info=True)
            return 0
        return synced


async def start_discover_scheduler(
    upstream_round_done: asyncio.Event | None = None,
) -> DiscoverScheduler | None:
    """按配置创建并启动 discover 调度器；未启用或无上游触发源时返回 None。"""
    from src.core.config import get_settings

    settings = get_settings()
    if not settings.worker.discover.enabled:
        logger.info("[Discover] DiscoverScheduler disabled (worker.discover.enabled=false)")
        return None
    if upstream_round_done is None:
        logger.info("[Discover] DiscoverScheduler disabled (no upstream trigger)")
        return None

    scheduler = DiscoverScheduler(
        settings.worker.discover,
        upstream_round_done,
        worker=settings.worker,
    )
    await scheduler.start()
    return scheduler
